"""The measurement window: one machine, one arbiter, two classes.

What this replaces, and why it had to be replaced, is on the board
(``claunch-8y5j``, 2026-08-29): the sweep-window protocol stood on process
scans and mesh chat, and four holes were measured -- a scan blind spot of one
to three seconds at startup (``claunch-rwq``, round 12: an entrant 46s after
the holder's start, 33s of overlap), a stale holder blocking the whole queue
until a human noticed (s286's slot 6b), a protocol that never reaches sessions
outside the mesh (``claunch-fnhu``, round 13), and a queue that lived in the
leader's messages. The leader's ruling on ``claunch-rwq`` fixed the direction
-- an occupied/released *state*, not declarations -- and this module is the
state.

The arbiter is the daemon because of what the daemon already is: a single
process (so two acquisitions racing are serialised by construction, and the
scan blind spot stops existing), always up while any session is (every session
is daemon-managed), and the one component that *knows* when a session ends --
:meth:`WindowManager.session_exited` rides the same ``manager.exit_hooks``
funnel as the board's sweep (``daemon/beads.py``), so a holder that dies
releases itself instead of waiting to be noticed.

Two classes, because the resource has two shapes (operator-set values,
2026-08-29, board ``claunch-8y5j``; the measured revision belongs to
``claunch-bl0e``):

* ``sweep`` -- a full-suite run. Capacity 1 and **exclusive against
  everything**: while a sweep holds, no targeted run is granted, and once a
  sweep is *queued* no new targeted grant is made (writer preference -- under
  rotating targeted runs an exclusive requester would starve). Exclusivity is
  the measured requirement, not caution: a targeted run overlapping a full
  sweep flipped red to green in 78 seconds on an identical tree (the
  ``claunch-1dre`` table, 2026-08-27), so a grant that admitted the pair would
  be minting measurements nobody may cite.
* ``targeted`` -- a nodeid-selected run. Capacity 3 (5 until claunch-8kald),
  shared. The cap is enforced by *not granting*, which is what
  ``claunch-95fa``'s third fix asked for: the per-session scan becomes the
  arbiter's knowledge, and eight concurrent targeted runs (where s155/s148
  met xdist node-down) cannot assemble.

Since claunch-xavjh (2026-11-22, operator's ruling in thread th-30da07) the
sweep's exclusivity is the *legacy* rule, kept for ``lane_targeted`` and
``lane_sweep`` both 0. By default the worker budget is cut into lanes: A
(``lane_targeted``, targeted only), B (``lane_sweep``, sweep only) and C (the
rest, either class). A sweep starts as soon as lanes B+C have
``sweep_min_width`` workers free -- at that narrower width if it asked for more
-- and a sweep that holds or waits closes lane C to new targeted grants instead
of stopping them all. So neither class can hold the other off indefinitely.
The targeted load beside a sweep is lane A plus whatever targeted runs were
already in lane C when it started, until those end (nothing is preempted);
each grant records the peak (``overlap_workers``). The 78-second flip of
``claunch-1dre`` is the cost this accepts; the record is what lets a result be
judged against it afterwards.

The caps are deliberately NOT derived from the CPU count: this suite is not
CPU-bound (32 cores at 15% under 22 pytest processes -- s159's measurement in
``claunch-95fa``); its cost axes are process spawn and PTY/daemon waits. What
the CPU count does govern is the width of *one* run, so each grant carries
``advisory_n`` -- cores divided by active runs, clamped -- which is the fair
scheduling the arbiter is the only component positioned to do, because the
arbiter is the one that knows how many runs are active.

Since claunch-8kald (2026-09-28, user-direct) the width is also *spent*, not
only advised. Three limits bind a grant besides the caps, all read live from
the daemon config:

* a per-class width ceiling (``window_sweep_width`` 8,
  ``window_targeted_width`` 4) -- a targeted run selects a few modules and
  gains nothing from eight workers;
* a machine worker budget (``window_worker_budget`` 12): each holder records
  the width it was granted, and a targeted request waits while the budget is
  spent. The requester states the width it wants (``workers``), so a
  one-module run costs one worker, not four;
* one targeted grant per session at a time (``window_targeted_per_session``).
  A session's subagents run under the same ``CLAUNCH_SESSION``, and parallel
  subagent pytest runs were the uncounted load behind several flaky rounds.

``tests/conftest.py`` clamps the xdist worker count to the granted width, so
a ``-n 16`` typed by hand spends what the arbiter granted and no more.

Run history (claunch-8kald): every grant that ends -- released, reaped, or
ended with its session -- and every request that gave up waiting leaves one
line in ``window-history.jsonl`` next to the state file: class, holder,
label, width, the wait and the hold in seconds, and how it ended. The daemon
records the timing itself, from its own grant state; the *result* (passed /
failed counts, exit status) comes from ``tests/conftest.py``, which reports
it to the window API when pytest finishes, so no session has to remember to.
**The log keeps at most 7 days** (``HISTORY_RETENTION_DAYS``): older lines
are dropped on load and whenever the file is appended to. It is an operating
record for "how long do runs wait and hold, and how often do they fail", not
an archive; the evidence a round cites stays in its receipts.

One window per machine, not per daemon (claunch-afmzw, 2026-10-13): a named
instance (``CLAUNCH_DAEMON=kimyori``) is a second daemon process on the same
machine, and while each instance kept its own ``window.json`` the two worker
budgets of 12 were spent side by side without either seeing the other. So
every instance under one base home (:func:`paths.base_home`) reads and writes
one state file -- the default instance's ``<base home>/daemon/window.json`` --
and every operation reloads it under an OS file lock (``window.lock``) before
deciding anything. The arbiter is still "one decision at a time"; the lock is
what makes that true across processes, and it is held until the write that
carries a decision has landed (``_StateWriter.hand_over``) -- the write itself
runs on the writer thread, so the event loop does not wait for the disk, but
another instance cannot take the lock over a file that is missing the decision
just made under it (claunch-we4h7). What only the owning daemon can judge
stays with it: each entry names its ``instance``, a session's liveness is
judged by the instance that runs it, a foreign *waiter* is dropped when the
daemon process holding its long-poll (``daemon_pid``) is gone, a foreign
*bound* holder is reaped by its pid as before (same machine, same pid space),
and a foreign session-held grant is reaped once its daemon is gone and no
daemon serves that instance any more (claunch-afmzw.3).
``window_scope: instance`` in the daemon config restores the per-instance file.

The worker budget is the configured one (``window_worker_budget``). An AIMD
controller that halved it on reported timeouts (claunch-afmzw) was removed by
claunch-xavjh.6: in its last 20 decreases every one came from a single run's
own timeout (browser harness waits, one slow test), none from machine load,
and each cut queued runs the budget had room for. Run results are still
recorded (``report_result``) for the history.

The limits themselves are the main daemon's (claunch-k7x63, 2026-10-13): on
one machine window every instance must apply the same caps, widths and
budget, and each instance reads its own config file. So the default instance
publishes the limits it enforces into the shared state (``limits``), and an
instance on a shared window enforces what the main one published, not its
own ``window_*`` keys. An operator who changes a limit on the Window page
changes it on the main daemon only (:meth:`WindowManager.set_limits`); the
change is kept in the shared state as an override of the main daemon's config
-- machine-local, so ``~/.claude-launcher/.claunch.yaml``, which is synced between machines,
does not carry one machine's core count to another. The config keys stay the
defaults an override replaces; clearing an override returns to them.

What is deliberately NOT here:

* a wall-clock TTL. The repository has already paid for that confusion once
  (s143's 19 minutes, cut by a tool ceiling and lost silently): a clock cannot
  tell a stuck holder from a slow legitimate run, and the honest reapers --
  the session exit hook and pid liveness -- already cover death. A holder
  whose session lives and whose pid lives is holding.
* preemption. A forced grant (below) is added next to the running holders;
  nothing running is stopped.

Operator overrides (claunch-8kald): the queue is FIFO with writer preference
until the operator says otherwise. ``prioritize`` gives a waiting request a
priority (higher first, FIFO within a priority; the default is 0). Requests
can also lower their own priority at acquisition: a background sweep at -1
does not block new default-priority targeted requests while it waits. Once
granted it remains exclusive and is not preempted. Positive acquisition
priority remains an operator action. ``force``
grants a waiting request -- or a fresh operator acquisition --
immediately, past every cap, budget and exclusivity rule. A forced holder
still counts against the caps and the budget for everyone after it. Both are
operator actions: the CLI refuses them inside a managed session (the
``claunch daemon restart`` gate's rule), and the API refuses to force a grant
that names a session.
* enforcement against a process that never asks. That half lives at the point
  of consumption: ``tools/sweep.py run`` acquires before it runs, and
  ``tests/conftest.py`` holds the window for any full-suite pytest however
  launched. This module is the state those two consult.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import math
import logging
import os
import re
import secrets
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import atomic, store
from . import paths, pools, window_unwindowed
from .session import delivery_wake

log = logging.getLogger(__name__)

#: The two resource classes. See the module docstring for why sweep is
#: exclusive and targeted is not, and why the caps are not CPU-derived.
SWEEP = "sweep"
TARGETED = "targeted"
#: A heavy non-pytest run -- a UBT build, gen_dts, a headless editor, PIE, a
#: GTest binary (claunch-hco3e, user decision d-heavy). It is a lane of its
#: own: at most ``heavy_cap`` (config ``window_heavy_cap``, default 1) hold at
#: once, and a heavy grant neither spends the pytest worker budget nor blocks
#: or is blocked by sweep and targeted runs. Before this class a UBT run
#: queued as a sweep (2026-12-15, w2 ``997 ubt``: 1223 s in the sweep queue).
HEAVY = "heavy"
CLASSES = (SWEEP, TARGETED, HEAVY)

#: ``advisory_n`` bounds: a run narrower than 2 pays xdist's fixed costs for
#: nothing; wider than 8 buys nothing this suite can spend (the bottleneck is
#: spawn and PTY/daemon waits, not cores).
ADVISORY_MIN = 2
ADVISORY_MAX = 8

#: The spending limits (see the module docstring), used when no daemon config
#: is consulted -- tests that inject ``caps`` get these, not the machine's.
DEFAULT_LIMITS = {
    "sweep_width": 8,
    "targeted_width": 4,
    "worker_budget": 12,
    "targeted_per_session": 1,
    # Worker lanes (claunch-xavjh): the budget is split into lane A (targeted
    # only), lane B (sweep only) and lane C (the rest of the budget, either
    # class). Both 0 -- or the budget off -- restores the exclusive sweep.
    "lane_targeted": 4,
    "lane_sweep": 4,
    # The narrowest sweep a lane grant starts: a sweep asking for 8 starts at
    # whatever B and C have free once that is at least this many.
    "sweep_min_width": 4,
    # A request waiting longer than this ranks one priority higher (0 = off).
    "aging_seconds": 600,
}

#: Every limit the Window page and ``PUT /api/window/limits`` may set, with
#: the range a value must fall in (claunch-k7x63). ``worker_budget`` 0 turns
#: the budget off and ``targeted_per_session`` 0 removes the per-session limit,
#: as in the config keys they override.
LIMIT_BOUNDS = {
    "sweep_cap": (1, 8),
    # How many heavy runs may hold at once (claunch-hco3e, d-heavy).
    "heavy_cap": (1, 16),
    # How many targeted grants may be held at once (0 = no cap). The default
    # keeps every run the lanes and the budget allow, as claunch-xavjh.5
    # decided; the operator sets a number to bound them (claunch-eec8a).
    "targeted_cap": (0, 4096),
    "sweep_width": (1, 512),
    "targeted_width": (1, 512),
    "worker_budget": (0, 4096),
    "targeted_per_session": (0, 64),
    "lane_targeted": (0, 4096),
    "lane_sweep": (0, 4096),
    "sweep_min_width": (1, 512),
    "aging_seconds": (0, 86400),
}

#: The caps' config defaults, beside ``DEFAULT_LIMITS``. ``sweep_cap`` bounds
#: sweeps; ``targeted_cap`` 0 leaves targeted grants uncapped, so the worker
#: budget (lanes A+C) and ``targeted_per_session`` are what bound them
#: (claunch-xavjh.5) until the operator sets a number (claunch-eec8a).
DEFAULT_CAPS = {"sweep_cap": 1, "targeted_cap": 0, "heavy_cap": 1}


class LimitsNotEditable(Exception):
    """The limits are set on another daemon (the main one)."""


#: How often a queued request re-reads the shared state: a grant made by
#: another daemon process (or a release there) sets no event in this one.
SHARED_POLL = 1.0
#: How long the config-derived caps and limits are reused (claunch-igq4t,
#: claunch-ig7tu). Every queue pass reads them once per queued entry --
#: ``_process_queue`` calls ``_blocker`` per entry, and each of those reaches
#: ``_limits`` twice (through ``_lanes`` and ``_class_width``) -- and each
#: read used to call ``store.daemon_config()`` twice (once for the caps, once
#: for the limits). With a queue of ten that was 40 config reads per pass,
#: which measured 56% of this daemon's stalls of two seconds or longer
#: (17:37-17:54 boot, thread th-720e46).
#:
#: The window equals the config store's own 100 ms read window
#: (``store._DISK_TTL``): the cache never hides an edit the old code would
#: have shown, and claunch-ig7tu fixes 100 ms as the acceptable staleness.
#: An override set on the Window page is laid over the cached part on every
#: call, so it lands immediately.
LIMITS_CONFIG_TTL = 0.1
#: How long an operation waits for the cross-process state lock before it
#: proceeds on its own view (logged). Operations hold the lock for one
#: read-modify-write of a small JSON file, so this is a stuck peer, not load.
LOCK_WAIT = 10.0
#: The same wait on the thread that runs the daemon's event loop: there a
#: sleeping wait stops every API request and terminal of this daemon, so a
#: stuck peer costs at most this long before the operation proceeds on this
#: daemon's view (claunch-afmzw.2).
LOOP_LOCK_WAIT = 0.5

#: Server-side ceiling on an acquire's wait, by default (config key
#: ``window_max_wait``). A client may choose a shorter wait at assignment
#: time; a longer one is cut to this. 3412e95f7 set it to 1800 s; claunch-wz0zd
#: (user decision th-850b89) raised it to 5400 s after holders of all three
#: targeted slots ran 36-48 min and the first waiter in the queue expired at
#: 1800 s and went to the back. A long wait holds one connection, but nothing
#: on it has a shorter limit: the client's read timeout is the wait + 5 s
#: (``test_window._post_acquire``), a broken long-poll is noticed every
#: ``GONE_POLL`` and kept for ``REATTACH_GRACE``.
MAX_WAIT = 5400.0

#: A holder reminder is deliberately independent from the session reminder
#: service.  It concerns a machine-wide resource, including sessions without
#: a cflow run, and must still reach an idle session after a failed test.
#:
#: The gaps between reminders back off (claunch-trh9f.4, user decision
#: th-778cc7): 30 min, 1 h, 2 h, 4 h, 5 h, then every 5 h.  The steady 3 min
#: gap of claunch-6f82 typed 1,279 reminders into sessions in one day.  The
#: schedule is counted from the grant's ``held since`` (its cumulative
#: offsets are 30, 90, 210, 450, 750 min, then +300 min each), so a daemon
#: restart does not start a grant's backoff over: nothing is stored, the
#: next reminder is read off the clock and ``acquired_ts``.
REMINDER_SCHEDULE: Tuple[float, ...] = (1800.0, 3600.0, 7200.0, 14400.0, 18000.0)
#: The first gap, kept under its old name for ``/api/window`` readers.
REMINDER_INTERVAL = REMINDER_SCHEDULE[0]
REMINDER_POLL = 15.0


def reminder_offset(index: int) -> float:
    """Seconds after ``held since`` at which reminder ``index`` (0-based) is due."""
    head = REMINDER_SCHEDULE
    if index < len(head):
        return float(sum(head[: index + 1]))
    return float(sum(head)) + (index - len(head) + 1) * head[-1]


def reminders_passed(elapsed: float) -> int:
    """How many reminder offsets lie at or before ``elapsed`` seconds held."""
    if elapsed < REMINDER_SCHEDULE[0]:
        return 0
    head = REMINDER_SCHEDULE
    total = float(sum(head))
    if elapsed < total:
        return sum(1 for i in range(len(head)) if reminder_offset(i) <= elapsed)
    return len(head) + int((elapsed - total) // head[-1])


def reminder_gap(index: int) -> float:
    """The gap that precedes reminder ``index``."""
    return REMINDER_SCHEDULE[min(index, len(REMINDER_SCHEDULE) - 1)]

#: How often a queued long-poll checks that its client is still connected
#: (claunch-zawnr). aiohttp does not cancel a handler whose client went away,
#: so without this a waiter killed mid-wait stayed queued, was granted later
#: with nobody to receive the grant id, and as a session's one targeted grant
#: blocked that session until someone released it by hand.
GONE_POLL = 1.0
#: How long a waiter whose long-poll broke keeps its place for its client to
#: come back with the same ``request_id`` (claunch daemon restart, a dropped
#: connection). Before this, every restart sent each queued run to the back
#: of the queue or out of it: 33 of 34 ``disconnected`` waiters on
#: 2026-11-17 were the two restarts' (17 and 16). The client side retries
#: for a little less (``test_window.REJOIN_GRACE``).
REATTACH_GRACE = 300.0
_REQUEST_ID = re.compile(r"[0-9a-f]{12}")

#: Open windows (claunch-yoqw5): a ``claunch window run`` made in a session
#: sends ``track`` -- its cwd, the fingerprint of its command, the command and
#: the commit it was asked at. The request is then kept in the session's list
#: of open windows (``window.json`` ``open_windows``), which a daemon restart
#: does not empty, and it keeps its place in the queue while the session
#: lives, past ``REATTACH_GRACE``. The same session calling the same command
#: in the same cwd again takes that place back instead of queueing anew.
#: At most this many records are kept per session (oldest dropped first).
OPEN_WINDOWS_PER_SESSION = 20
#: States of an open window record.
OPEN_WAITING = "waiting"
OPEN_RUNNING = "running"
OPEN_DONE = "done"
_TRACK_TEXT = {"cwd": 1024, "fingerprint": 64, "summary": 200, "commit": 64, "task": 32}
_TRACK_ARGV_MAX = 256


def clean_track(raw) -> Optional[dict]:
    """The ``track`` of an acquire, kept to what a record holds, or None.

    ``cwd`` and ``fingerprint`` are the match key with the session; without
    them there is nothing to match, so the request is not tracked."""
    if not isinstance(raw, dict):
        return None
    out: dict = {}
    for key, limit in _TRACK_TEXT.items():
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()[:limit]
    argv = raw.get("argv")
    if isinstance(argv, list) and all(isinstance(a, str) for a in argv):
        out["argv"] = [a[:4096] for a in argv[:_TRACK_ARGV_MAX]]
    if not out.get("cwd") or not out.get("fingerprint"):
        return None
    return out


def _short(commit) -> str:
    return str(commit or "")[:12] or "?"


def open_window_line(record: dict) -> str:
    """One open window of a session, as its reminder states it."""
    rid = record.get("request_id") or "?"
    label = record.get("label") or record.get("summary") or ""
    state = record.get("state") or OPEN_WAITING
    head = f"open window: {rid} {label!r} {state}"
    if state == OPEN_DONE:
        result = record.get("result") or {}
        code = result.get("exit_code")
        tail = f", exit {code}" if code is not None else ""
        return (
            f"{head} ({record.get('end') or 'ended'}{tail}; measured "
            f"{_short(record.get('commit'))}) -- told once, then dropped from "
            "the list; 'claunch window history' keeps the row"
        )
    if record.get("task"):
        # A detached run (claunch-0wuyj): its task process holds the place.
        return (f"{head} (asked at {_short(record.get('commit'))}, detached run "
                f"{record['task']}) -- to follow it: `claunch window wait {record['task']}`")
    return (f"{head} (asked at {_short(record.get('commit'))}) -- to wait for "
            f"it again: `claunch window wait {rid}`")


def open_window_lines(records) -> List[str]:
    """The open-window lines of a session's records, oldest first."""
    return [open_window_line(r) for r in (records or []) if isinstance(r, dict)]

#: Remote borrowing (claunch-ohsyx): another machine's daemon runs a waiting
#: request in its own checkout and sends the result back. The borrower beats
#: every ``BORROW_HEARTBEAT`` seconds (``window_borrow_heartbeat``); a borrow
#: with no beat for ``BORROW_TIMEOUT`` (``window_borrow_timeout``) is revoked
#: and the request waits here again at its old place. This is a liveness
#: deadline on the borrower's signal, not a TTL on the run: a borrowed run
#: that beats may run as long as it needs.
BORROW_HEARTBEAT = 15.0
BORROW_TIMEOUT = 60.0
#: The longest one ``/api/window/await`` call waits. A borrowed request is
#: answered ``borrowed`` at once and its client re-asks in steps of this, so
#: no connection outlives a step however long the remote run takes.
AWAIT_STEP = 60.0
#: A borrowed result left by a client that never came for it.
BORROW_RESULT_TTL = 86400.0

_STATE_VERSION = 1

#: How long the run history is kept. Stated to the user in the CLI help, the
#: web Window page and the API answer; change all of them together.
HISTORY_RETENTION_DAYS = 7
HISTORY_RETENTION = HISTORY_RETENTION_DAYS * 86400.0
#: How often an append also rewrites the file without its expired lines.
HISTORY_PRUNE_EVERY = 3600.0

#: Finished runs needed before :meth:`WindowManager.estimate` offers a
#: median for a grant's length (claunch-bwzkt).
ESTIMATE_MIN_SAMPLES = 3


def _pid_list(value):
    """A bounded list of pids from a reported result (claunch-brdp5)."""
    if not isinstance(value, (list, tuple)):
        raise TypeError("not a list of pids")
    return [int(p) for p in value][:200]


#: The result fields a reporter may attach to a grant, and their types.
RESULT_FIELDS = {
    "outcome": str,
    "exit_code": int,
    "passed": int,
    "failed": int,
    "errors": int,
    "skipped": int,
    "collected": int,
    "duration": float,
    # Failed/errored tests whose report reads as a timeout (claunch-afmzw).
    "timeouts": int,
    # What a window run's command left behind when it exited (claunch-brdp5):
    # the pids, whether closing the job ended them, and any still alive.
    "left_by_command": _pid_list,
    "ended_by_job": bool,
    "still_alive": _pid_list,
    # The commit a window run measured (claunch-yoqw5): HEAD of its cwd when
    # the command started, kept in the session's open window record.
    "commit": lambda v: str(v)[:64],
}
OUTCOMES = ("passed", "failed", "error", "interrupted", "no_tests")

#: A person's verdict on one windowed run (claunch-az237.8): ``skip`` counts
#: the run as passed, ``reject`` as failed. The run's root process reads it
#: and exits 0 or 1, writing the verdict into its receipt. ``defer``
#: (claunch-az237.8.1) ends nothing: the root that waits exits 75 at once and
#: hands the grant to its runner (:meth:`WindowManager.handoff`), which runs
#: the tests to the end and writes their real result with the verdict.
VERDICTS = ("skip", "reject", "defer")
#: The exit a verdict turns into, for the root that reads it.
VERDICT_EXIT = {"skip": 0, "reject": 1, "defer": 75}
#: The verdicts that end the run's processes (``defer`` lets them finish).
ENDING_VERDICTS = ("skip", "reject")
#: How long a held run's root has, once its descendants are ended, to read
#: the verdict and give the window back before the daemon ends it too.
VERDICT_GRACE = 30.0


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_ts(value) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None


def _seconds_between(start, end) -> Optional[float]:
    a, b = _parse_ts(start), _parse_ts(end)
    if a is None or b is None:
        return None
    return round(max(0.0, b - a), 1)


def clean_result(raw) -> Optional[dict]:
    """The reported result, reduced to known fields of the right type."""
    if not isinstance(raw, dict):
        return None
    out = {}
    for key, kind in RESULT_FIELDS.items():
        if key not in raw or raw[key] is None:
            continue
        try:
            out[key] = kind(raw[key])
        except (TypeError, ValueError):
            continue
    if "outcome" in out and out["outcome"] not in OUTCOMES:
        out.pop("outcome")
    return out or None


def clean_verdict(raw) -> Optional[dict]:
    """A recorded verdict, reduced to its known fields. None = not one."""
    if not isinstance(raw, dict) or raw.get("verdict") not in VERDICTS:
        return None
    out = {"verdict": raw["verdict"]}
    for key in ("by", "at", "reason", "state"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()[:500]
    return out


def _birth_times(pids) -> Dict[int, Optional[int]]:
    """Birth time of each pid now, in the platform's own unit (see
    ``memory_guard._table``); None when unreadable."""
    from . import memory_guard

    try:
        _kids, born = memory_guard._table()
    except Exception:
        return {}
    return {int(p): born.get(int(p)) for p in pids}


def _win_process_text(pid: int) -> Tuple[str, str]:
    """``(image name, command line)`` of a Windows process; ``("", "")`` when
    the process is gone or cannot be queried (claunch-brdp5)."""
    name, cmdline = "", ""
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        nt = ctypes.WinDLL("ntdll")
        nt.NtQueryInformationProcess.argtypes = [
            wintypes.HANDLE, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        nt.NtQueryInformationProcess.restype = ctypes.c_long
        handle = k32.OpenProcess(0x1000, False, int(pid))   # QUERY_LIMITED_INFORMATION
        if not handle:
            return "", ""
        try:
            buf = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buf))
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                name = os.path.basename(buf.value)
            need = ctypes.c_ulong(0)
            nt.NtQueryInformationProcess(handle, 60, None, 0, ctypes.byref(need))
            if need.value:
                raw = ctypes.create_string_buffer(need.value + 16)
                if nt.NtQueryInformationProcess(handle, 60, raw, need.value,
                                                ctypes.byref(need)) == 0:
                    class _US(ctypes.Structure):
                        _fields_ = [("Length", wintypes.USHORT),
                                    ("MaximumLength", wintypes.USHORT),
                                    ("Buffer", ctypes.c_void_p)]
                    us = _US.from_buffer(raw)
                    if us.Buffer and us.Length:
                        base = ctypes.addressof(raw)
                        if base <= us.Buffer < base + need.value + 16:
                            cmdline = ctypes.wstring_at(us.Buffer, us.Length // 2)
        finally:
            k32.CloseHandle(handle)
    except Exception:
        pass
    return name, cmdline


def describe_process(pid: int) -> dict:
    """What a leftover pid is now: its image name and the head of its
    command line (claunch-brdp5). Never raises; empty strings when gone."""
    p = int(pid)
    name, cmdline = "", ""
    if sys.platform == "win32":
        name, cmdline = _win_process_text(p)
    else:
        try:
            with open(f"/proc/{p}/cmdline", "rb") as fh:
                cmdline = fh.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
            with open(f"/proc/{p}/comm", encoding="utf-8", errors="replace") as fh:
                name = fh.read().strip()
        except OSError:
            pass
    return {"pid": p, "name": name, "cmdline": cmdline[:160]}


def _fmt_leftover_process(p: dict) -> str:
    text = f"pid {p.get('pid')} {p.get('name') or '?'}"
    if p.get("cmdline"):
        text += f" ({p['cmdline']})"
    return text


def _recorded_pids(rec: dict) -> List[int]:
    """The pids a leftover record was stored with (for an unreadable table)."""
    out: List[int] = []
    for item in rec.get("pids") or []:
        try:
            out.append(int(item[0]))
        except (TypeError, ValueError, IndexError):
            continue
    return out


def leftover_refusal(views: List[dict]) -> str:
    """Why new sweeps and heavy runs wait while leftovers count."""
    parts = []
    for v in views[:4]:
        procs = "; ".join(_fmt_leftover_process(p) for p in v.get("processes") or [])
        parts.append(f"grant {v.get('grant_id')} ({v.get('cls')}, {v.get('at')}): {procs}")
    first = str(views[0].get("grant_id") or "<grant>") if views else "<grant>"
    return (
        "leftover processes from a memory reclaim are still running -- the window "
        "is not empty, so new sweeps and heavy runs wait: " + "; ".join(parts)
        + ". End them, or clear the record with "
        f"`claunch window leftovers --clear {first}`."
    )


def leftover_block_notice(view: dict) -> str:
    """What a holder's session is told when its leftover blocks new work."""
    procs = "; ".join(_fmt_leftover_process(p) for p in view.get("processes") or [])
    gid = view.get("grant_id") or "?"
    return "\n".join([
        "---",
        "# claunch window: reclaimed processes still running -- "
        "machine-generated, not typed by the user",
        f"grant: {gid} ({view.get('cls') or '?'}) at {view.get('at') or '?'}",
        f"processes: {procs}",
        "These processes from your run's memory reclaim are still alive, so the "
        "window is not empty and new sweeps and heavy runs wait. End them, or "
        f"clear the record: `claunch window leftovers --clear {gid}`.",
        "---",
    ])


def verdict_end(entry: dict, end: str) -> str:
    """The history ``end`` of an entry a person judged.

    The root that gave the window back after reading the verdict ends
    ``human_<verdict>``; one the daemon had to end (its root outlived
    :data:`VERDICT_GRACE`, or died first) ends ``human_<verdict>_forced`` --
    that run wrote no receipt, so its verdict reached nobody but this log.
    """
    verdict = (entry.get("verdict") or {}).get("verdict")
    if verdict not in VERDICTS:
        return end
    if end in ("released", "judged"):
        return f"human_{verdict}"
    return f"human_{verdict}_forced"


def _quantile(values: List[float], q: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return round(ordered[index], 1)


def _spread(values: List[float]) -> dict:
    return {
        "p50": _quantile(values, 0.5),
        "p90": _quantile(values, 0.9),
        "max": round(max(values), 1) if values else None,
        "total": round(sum(values), 1),
    }


def pid_alive(pid: int) -> bool:
    """Is there a live process with this pid? (Best effort, no dependencies.)

    Windows has no ``kill(pid, 0)`` -- ``os.kill`` there *terminates* -- so
    the check is OpenProcess + GetExitCodeProcess. POSIX takes the signal-0
    path. A pid that cannot be queried at all (access denied) counts as
    alive: reaping on an unreadable pid would reap strangers' processes on a
    multi-user machine.
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True  # handle opened; unreadable exit code is not death
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def pid_start(pid: int) -> Optional[int]:
    """The start time (clock ticks since boot) of ``pid``, or None.

    Read from ``/proc/<pid>/stat`` field 22, so POSIX with procfs only.  A
    bound grant records it at grant time; a later different value means the
    pid now names another process (pid reuse), and the grant's own process
    is gone even though :func:`pid_alive` says the pid lives.
    """
    if pid <= 0 or sys.platform == "win32":
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return None
    text = raw.decode("utf-8", "replace")
    close = text.rfind(")")
    if close < 0:
        return None
    try:
        return int(text[close + 2:].split()[19])
    except (IndexError, ValueError):
        return None


def _defer_queued(entry: dict) -> bool:
    """May this waiter be deferred: its request said it can hand its place
    to a runner (``defer_queued``) and that runner can ask again with the
    same request id (``bound``, ``reattach``)."""
    return bool(entry.get("defer_aware") and entry.get("defer_queued")
                and entry.get("bound") and entry.get("reattach"))


def _handed_defer(entry: dict) -> bool:
    """A deferred waiter whose root handed its place to its runner."""
    return (entry.get("verdict") or {}).get("verdict") == "defer" and bool(
        entry.get("handed_off"))


def bound_exit_reason(entry: dict) -> Optional[str]:
    """Why a bound grant's process is gone, or None while it runs.

    ``holder exited``: the pid is dead.  ``pid reused``: the pid lives but
    its start time differs from the one recorded at grant time.  A start
    time that cannot be read now (or was not recorded) is not evidence of
    reuse.  None for an entry that is not bound to a pid.
    """
    pid = int(entry.get("pid") or 0)
    if not entry.get("bound") or pid <= 0:
        return None
    if not pid_alive(pid):
        return "holder exited"
    recorded = entry.get("pid_start")
    if recorded is not None:
        now = pid_start(pid)
        if now is not None and now != int(recorded):
            return "pid reused"
    return None


def _clean_limits(raw) -> dict:
    """The known, in-range integer limits of a stored ``limits`` block.

    The state file is shared between processes and edited by hand at worst;
    a value that does not parse or falls outside :data:`LIMIT_BOUNDS` is
    dropped, and the config default stands in for it."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, (low, high) in LIMIT_BOUNDS.items():
        if key not in raw:
            continue
        try:
            value = int(raw[key])
        except (TypeError, ValueError):
            continue
        if low <= value <= high:
            out[key] = value
    return out


def validate_limits(changes) -> dict:
    """Check a ``set_limits`` request: known keys, integers, in range.

    ``None`` as a value clears that override. Raises ValueError naming the
    first bad entry -- a request is applied whole or not at all."""
    if not isinstance(changes, dict) or not changes:
        raise ValueError("limits must be a non-empty object of name: value")
    out = {}
    for key, value in changes.items():
        if key not in LIMIT_BOUNDS:
            raise ValueError(
                f"unknown limit {key!r} (known: {', '.join(LIMIT_BOUNDS)})"
            )
        if value is None:
            out[key] = None
            continue
        if isinstance(value, bool):
            value = int(value)
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be an integer, got {value!r}") from None
        if isinstance(value, float) and value != number:
            raise ValueError(f"{key} must be an integer, got {value!r}")
        low, high = LIMIT_BOUNDS[key]
        if not low <= number <= high:
            raise ValueError(f"{key} must be between {low} and {high}, got {number}")
        out[key] = number
    return out


def default_state_path() -> Path:
    """Where this daemon's window lives: the machine's file under the base
    home, unless the config keeps the window per instance."""
    scope = str(store.daemon_config().get("window_scope") or "machine").strip().lower()
    if scope == "instance":
        return paths.daemon_dir() / "window.json"
    return paths.base_home() / "daemon" / "window.json"


def _instance_served(instance: str) -> bool:
    """Whether a daemon process is running for ``instance`` now, by the pid
    its ``daemon.json`` records. Unreadable or absent counts as not served."""
    base = paths.base_home()
    state = base / "daemons" / instance if instance else base / "daemon"
    try:
        doc = json.loads((state / "daemon.json").read_text(encoding="utf-8"))
        pid = int(doc.get("pid") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return pid > 0 and pid_alive(pid)


def _on_event_loop() -> bool:
    """Whether the caller runs on a thread that is running an asyncio loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


#: Set on a worker thread that runs window work on the loop's behalf
#: (:func:`off_loop`): the loop's callers wait on ``_thread_lock`` while such a
#: worker holds it, so the worker keeps the loop's short state-lock wait.
_SHORT_WAIT = threading.local()


def _short_wait() -> bool:
    return _on_event_loop() or getattr(_SHORT_WAIT, "on", False)


def off_loop(fn: Callable[..., Any], *args: Any) -> Any:
    """Run ``fn(*args)`` with the loop's state-lock wait (``LOOP_LOCK_WAIT``).

    For window work the daemon moves from its event loop to a worker
    (claunch-lrt95.6): the state lock's open, its flock wait and the state
    file read were in the samples of the loop stalls of 5 s or more. The
    worker holds ``_thread_lock`` while it waits, and the loop's own window
    calls queue on that lock, so the wait stays as short as it was on the loop.
    """
    prev = getattr(_SHORT_WAIT, "on", False)
    _SHORT_WAIT.on = True
    try:
        return fn(*args)
    finally:
        _SHORT_WAIT.on = prev


def _try_flock(handle) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unflock(handle) -> None:
    with contextlib.suppress(OSError):
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _release_locks(handles) -> None:
    """Unlock and close state-lock handles handed to the writer thread.

    Each handle is released exactly once, after the write that needed it has
    landed; a write that failed releases it too (``finally``).
    """
    for handle in handles:
        _unflock(handle)
        with contextlib.suppress(OSError):
            handle.close()


#: State kept whole (not row by row) in an unlocked section's delta.
_WHOLE_KEYS = ("overrides", "limits_meta", "open_windows")


def _delta(base: dict, now: dict) -> dict:
    """What one unlocked section changed, as rows to put and rows to drop."""
    out: dict = {}
    for key in ("holders", "queue"):
        was, cur = base[key], now[key]
        out[key] = {
            "upsert": {gid: row for gid, row in cur.items() if was.get(gid) != row},
            # Rows this section created; a changed row is only re-applied
            # while the file still has it, so a peer's release stays a release.
            "added": {gid for gid in cur if gid not in was},
            "gone": {gid for gid in was if gid not in cur},
        }
    for key in _WHOLE_KEYS:
        if base[key] != now[key]:
            out[key] = now[key]
    return out


def _merge_delta(older: Optional[dict], newer: dict) -> Optional[dict]:
    """Compose two deltas; None when neither changed anything."""
    if older is None:
        merged = newer
    else:
        merged = {k: v for k, v in older.items() if k not in ("holders", "queue")}
        merged.update({k: v for k, v in newer.items() if k not in ("holders", "queue")})
        for key in ("holders", "queue"):
            upsert = {g: r for g, r in older[key]["upsert"].items()
                      if g not in newer[key]["gone"]}
            upsert.update(newer[key]["upsert"])
            gone = (older[key]["gone"] - set(newer[key]["upsert"])) | newer[key]["gone"]
            added = (older[key]["added"] | newer[key]["added"]) - newer[key]["gone"]
            merged[key] = {"upsert": upsert, "added": added, "gone": gone}
    empty = all(not merged[k]["upsert"] and not merged[k]["gone"]
                for k in ("holders", "queue"))
    if empty and not any(k in merged for k in _WHOLE_KEYS):
        return None
    return merged


def _shared(method):
    """Run a public method on the machine's current state, under its lock."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._locked():
            return method(self, *args, **kwargs)

    return wrapper


#: How long a state flush waits by default (see :class:`_StateWriter`). The
#: window document is a handful of holders, so a normal write is milliseconds;
#: the ceiling is for a disk that stalls, and hitting it is logged -- the write
#: itself is not cancelled.
STATE_FLUSH_TIMEOUT = 10.0


class _StateWriter:
    """One worker thread writing the newest window-state text (claunch-we4h7).

    The split follows ``daemon/mesh_defs.DefWriter`` (claunch-noib2): the loop
    builds and serialises the document, because the live holders and queue may
    only be read on the thread that changes them, and this thread only creates
    the scratch file beside the target and renames it over it. What that
    removes is the reason this exists: on 2026-12-02 the loop thread sat in
    ``tempfile.mkstemp`` for 13.879 s saving a report, and every HTTP request
    and terminal socket waited with it.

    A newer text replaces one still waiting, so a burst of decisions costs one
    write. Until :meth:`start` (the daemon's startup) and after :meth:`close`
    the caller writes inline exactly as before -- a test that drives the
    manager directly still sees the file after the call that changed it.

    The state lock keeps travelling with the write: :meth:`hand_over` gives it
    to this thread, which releases it once the last pending text has landed, so
    another daemon instance never takes the lock over a file that is missing a
    decision already made under it (claunch-afmzw's one-decision-at-a-time).
    """

    def __init__(self, write: Callable[[str], None]) -> None:
        self._write = write
        self._lock = threading.Lock()
        #: Newest text waiting for the writer; a newer submit overwrites it.
        self._pending: Optional[str] = None
        self._writing = False
        self._idle = threading.Condition(self._lock)
        self._stop = False
        self._thread: Optional[threading.Thread] = None
        #: State locks handed over by ``_locked_state``: released here once the
        #: last pending write has landed (see :meth:`hand_over`). A list, so a
        #: handle is released exactly once and none is dropped on the floor.
        self._release: list = []

    def idle(self) -> bool:
        """True when no submitted text is waiting or being written."""
        with self._lock:
            return self._pending is None and not self._writing

    # -- lifecycle ------------------------------------------------------ #

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(
                target=self._run, name="window-state-writer", daemon=True
            )
            self._thread.start()

    def close(self, timeout: float = STATE_FLUSH_TIMEOUT) -> None:
        """Write what is pending, then stop the worker."""
        self.flush(timeout)
        with self._lock:
            self._stop = True
            thread = self._thread
            self._thread = None
            self._idle.notify_all()
        if thread is not None:
            thread.join(timeout)

    # -- work ----------------------------------------------------------- #

    def submit(self, text: str) -> None:
        """Hand one document over; returns without waiting for the write."""
        with self._lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                self._pending = text
                self._idle.notify_all()
                return
        # No worker (before ``start``, after ``close``, or a test): write it
        # here, the way every save worked before this class existed.
        self._write(text)

    def hand_over(self, handle) -> bool:
        """Give ``handle`` to the writer, to be released after its last write.

        The state lock is what makes one decision at a time true across daemon
        instances (claunch-afmzw): a decision is not visible to another
        instance until the file holds it, so the lock must outlive the write.
        The loop hands it over here instead of waiting for the disk itself.

        Returns True when the writer owns the handle now -- the caller must not
        unlock -- and False when nothing is pending (already written, or no
        worker: the caller unlocks as before).
        """
        with self._lock:
            if self._pending is None and not self._writing:
                return False
            if handle not in self._release:
                self._release.append(handle)
            return True

    def flush(self, timeout: float = STATE_FLUSH_TIMEOUT) -> bool:
        """Wait until nothing is pending or being written.

        Returns ``False`` on timeout; the write is not cancelled.
        """
        deadline = time.monotonic() + timeout
        with self._lock:
            while self._pending is not None or self._writing:
                left = deadline - time.monotonic()
                if left <= 0:
                    log.warning("window: state flush timed out; a write is pending")
                    return False
                self._idle.wait(left)
        return True

    def _run(self) -> None:
        while True:
            with self._lock:
                while self._pending is None and not self._stop:
                    self._idle.wait(0.5)
                if self._stop and self._pending is None:
                    self._writing = False
                    self._idle.notify_all()
                    handed = self._release
                    self._release = []
                    _release_locks(handed)
                    return
                text = self._pending
                self._pending = None
                self._writing = True
            try:
                self._write(text)
            except Exception:
                # A failing write must not end the thread: every later save
                # of this daemon would then stay out of its file.
                log.exception("window: state write failed")
            finally:
                # Runs for a failed write too: a lock kept by a dead write
                # would block every instance until this daemon restarts.
                with self._lock:
                    if self._pending is None:
                        handed = self._release
                        self._release = []
                    else:
                        handed = []  # a newer text is still to be written
                    self._writing = False
                    self._idle.notify_all()
                _release_locks(handed)


class WindowManager:
    """Holds and grants the measurement window; persists it across restarts.

    ``caps`` returns a tuple whose first item is the sweep cap (later items,
    once the targeted cap, are ignored: claunch-xavjh.5) and is read on every
    operation, so an operator's edit lands without a restart -- the pattern
    the cflow reminder keys already use. ``manager`` may be None in tests;
    session-liveness reaping then has nothing to consult.

    Holder changes are pull-based observability through :meth:`status` and
    the window API. They are expected high-frequency state transitions, so
    they do not enter the mesh delivery path, where every delivery is an
    agent-facing user message.
    """

    def __init__(
        self,
        manager=None,
        *,
        caps: Optional[Callable[[], Tuple[int, ...]]] = None,
        limits: Optional[Callable[[], dict]] = None,
        state_path: Optional[Path] = None,
        cores: Optional[int] = None,
        instance: Optional[str] = None,
        owns_limits: Optional[bool] = None,
        borrow_timeout: Optional[float] = None,
        max_wait: Optional[float] = None,
        unwindowed=None,
    ) -> None:
        self._manager = manager
        #: The unwindowed-load scanner (``window_unwindowed.UnwindowedClock``
        #: or anything with ``snapshot()``/``view()``): test load that runs
        #: without a grant, charged against the worker budget. None = none.
        self.unwindowed = unwindowed
        self._caps_src = caps or self._caps_from_config
        if borrow_timeout is not None:
            self._borrow_timeout_src = lambda: float(borrow_timeout)
        elif caps is not None:
            self._borrow_timeout_src = lambda: BORROW_TIMEOUT
        else:
            self._borrow_timeout_src = self._borrow_timeout_from_config
        if max_wait is not None:
            self._max_wait_src = lambda: float(max_wait)
        elif caps is not None:
            self._max_wait_src = lambda: MAX_WAIT
        else:
            self._max_wait_src = self._max_wait_from_config
        if limits is not None:
            self._limits_src = limits
        elif caps is not None:
            # A caller that injects its caps is a test fixing the window's
            # shape; reading the machine's config under it would make the
            # test depend on whoever runs it.
            self._limits_src = lambda: dict(DEFAULT_LIMITS)
        else:
            self._limits_src = self._limits_from_config
        #: The caps and limits from the configured sources, with the monotonic
        #: time they were read (see :data:`LIMITS_CONFIG_TTL`). Only the
        #: config sources are cached: an injected ``caps``/``limits`` source
        #: belongs to a test that may change it between two calls and expects
        #: the change on the next one.
        self._config_limits_cacheable = caps is None and limits is None
        self._config_limits: Optional[Tuple[float, dict]] = None
        #: The clock those two read: settable so a test can walk it instead of
        #: sleeping through :data:`LIMITS_CONFIG_TTL`.
        self._clock: Callable[[], float] = time.monotonic
        self._state_path = state_path or default_state_path()
        self._cores = cores or (os.cpu_count() or 4)
        self._holders: List[dict] = []
        self._queue: List[dict] = []
        #: Processes a memory reclaim left alive (claunch-brdp5): each is
        #: {grant_id, session, requested_by, cls, label, at, pids: [[pid,
        #: birth], ...]}. A record whose pids are gone (or are no longer the
        #: same processes: birth time) stops counting and stops blocking.
        self._leftovers: List[dict] = []
        #: session -> its open window records (claunch-yoqw5), in window.json.
        self._open: Dict[str, List[dict]] = {}
        self._granted_events: Dict[str, asyncio.Event] = {}
        self._history_path = self._state_path.parent / "window-history.jsonl"
        # A borrowed run's output and junit report: too large for the state
        # file every decision rewrites, so each waits in a file of its own.
        self._results_dir = self._state_path.parent / "window-borrow-results"
        self._history: List[dict] = []
        # estimate() answers per (cls, label) from here; every place that
        # changes _history rebinds it to a fresh dict (claunch-9fiyj).
        self._estimates: Dict[Tuple[str, str], Optional[dict]] = {}
        # The hourly whole-log rewrite counts from construction: _load_history
        # already drops expired lines when it reads the file, so a fresh
        # manager has nothing to compact. Starting at 0.0 made the first
        # record of every manager on a host up for over an hour take the
        # rewrite branch, whose write is a background task under a running
        # loop -- the line reached the file only after that task ran
        # (claunch-n95vg.2).
        self._history_pruned_at = time.monotonic()
        self._history_sig: Optional[Tuple[int, int]] = None
        # A rewrite is serialising the whole log (9,008 rows, 5.8 MB on the
        # machine this was measured on) and that ran on the event loop. It is
        # handed to the background pool now (claunch-4tpku); these three say
        # one is in flight, one was asked for while it was, and which lines
        # arrived meanwhile -- those are appended after it lands, so a record
        # made during the rewrite is not overwritten by the older snapshot.
        self._history_rewriting = False
        self._history_rewrite_pending = False
        self._history_pending_lines: List[dict] = []
        # Which daemon this is: entries carry it so a second daemon on the
        # same state file judges only its own sessions (claunch-afmzw).
        self._instance = paths.instance() if instance is None else instance
        self._daemon_pid = os.getpid()
        self._lock_path = self._state_path.parent / "window.lock"
        # The limits the main daemon published, and the overrides set on it
        # from the Window page (claunch-k7x63). Owning the limits: the main
        # daemon on the machine window, or every daemon on its own window.
        self._published: Optional[dict] = None
        self._overrides: dict = {}
        self._limits_meta: dict = {}
        if owns_limits is None:
            owns_limits = self._instance == "" or (
                self._state_path.parent.resolve()
                != (paths.base_home() / "daemon").resolve()
            )
        self._owns_limits = bool(owns_limits)
        #: The test worker pool's scheduler (daemon/pool_scheduler.py,
        #: claunch-i5bqz.4), or None. A sweep that a pool worker can take is
        #: lent to it at acquisition instead of granted here (``wants``), and
        #: the scheduler is told of the loan (``lent``). None, or a ``wants``
        #: that answers None, leaves acquisition exactly as it was.
        self.pool_router = None
        self._lock_handle = None
        self._lock_depth = 0
        self._thread_lock = threading.RLock()
        # Decisions taken while the lock was not had: kept here instead of
        # written over a file a peer may be rewriting, and laid over the file
        # at the next locked operation (claunch-f1lk4).
        self._pending: Optional[dict] = None
        self._unlocked_base: Optional[dict] = None
        self._save_deferred = False
        # A save that failed leaves memory newer than the file; reloading
        # then would roll the window back, so it is skipped until a save works.
        self._saved_ok = True
        # The state file is written by one worker thread once ``start`` runs
        # (the daemon's startup). Building the document here keeps the live
        # holders and queue on the thread that changes them; the write itself
        # -- ``mkstemp`` sat on the loop for 13.879 s on 2026-12-02 -- runs on
        # the worker. Before ``start`` (and in a test driving this manager
        # directly) the write is inline, exactly as before.
        self._state_writer = _StateWriter(self._write_state_text)
        with self._locked():
            self._drop_restored_queue()
            if self._owns_limits:
                # Publish this daemon's limits now: an instance that starts
                # before the next grant must not enforce its own config.
                self._save()

    # ---- the cross-process lock (claunch-afmzw) ------------------------- #

    @contextlib.contextmanager
    def _locked(self):
        with self._thread_lock:
            with self._locked_state():
                yield

    @contextlib.contextmanager
    def _locked_state(self):
        """Hold the state lock and work on the file's current state.

        Re-entrant: the public methods nest (``release_session`` releases),
        and only the outermost entry locks and reloads.
        """
        if self._lock_depth:
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return
        handle = None
        # A peer holds the lock (as opposed to no lock file to be had): the
        # file may be mid-rewrite, so this section's save is deferred.
        contended = False
        try:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(self._lock_path, "a+b")
            wait = LOOP_LOCK_WAIT if _short_wait() else LOCK_WAIT
            deadline = time.monotonic() + wait
            while not _try_flock(handle):
                if time.monotonic() >= deadline:
                    log.warning(
                        "window: state lock %s not taken in %.1fs; deciding on "
                        "this daemon's view, saved once the lock frees",
                        self._lock_path, wait,
                    )
                    handle.close()
                    handle = None
                    contended = True
                    break
                time.sleep(0.02)
        except OSError as exc:
            log.warning("window: state lock unavailable: %s", exc)
            if handle is not None:
                handle.close()
            handle = None
        self._lock_handle = handle
        self._lock_depth = 1
        try:
            self._load()
            self._apply_pending()
            if contended:
                self._unlocked_base = self._snapshot()
            elif self._pending is not None:
                self._pending = None
                self._save()
            self._refresh_history()
            yield
        finally:
            if self._unlocked_base is not None and self._save_deferred:
                self._pending = _merge_delta(
                    self._pending, _delta(self._unlocked_base, self._snapshot())
                )
            self._unlocked_base = None
            self._save_deferred = False
            self._lock_depth = 0
            self._lock_handle = None
            if handle is not None:
                # A decision taken here is not true for another instance until
                # its write lands, so the lock stays held until then: the
                # writer releases it (claunch-we4h7). With nothing pending the
                # file already holds it and this unlocks as it always did.
                if not self._state_writer.hand_over(handle):
                    _unflock(handle)
                    handle.close()

    def _snapshot(self) -> dict:
        return {
            "holders": {h["grant_id"]: dict(h) for h in self._holders},
            "queue": {q["grant_id"]: dict(q) for q in self._queue},
            "overrides": dict(self._overrides),
            "limits_meta": dict(self._limits_meta),
            "open_windows": json.loads(json.dumps(self._open)),
        }

    def _apply_pending(self) -> None:
        """Lay the unsaved decisions over the state just read."""
        pending = self._pending
        if not pending:
            return
        for key in ("holders", "queue"):
            upsert, gone = pending[key]["upsert"], pending[key]["gone"]
            rows = [r for r in getattr(self, "_" + key) if r["grant_id"] not in gone]
            seen = {r["grant_id"] for r in rows}
            rows = [dict(upsert[r["grant_id"]]) if r["grant_id"] in upsert else r
                    for r in rows]
            rows += [dict(r) for gid, r in upsert.items()
                     if gid not in seen and gid in pending[key]["added"]]
            setattr(self, "_" + key, rows)
        self._sort_queue()
        for key in ("overrides", "limits_meta"):
            if key in pending:
                setattr(self, "_" + key, dict(pending[key]))
        if "open_windows" in pending:
            self._open = json.loads(json.dumps(pending["open_windows"]))

    def _mine(self, entry: dict) -> bool:
        """Whether this daemon instance made ``entry`` (absent = the default
        instance: entries written before claunch-afmzw came from it)."""
        return (entry.get("instance") or "") == self._instance

    # ---- open windows (claunch-yoqw5) -------------------------------------- #

    @staticmethod
    def _tracked(entry: dict) -> bool:
        """A ``window run`` made in a session, with its match key."""
        return bool(entry.get("track") and entry.get("session"))

    def _session_kept(self, entry: dict) -> bool:
        """A tracked request of this instance. Its place in the queue is kept
        while its session lives, whatever became of its client: the session's
        liveness alone decides (``_dead``), not ``REATTACH_GRACE``."""
        return self._tracked(entry) and self._mine(entry)

    def _note_open(self, entry: dict, state: str, *, end: Optional[str] = None) -> None:
        """Keep the session's open window record of ``entry`` up to date."""
        if not self._tracked(entry):
            return
        session = str(entry["session"])
        track = entry.get("track") or {}
        rows = self._open.setdefault(session, [])
        rid = entry.get("grant_id")
        rec = next((r for r in rows if r.get("request_id") == rid), None)
        if rec is None:
            rec = {
                "request_id": rid,
                "cls": entry.get("cls"),
                "label": entry.get("label") or "",
                "instance": entry.get("instance") or "",
                "enqueued_at": entry.get("enqueued_at") or entry.get("requested_at"),
            }
            for key in ("summary", "cwd", "fingerprint", "commit", "argv", "task"):
                if key in track:
                    rec[key] = track[key]
            rows.append(rec)
            del rows[:-OPEN_WINDOWS_PER_SESSION]
        rec["state"] = state
        rec["updated_at"] = _utcnow()
        if state == OPEN_DONE:
            rec["end"] = end or "ended"
            result = entry.get("result")
            if isinstance(result, dict) and result:
                rec["result"] = dict(result)
                if result.get("commit"):
                    rec["commit"] = result["commit"]
        else:
            rec.pop("end", None)

    def _open_record(self, session: Optional[str], request_id: str) -> Optional[dict]:
        rows = self._open.get(str(session or "")) or []
        return next((r for r in rows if r.get("request_id") == request_id), None)

    def _prune_open(self) -> bool:
        """Forget the records of this instance's sessions that are gone."""
        changed = False
        for name in list(self._open):
            rows = self._open[name]
            if not rows:
                self._open.pop(name)
                changed = True
                continue
            if any((r.get("instance") or "") != self._instance for r in rows):
                continue
            if self._session_gone(name):
                self._open.pop(name)
                changed = True
        return changed

    @_shared
    def open_windows(self, session: str) -> List[dict]:
        """The session's open window records, oldest first (a read)."""
        return [dict(r) for r in self._open.get(str(session or "")) or []]

    @_shared
    def open_window_lines_for(self, session: str) -> List[str]:
        """The lines a reminder or a restart notice carries for ``session``.

        A read: an ended record stays until ``open_windows_told`` hears that
        a delivery carrying its line landed, so a held or skipped delivery
        does not lose it."""
        return open_window_lines(self._open.get(str(session or "")) or [])

    @_shared
    def open_windows_told(self, session: str, lines: List[str]) -> int:
        """Drop the ended records whose line a landed delivery carried.

        An ended record is told once. Waiting and running records stay until
        they end. Returns how many records were dropped."""
        rows = self._open.get(str(session or "")) or []
        told = set(str(x) for x in lines or ())
        if not rows or not told:
            return 0
        kept = [r for r in rows
                if r.get("state") != OPEN_DONE or open_window_line(r) not in told]
        if len(kept) == len(rows):
            return 0
        if kept:
            self._open[str(session)] = kept
        else:
            self._open.pop(str(session), None)
        self._save()
        return len(rows) - len(kept)

    def _candidates(self, session: str, track: dict) -> List[dict]:
        """Waiters a new request of this session, cwd and command takes the
        place of: tracked, same key, and their client is gone (detached, or
        its pid exited). A waiter whose client still waits is never taken."""
        out = []
        for q in self._queue:
            if not self._session_kept(q) or q.get("borrow"):
                continue
            if not self._same_session(q, session):
                continue
            mine = q.get("track") or {}
            if (mine.get("cwd"), mine.get("fingerprint")) != (track.get("cwd"), track.get("fingerprint")):
                continue
            if q.get("detached_at") or not pid_alive(int(q.get("pid") or 0)):
                out.append(q)
        return out

    @staticmethod
    def _candidate_view(entry: dict) -> dict:
        track = entry.get("track") or {}
        return {"request_id": entry.get("grant_id"), "label": entry.get("label") or "",
                "enqueued_at": entry.get("enqueued_at"), "commit": track.get("commit"),
                "cwd": track.get("cwd")}

    def _same_session(self, entry: dict, session: Optional[str]) -> bool:
        return bool(session) and entry.get("session") == session and self._mine(entry)

    # ---- configuration --------------------------------------------------- #

    @staticmethod
    def _caps_from_config() -> Tuple[int, ...]:
        cfg = store.daemon_config()
        return (
            int(cfg.get("window_sweep_cap", DEFAULT_CAPS["sweep_cap"])),
            int(cfg.get("window_targeted_cap", DEFAULT_CAPS["targeted_cap"])),
            int(cfg.get("window_heavy_cap", DEFAULT_CAPS["heavy_cap"])),
        )

    @staticmethod
    def _borrow_timeout_from_config() -> float:
        try:
            value = float(store.daemon_config().get("window_borrow_timeout", BORROW_TIMEOUT))
        except (TypeError, ValueError):
            return BORROW_TIMEOUT
        return value if value > 0 else BORROW_TIMEOUT

    @staticmethod
    def _max_wait_from_config() -> float:
        try:
            value = float(store.daemon_config().get("window_max_wait", MAX_WAIT))
        except (TypeError, ValueError):
            return MAX_WAIT
        return value if value > 0 and math.isfinite(value) else MAX_WAIT

    def max_wait(self) -> float:
        """The ceiling on one acquire's wait now (``window_max_wait``)."""
        return self._max_wait_src()

    @staticmethod
    def _limits_from_config() -> dict:
        cfg = store.daemon_config()
        return {
            key: int(cfg.get(f"window_{key}", default))
            for key, default in DEFAULT_LIMITS.items()
        }

    def _own_limits(self) -> dict:
        """The limits this daemon would enforce on its own: its config (or
        the injected values), with the Window page's overrides on top."""
        merged = dict(self._config_limits_soon())
        merged.update(self._overrides)
        return merged

    def _config_limits_soon(self) -> dict:
        """Caps and limits from the configured sources, reused for
        :data:`LIMITS_CONFIG_TTL`.

        Returns the cached dict itself, so callers copy before they change
        anything. An injected source is read on every call."""
        now = self._clock()
        hit = self._config_limits
        if hit is not None and now - hit[0] < LIMITS_CONFIG_TTL:
            return hit[1]
        caps = tuple(self._caps_src())
        merged = {"sweep_cap": int(caps[0])}
        # A source that predates the targeted cap (a one-item tuple) reads as
        # "no cap", the value it stood for.
        merged["targeted_cap"] = int(caps[1]) if len(caps) > 1 else DEFAULT_CAPS["targeted_cap"]
        merged["heavy_cap"] = int(caps[2]) if len(caps) > 2 else DEFAULT_CAPS["heavy_cap"]
        merged.update({k: int(v) for k, v in dict(self._limits_src()).items()})
        if self._config_limits_cacheable:
            self._config_limits = (now, merged)
        return merged

    def _all_limits(self) -> dict:
        """The limits in force: the owner's own, or what the owner published.

        An instance that does not own the limits falls back to its own config
        only while nothing was ever published (no main daemon has run on this
        machine window yet)."""
        if self._owns_limits or not self._published:
            return self._own_limits()
        merged = self._own_limits()
        merged.update(self._published)
        return merged

    def _sweep_cap(self) -> int:
        limits = self._all_limits()
        return max(1, int(limits.get("sweep_cap", DEFAULT_CAPS["sweep_cap"])))

    def _targeted_cap(self) -> int:
        """How many targeted grants may be held at once; 0 = no cap."""
        limits = self._all_limits()
        return max(0, int(limits.get("targeted_cap", DEFAULT_CAPS["targeted_cap"])))

    def _heavy_cap(self) -> int:
        """How many heavy grants may be held at once (at least 1)."""
        limits = self._all_limits()
        return max(1, int(limits.get("heavy_cap", DEFAULT_CAPS["heavy_cap"])))

    def _limits(self) -> dict:
        limits = self._all_limits()
        return {k: limits.get(k, v) for k, v in DEFAULT_LIMITS.items()}

    def _class_width(self, cls: str) -> int:
        key = "sweep_width" if cls == SWEEP else "targeted_width"
        return max(1, int(self._limits().get(key, DEFAULT_LIMITS[key])))

    def _held_width(self, holder: dict) -> int:
        # A holder persisted before widths were recorded is charged its
        # class ceiling: over-counting delays a grant, under-counting
        # overloads the machine.
        if holder.get("cls") == HEAVY:
            # A heavy run is not a pytest run: it spends no worker budget.
            return 0
        workers = holder.get("workers")
        return int(workers) if workers else self._class_width(holder.get("cls", TARGETED))

    def workers_in_use(self) -> int:
        return sum(self._held_width(h) for h in self._holders)

    def _configured_budget(self) -> int:
        return int(self._limits().get("worker_budget", DEFAULT_LIMITS["worker_budget"]))

    def _budget(self) -> int:
        """The budget grants are decided against: the configured one (no
        AIMD below it since claunch-xavjh.6). 0 = off."""
        return self._configured_budget()

    def _budget_left(self) -> Optional[int]:
        """Workers the budget still allows; None when the budget is off.

        Unwindowed test load (:meth:`unwindowed_charges`) is spent from the
        budget here, the one place grants read it.
        """
        budget = self._budget()
        if budget <= 0:
            return None
        return budget - self.workers_in_use() - self.unwindowed_charge()

    def unwindowed_charges(self) -> List[dict]:
        """What the unwindowed load costs the budget, per session group.

        The scan's snapshot comes from a worker thread (it is never taken
        here). A process covered by the window is left out even when its own
        environment lacks the grant: the pytest plugin acquires inside the
        pytest process, so that process's ``/proc/<pid>/environ`` (fixed at
        exec) never shows it -- a holder's or waiter's pid, and every member
        process descending from one, is the window's already. The charge per
        group is its worker count (at least 1), capped at the targeted
        class's width: one unwindowed run costs at most what one targeted
        grant could have spent.
        """
        source = self.unwindowed
        if source is None:
            return []
        try:
            snap = source.snapshot()
        except Exception:  # a broken scanner must not stop grants
            log.exception("window: unwindowed snapshot unreadable")
            return []
        if not snap or not snap.get("charge", True):
            return []
        covered = self.covered_pids()
        cap = self._class_width(TARGETED)
        out = []
        for group in snap.get("groups") or []:
            left = window_unwindowed.uncovered_members(group, covered)
            if left is not None:
                processes = len(left)
                workers = sum(1 for m in left if m[2])
            else:
                processes = int(group.get("processes") or 0)
                workers = int(group.get("workers") or 0)
            if processes <= 0:
                continue
            out.append({
                "session": group.get("session"),
                "instance": group.get("instance") or "",
                "processes": processes,
                "workers": workers,
                "charge": min(max(1, workers), cap),
                "orphan": bool(group.get("orphan")),
            })
        return out

    def covered_pids(self) -> set:
        """The pids of the window's holders and waiters."""
        return {int(e.get("pid") or 0) for e in self._holders + self._queue} - {0}

    def unwindowed_charge(self) -> int:
        return sum(c["charge"] for c in self.unwindowed_charges())

    def _unwindowed_reason(self) -> str:
        parts = [
            f"session {c['session']}{' (orphaned)' if c['orphan'] else ''}: "
            f"{c['processes']} process(es), charged {c['charge']}"
            for c in self.unwindowed_charges()[:4]
        ]
        return "unwindowed load " + "; ".join(parts) if parts else ""

    # ---- worker lanes (claunch-xavjh) ---------------------------------- #
    #
    # The worker budget is cut into three lanes: A for targeted runs only, B
    # for sweeps only, and C -- what the budget leaves -- for either. A sweep
    # no longer needs an empty window: it starts while targeted runs use at
    # most lane A, so lane A keeps running small tests through a sweep's
    # ten minutes and lane B keeps a sweep startable however many targeted
    # runs queue (targeted runs already in lane C finish beside it). The operator's ruling (thread th-30da07, option 1) is what
    # replaced the exclusive sweep of claunch-1dre with this bounded overlap;
    # each grant records the most workers that ran beside it
    # (``overlap_workers``) so a sweep's result can be judged afterwards.

    def _lanes(self) -> Optional[Tuple[int, int, int]]:
        """Lane sizes (A targeted, B sweep, C shared) in workers, or None
        when lanes are off (both lane limits 0, or the budget off).

        A and B scale down in proportion when they do not fit the budget;
        C keeps the remainder."""
        limits = self._limits()
        a = max(0, int(limits.get("lane_targeted") or 0))
        b = max(0, int(limits.get("lane_sweep") or 0))
        configured = self._configured_budget()
        if configured <= 0 or (a <= 0 and b <= 0):
            return None
        if a + b > configured:
            a, b = configured * a // (a + b), configured * b // (a + b)
        return a, b, max(0, configured - a - b)

    def lanes_view(self) -> Optional[dict]:
        lanes = self._lanes()
        if lanes is None:
            return None
        a, b, c = lanes
        return {
            "targeted": a,
            "sweep": b,
            "shared": c,
            "targeted_used": self._used(TARGETED),
            "sweep_used": self._used(SWEEP),
        }

    def _used(self, cls: str) -> int:
        """Workers this class holds; unwindowed test load counts as targeted."""
        used = sum(self._held_width(h) for h in self._holders if h.get("cls") == cls)
        if cls == TARGETED:
            used += self.unwindowed_charge()
        return used

    @staticmethod
    def _background(entry: Optional[dict]) -> bool:
        """A background sweep: requested below priority 0 (the post-merge
        sweep), or a holder granted as one. Its grant is held to lane B
        (claunch-xavjh.2), so it never shares lane C with targeted runs."""
        if not entry:
            return False
        if entry.get("background"):
            return True
        try:
            return int(entry.get("priority") or 0) < 0
        except (TypeError, ValueError):
            return False

    def _lane_room(self, cls: str, sweep_present: bool, entry: Optional[dict] = None) -> int:
        """Workers a grant of this class may take now under the lanes."""
        a, b, c = self._lanes()
        if cls == SWEEP:
            # The targeted runs past lane A are in lane C, which the sweep
            # would share.
            spill = max(0, self._used(TARGETED) - a)
            room = b + c - self._used(SWEEP) - spill
            if self._background(entry):
                # A background sweep stays inside lane B: targeted runs keep
                # lanes A and C while it runs (claunch-xavjh.2).
                room = min(room, b - self._used(SWEEP))
            return room
        # A sweep that holds or waits ahead closes lane C to new targeted
        # grants: writer preference, narrowed to the shared lane.
        limit = a if sweep_present else a + c
        spill = max(0, self._used(SWEEP) - b)
        if not sweep_present:
            limit -= spill
        return limit - self._used(TARGETED)

    def _need(self, cls: str, entry: Optional[dict] = None) -> int:
        """The narrowest grant this request starts with (elastic width)."""
        entry = entry or {}
        requested = entry.get("requested")
        ceiling = self._class_width(cls)
        if requested:
            ceiling = min(ceiling, max(1, int(requested)))
        floor = entry.get("min_workers")
        if floor and self._floor_lapsed(entry):
            # The requester's patience for a wide grant ran out
            # (claunch-xavjh.9): it starts on what is free, like any run.
            floor = None
        if not floor:
            floor = (
                int(self._limits().get("sweep_min_width", DEFAULT_LIMITS["sweep_min_width"]))
                if cls == SWEEP
                else 1
            )
        need = min(max(1, int(floor)), ceiling)
        lanes = self._lanes()
        if lanes is not None:
            a, b, c = lanes
            # A lane smaller than the floor (a budget the AIMD lowered) must
            # still be able to grant, or the class would wait forever.
            if cls == SWEEP:
                lane = b if self._background(entry) else b + c
            else:
                lane = a + c
            need = min(need, max(1, lane))
        return max(1, need)

    @staticmethod
    def _floor_lapsed(entry: dict) -> bool:
        """Has a ``min_workers`` floor with a ``min_until`` deadline expired?

        A floor without a deadline holds for the whole wait, as it always has.
        With one, the request waits for that width only until the deadline,
        then takes the default floor (1 for a targeted run): a large selection
        given one worker at a busy moment kept that width for the whole run
        (claunch-xavjh.9, 268 modules on one worker for 40+ minutes), and a
        short wait for a wider grant costs less than that."""
        until = entry.get("min_until")
        if not until:
            return False
        try:
            return time.time() >= float(until)
        except (TypeError, ValueError):
            return True

    def _width(
        self, cls: str, requested: Optional[int], entry: Optional[dict] = None
    ) -> int:
        """The xdist width a grant made now would carry."""
        if self._lanes() is not None:
            # Under lanes the lane room is the width rule; advisory_n's
            # cores-per-run split would cut a sweep below its floor.
            width = self._class_width(cls)
            if requested:
                width = min(width, max(1, int(requested)))
            room = self._lane_room(cls, self._sweep_present(cls, entry), entry)
            return max(1, min(width, room))
        width = min(self._class_width(cls), self.advisory_n(extra=1))
        if requested:
            width = min(width, max(1, int(requested)))
        if entry is not None and entry.get("min_workers"):
            # A floor the request waited for is the width it gets, even where
            # the cores-per-run split is narrower (claunch-xavjh.9).
            width = max(width, self._need(cls, entry))
        left = self._budget_left()
        if left is not None:
            width = min(width, max(1, left))
        return max(1, width)

    def _sweep_present(self, cls: str, entry: Optional[dict] = None) -> bool:
        """For a targeted grant: does a sweep that may use lane C hold, or
        wait ahead of it?

        A background sweep does not count: it is held to lane B
        (claunch-xavjh.2), so lane C stays open to targeted runs beside it.
        ``entry["sweep_ahead"]`` is set where the queue order is known
        (:meth:`_blocker`); without it (a status read) any waiting sweep
        counts."""
        if cls != TARGETED:
            return False
        if any(h.get("cls") == SWEEP and not self._background(h) for h in self._holders):
            return True
        if entry is not None and "sweep_ahead" in entry:
            return bool(entry["sweep_ahead"])
        return any(
            q.get("cls") == SWEEP and not self._background(q)
            and not q.get("borrow") and not q.get("detached_at")
            for q in self._queue
        )

    def _note_overlap(self) -> None:
        """Raise each holder's ``overlap_workers`` to what runs beside it now.

        Called at every grant: releases only lower the load, so the peak of a
        hold is reached at a grant. Unwindowed load counts as it was scanned
        at that moment."""
        total = self.workers_in_use() + self.unwindowed_charge()
        for holder in self._holders:
            beside = total - self._held_width(holder)
            if beside > int(holder.get("overlap_workers") or 0):
                holder["overlap_workers"] = beside

    # ---- persistence ------------------------------------------------------ #

    def _load(self) -> None:
        """Read the persisted window, if any. Reaping is deliberately NOT done
        here: on boot the sessions that held grants may still be restoring, so
        death is judged lazily at the next acquire/status instead."""
        if not self._saved_ok:
            return
        if not self._state_writer.idle():
            # A document newer than the file is still being written. Loading
            # now would roll the in-memory window back to the older file, so
            # the save that is in flight is the state (last write wins).
            return
        try:
            doc = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if doc.get("version") != _STATE_VERSION:
            return
        self._holders = list(doc.get("holders") or [])
        self._queue = list(doc.get("queue") or [])
        self._leftovers = [dict(r) for r in (doc.get("leftovers") or []) if isinstance(r, dict)]
        opened = doc.get("open_windows")
        self._open = {
            str(name): [dict(r) for r in rows if isinstance(r, dict)]
            for name, rows in (opened.items() if isinstance(opened, dict) else ())
            if isinstance(rows, list) and rows
        }
        limits = doc.get("limits")
        if isinstance(limits, dict):
            self._published = _clean_limits(limits.get("values")) or None
            self._overrides = _clean_limits(limits.get("overrides"))
            self._limits_meta = {
                k: limits.get(k) for k in ("by", "set_by", "set_at") if limits.get(k)
            }

    def _drop_restored_queue(self) -> None:
        """Forget the waiters a previous daemon process left on disk.

        A queued request is a long-poll on a connection, and no connection
        outlives the process that accepted it: the client was answered with a
        connection error. An entry restored here has nobody behind it, and
        granting it later recorded a holder no one would release
        (claunch-zawnr) -- unless its client sent a ``request_id`` and still
        runs: that client asks again with the id, so the entry is kept
        detached for it (``_detach``, ``_rejoin``).
        Holders are kept -- a grant outlives its request by design.

        Only a waiter whose daemon process is gone is dropped. Building a
        manager is not proof that the previous daemon exited: a process that
        opens the machine's file with this instance name while its daemon
        serves -- a pytest of a tree from before claunch-llmi1, run by the
        delayed-sweep runner with the real base home -- otherwise emptied the
        live daemon's queue, and every waiter came back ``cancelled`` within
        one poll (claunch-ersj2.1).
        """
        mine = [
            q for q in self._queue
            if self._mine(q) and not pid_alive(int(q.get("daemon_pid") or 0))
        ]
        # A waiter whose client asked to come back (``request_id``) and still
        # runs keeps its place for REATTACH_GRACE (``_detach``).
        kept = [q for q in mine if self._reattachable(q)]
        for entry in kept:
            entry.setdefault("detached_at", time.time())
        mine = [q for q in mine if q not in kept]
        if kept:
            log.info("window: kept %d waiter(s) of the previous daemon for "
                     "their clients to rejoin", len(kept))
            if not mine:
                self._save()
        if not mine:
            return
        for entry in mine:
            self._record(entry, "disconnected")
        log.info("window: dropped %d waiter(s) left by the previous daemon",
                 len(mine))
        # Another instance's waiters, and this instance's on a daemon that
        # still runs, are long-polls on a process that lives on.
        dropped = {q["grant_id"] for q in mine}
        self._queue = [q for q in self._queue if q["grant_id"] not in dropped]
        self._save()

    def _save(self) -> None:
        if self._unlocked_base is not None:
            # Written now, this view would replace what the lock's holder is
            # saving; ``_locked`` keeps the change for the next locked pass.
            self._save_deferred = True
            return
        doc = {
            "version": _STATE_VERSION,
            "saved_at": _utcnow(),
            "holders": self._holders,
            "queue": self._queue,
        }
        if self._leftovers:
            doc["leftovers"] = self._leftovers
        if self._open:
            doc["open_windows"] = self._open
        if self._owns_limits:
            # The owner republishes on every save, so an edit of its config
            # keys reaches the other instances with the next decision.
            self._published = self._own_limits()
        if self._published or self._overrides:
            doc["limits"] = {
                "values": self._published or {},
                "overrides": self._overrides,
                **self._limits_meta,
            }
            if self._owns_limits:
                doc["limits"]["by"] = self._instance or "default"
        text = json.dumps(doc, indent=1, ensure_ascii=False)
        # The newest document replaces one still waiting for the writer, so a
        # burst of decisions costs one write, and the caller does not wait for
        # the disk (claunch-we4h7).
        self._state_writer.submit(text)

    def _write_state_text(self, text: str) -> None:
        """Replace the state file with ``text``.

        Runs on the writer thread when one is started and inline otherwise (a
        test, or before :meth:`start`). A failure is logged and remembered,
        never raised: the in-memory window is the arbiter, and a failed save
        must not fail the grant it was recording.
        """
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(self._state_path) as tmp:
                tmp.write_text(text, encoding="utf-8")
                atomic.replace(tmp, self._state_path)
            self._saved_ok = True
        except OSError as exc:
            self._saved_ok = False
            log.warning("window: state not saved: %s", exc)

    # ---- off-loop persistence (claunch-we4h7) --------------------------- #

    def start(self) -> None:
        """Start the worker that writes the state file.

        The daemon calls this once at startup. Until it runs, :meth:`_save`
        writes inline, so a test that drives this manager directly still sees
        the file after the call that changed it.
        """
        self._state_writer.start()

    def flush(self, timeout: float = STATE_FLUSH_TIMEOUT) -> bool:
        """Wait until the state file has caught up with memory."""
        return self._state_writer.flush(timeout)

    def close(self, timeout: float = STATE_FLUSH_TIMEOUT) -> None:
        """Write what is pending, then stop the writer (daemon shutdown)."""
        self._state_writer.close(timeout)

    # ---- run history (7 days) ------------------------------------------- #

    def _history_cutoff(self, now: Optional[float] = None) -> float:
        return (time.time() if now is None else now) - HISTORY_RETENTION

    def _history_signature(self) -> Optional[Tuple[int, int]]:
        try:
            st = self._history_path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _refresh_history(self) -> None:
        """Re-read the log when another daemon process appended to it."""
        sig = self._history_signature()
        if sig is not None and sig != self._history_sig:
            self._load_history()
            self._history_sig = self._history_signature()

    def _load_history(self) -> None:
        """Read the kept days of the log; expired lines are dropped here."""
        try:
            lines = self._history_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        cutoff = self._history_cutoff()
        kept = []
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if (_parse_ts(entry.get("ended_at")) or 0) >= cutoff:
                kept.append(entry)
        self._history = kept
        self._estimates = {}
        if len(kept) != len(lines):
            self._rewrite_history()

    def _rewrite_history(self) -> None:
        """The log as it stands now, written whole -- on the loop thread.

        Kept for the load path, which runs before anything can record into the
        log; a record made while the daemon serves schedules the rewrite
        instead (:meth:`_schedule_history_rewrite`)."""
        self._write_history_rows(list(self._history))
        self._history_pruned_at = time.monotonic()
        self._history_sig = self._history_signature()

    def _write_history_rows(self, rows: List[dict]) -> None:
        """Serialise and replace the log. Runs in the background pool: it is
        given a snapshot, never the live list."""
        try:
            self._history_path.parent.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(self._history_path) as tmp:
                tmp.write_text(
                    "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in rows),
                    encoding="utf-8",
                )
                atomic.replace(tmp, self._history_path)
        except OSError as exc:
            log.warning("window: history not rewritten: %s", exc)

    def _append_history_lines(self, lines: List[dict]) -> None:
        try:
            self._history_path.parent.mkdir(parents=True, exist_ok=True)
            with self._history_path.open("a", encoding="utf-8") as fh:
                for line in lines:
                    fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError as exc:
            log.warning("window: history line not written: %s", exc)

    def _schedule_history_rewrite(self) -> None:
        """Rewrite the log without holding the loop.

        Called from :meth:`_record`: when a loop is running -- every daemon
        path -- the write is a task on the background pool. A caller with no
        loop (a constructor, a test driving the manager directly) gets the
        old synchronous rewrite, so the file is never left behind.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._rewrite_history()
            return
        self._history_rewrite_pending = True
        loop.create_task(self._rewrite_history_off_loop())

    async def _rewrite_history_off_loop(self) -> None:
        """One rewrite, in the background pool, from a snapshot taken here.

        A record that arrives while it runs has already gone into memory (and
        into the next snapshot); its line is queued instead of appended, and
        appended once this snapshot lands, so the replace cannot swallow it.
        """
        if self._history_rewriting:
            return
        self._history_rewriting = True
        self._history_rewrite_pending = False
        rows = list(self._history)
        try:
            await pools.background(self._write_history_rows, rows)
        except Exception:
            log.exception("window: history rewrite failed")
        finally:
            self._history_rewriting = False
            self._history_pruned_at = time.monotonic()
            self._history_sig = self._history_signature()
            pending, self._history_pending_lines = self._history_pending_lines, []
            if pending:
                self._append_history_lines(pending)

    def _prune_history(self) -> bool:
        cutoff = self._history_cutoff()
        before = len(self._history)
        self._history = [
            e for e in self._history if (_parse_ts(e.get("ended_at")) or 0) >= cutoff
        ]
        self._estimates = {}
        return len(self._history) != before

    def _record(self, entry: dict, end: str, *, reason: Optional[str] = None,
                left=None) -> None:
        """One finished grant or abandoned wait, into the 7-day log.

        ``reason`` says why the daemon ended it when ``end`` alone does not
        (``holder exited`` / ``pid reused`` for a reaped bound grant).
        ``left`` are pids a reclaim could not end (claunch-brdp5)."""
        ended_at = _utcnow()
        requested = entry.get("requested_at") or entry.get("enqueued_at")
        acquired = entry.get("acquired_at")
        line = {
            "grant_id": entry.get("grant_id"),
            "cls": entry.get("cls"),
            "session": entry.get("session"),
            "requested_by": entry.get("requested_by"),
            "instance": entry.get("instance") or "",
            "pid": entry.get("pid"),
            "label": entry.get("label") or "",
            "workers": entry.get("workers"),
            # The most workers that ran beside this grant (claunch-xavjh):
            # under lanes a sweep shares the machine with lane A.
            "overlap_workers": entry.get("overlap_workers"),
            "forced": bool(entry.get("forced")),
            "requested_at": requested,
            "acquired_at": acquired,
            "ended_at": ended_at,
            "wait_seconds": _seconds_between(requested, acquired or ended_at),
            "held_seconds": _seconds_between(acquired, ended_at) if acquired else None,
            "end": verdict_end(entry, end),
            "result": entry.get("result"),
        }
        if reason:
            line["reason"] = reason
        if left:
            line["left"] = [int(p) for p in left]
        if entry.get("verdict"):
            line["verdict"] = dict(entry["verdict"])
        if entry.get("handed_off"):
            line["handed_off"] = dict(entry["handed_off"])
        borrow = entry.get("borrow")
        if borrow:
            line["borrowed_by"] = borrow.get("machine")
        if end != "session_exited":
            self._note_open(entry, OPEN_DONE, end=line["end"])
        self._history.append(line)
        self._estimates = {}
        prune = (
            self._prune_history()
            or time.monotonic() - self._history_pruned_at > HISTORY_PRUNE_EVERY
        )
        if self._history_rewriting:
            # An older snapshot is about to replace the file; this line is
            # appended once that lands, so the replace cannot swallow it.
            # (It is in memory too, so a following rewrite carries it.)
            self._history_pending_lines.append(line)
        elif not prune:
            # Without a prune coming, the line goes straight to the log and
            # the rewrite -- snapshot or not -- would only repeat it.
            self._append_history_lines([line])
            self._history_sig = self._history_signature()
        if prune:
            # The line is in the snapshot the rewrite takes; appending it
            # here as well would duplicate it.
            self._schedule_history_rewrite()

    @_shared
    def report_result(self, grant_id: str, result) -> bool:
        """Attach a run's result to a live grant. False = no such holder.

        The reporter is the pytest that ran under the grant (``tests/
        conftest.py``); a nested pytest reports into its parent's grant, so
        the owner that releases it later carries the result into the log.
        """
        cleaned = clean_result(result)
        holder = next((h for h in self._holders if h["grant_id"] == grant_id), None)
        if holder is None or cleaned is None:
            return False
        holder["result"] = cleaned
        self._save()
        return True

    @_shared
    def history(
        self,
        *,
        days: Optional[float] = None,
        cls: Optional[str] = None,
        session: Optional[str] = None,
        limit: int = 50,
    ) -> dict:
        """The kept log, newest first, with statistics over the same filter."""
        span = HISTORY_RETENTION_DAYS if not days else min(float(days), HISTORY_RETENTION_DAYS)
        cutoff = time.time() - span * 86400.0
        rows = [
            e
            for e in self._history
            if (_parse_ts(e.get("ended_at")) or 0) >= cutoff
            and (not cls or e.get("cls") == cls)
            # A session name is this instance's (claunch-afmzw).
            and (not session or self._same_session(e, session))
        ]
        return {
            "retention_days": HISTORY_RETENTION_DAYS,
            "days": span,
            "stats": self._stats(rows),
            "entries": list(reversed(rows))[: max(0, int(limit))],
            "total": len(rows),
        }

    @staticmethod
    def _stats(rows: List[dict]) -> dict:
        """Per-class counts over ``rows`` -- the caller's already-filtered log.

        ``gave_up_waiting`` counts only rows whose wait ran into the ceiling
        (``end == "timeout"``): those are the requests that waited and then
        gave up. It used to be ``len(mine) - len(runs)``, every row that got
        no grant, which read as "gave up" but was mostly ``reaped`` (the
        holding session ended), ``disconnected`` (its client went away) and
        ``cancelled`` (a person withdrew it) -- requests nobody abandoned
        after waiting (claunch-d4klf). ``no_grant_ends`` carries that whole
        breakdown, so a reader can still see the rows the narrower count
        leaves out. A granted row can never end ``timeout``: ``_unqueue``
        only applies to queued entries.
        """
        by_class = {}
        for cls in CLASSES:
            mine = [r for r in rows if r.get("cls") == cls]
            runs = [r for r in mine if r.get("acquired_at")]
            outcomes: Dict[str, int] = {}
            for r in runs:
                outcome = (r.get("result") or {}).get("outcome") or "unreported"
                outcomes[outcome] = outcomes.get(outcome, 0) + 1
            # Grant-less rows by how they ended. Counted from ``mine``, the
            # same population ``runs`` is taken from, so the two never
            # disagree about which rows exist.
            by_end: Dict[str, int] = {}
            for r in mine:
                if r.get("acquired_at"):
                    continue
                end = r.get("end") or "unreported"
                by_end[end] = by_end.get(end, 0) + 1
            by_class[cls] = {
                "runs": len(runs),
                "gave_up_waiting": by_end.get("timeout", 0),
                "no_grant_ends": by_end,
                "forced": sum(1 for r in runs if r.get("forced")),
                "outcomes": outcomes,
                "wait_seconds": _spread(
                    [r["wait_seconds"] for r in runs if r.get("wait_seconds") is not None]
                ),
                "held_seconds": _spread(
                    [r["held_seconds"] for r in runs if r.get("held_seconds") is not None]
                ),
            }
        sessions: Dict[str, int] = {}
        for r in rows:
            if r.get("acquired_at"):
                who = r.get("session") or f"pid {r.get('pid')}"
                sessions[who] = sessions.get(who, 0) + 1
        top = sorted(sessions.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        return {"classes": by_class, "top_sessions": [{"holder": k, "runs": v} for k, v in top]}

    # ---- reaping ------------------------------------------------------------ #

    def _session_gone(self, name: str) -> bool:
        if self._manager is None:
            return False
        try:
            session = self._manager.get(name)
        except Exception:
            # Not known yet is not gone while the boot is still bringing the
            # previous fleet back: those sessions are added one by one over a
            # minute or more, and judging them before that reaped every
            # waiter kept for its client to rejoin (claunch-qzomq, the
            # mechanism of claunch-jif51). Once the restore is over, a name
            # the daemon never heard of is gone.
            return not getattr(self._manager, "restore_pending", False)
        return bool(getattr(session, "exited", False))

    def _dead(self, entry: dict, *, waiting: bool = False) -> bool:
        """A holder/waiter nobody is behind: dead session, or a sessionless
        (manual) entry whose pid is gone.

        A *bound* entry (``bound``: the requesting process holds the grant
        for its own lifetime -- a pytest run through ``test_window``) is dead
        when that pid is, whether or not its session lives on: a run killed
        by a shell ``timeout`` or a daemon restart otherwise left its grant
        held under a live session (claunch-zawnr). A grant taken with
        ``claunch window acquire`` is not bound -- that process exits at once
        and the session releases the grant later.
        """
        if entry.get("bound") and (entry.get("pid") or 0) > 0:
            if bound_exit_reason(entry) is not None:
                if not (waiting and self._session_kept(entry)):
                    return True
                # A tracked waiter outlives its client while its session
                # lives (claunch-yoqw5): the session below decides.
            elif not waiting:
                return False
        if not self._mine(entry):
            # Another daemon instance's entry (claunch-afmzw): its sessions
            # are not in this manager, so their liveness is not ours to
            # judge -- that daemon's exit hook releases them. A waiter is a
            # long-poll on that daemon's process and dies with it.
            if waiting:
                owner = int(entry.get("daemon_pid") or 0)
                return owner > 0 and not pid_alive(owner)
            if entry.get("session"):
                # Its daemon judges the session; once that daemon is gone and
                # no process serves the instance any more, nobody will
                # (claunch-afmzw.3). A restarted daemon keeps its sessions
                # and judges them itself, so a live instance is left alone.
                owner = int(entry.get("daemon_pid") or 0)
                return (
                    owner > 0
                    and not pid_alive(owner)
                    and not _instance_served(entry.get("instance") or "")
                )
            pid = entry.get("pid") or 0
            return not pid_alive(pid)
        session = entry.get("session")
        if session:
            return self._session_gone(session)
        pid = entry.get("pid") or 0
        return not pid_alive(pid)

    def note_teardown(self, why: str) -> None:
        """The daemon is tearing its sessions down (``why``: "restart" or
        "stop"). A holder or waiter reaped from now on died with that
        teardown, and its history row says so (claunch-hco3e): on 2026-12-15
        16:42 a restart's teardown ended six runs (w2 ``997 ubt`` among them)
        and the log read only ``holder exited``, the same as a crash."""
        self._teardown = str(why or "stop")

    def _teardown_reason(self, reason: Optional[str]) -> Optional[str]:
        """``reason`` with the teardown named, while one is under way."""
        why = getattr(self, "_teardown", None)
        if not why:
            return reason
        label = f"daemon {why} teardown"
        return f"{label}: {reason}" if reason else label

    def _reap(self) -> bool:
        """Drop dead holders and waiters. Returns True if anything changed."""
        before_h = len(self._holders)
        before_q = len(self._queue)
        dead = [h for h in self._holders if self._dead(h)]
        for holder in dead:
            self._record(holder, "reaped",
                         reason=self._teardown_reason(bound_exit_reason(holder)))
        self._holders = [h for h in self._holders if h not in dead]
        # A waiter dropped here is recorded like a holder: before, it left the
        # queue without a history row, so a run that lost its place to a
        # restart could not be counted in ``claunch window history``
        # (claunch-jif51).
        gone = [q for q in self._queue if self._dead(q, waiting=True)]
        for entry in gone:
            self._record(entry, "reaped",
                         reason=self._teardown_reason(bound_exit_reason(entry)))
        self._queue = [q for q in self._queue if q not in gone]
        now = time.time()
        for q in self._queue:
            # A tracked waiter whose client exited before its long-poll said
            # so: detached, so the place is not granted to nobody.
            if (self._session_kept(q) and not q.get("detached_at")
                    and q.get("bound") and bound_exit_reason(q) is not None):
                q["detached_at"] = now
        lapsed = [
            q for q in self._queue
            if q.get("detached_at") and not self._session_kept(q)
            and now - float(q["detached_at"]) > REATTACH_GRACE
        ]
        for entry in lapsed:
            self._record(entry, "disconnected")
        self._queue = [q for q in self._queue if q not in lapsed]
        dropped = before_h - len(self._holders) + before_q - len(self._queue)
        if dropped:
            log.info("window: reaped %d dead holder/waiter entr(ies)", dropped)
        pruned = self._prune_open()
        return self._expire_borrows() or dropped > 0 or pruned

    def _expire_borrows(self, now: Optional[float] = None) -> bool:
        """Revoke every borrow whose borrower stopped beating (claunch-ohsyx).

        A borrow whose result is in is left alone: nothing more is owed by
        the borrower, and the waiter collects it at its next await.

        The deadline runs on ``time.monotonic()``: this machine's wall clock
        steps back ~0.6 s every ~32 s and is corrected forward again
        (claunch-qf4vx.1), and a forward correction used to end a borrow whose
        borrower was still beating (claunch-trh9f.17.1). A borrow written
        before the switch has no ``last_beat_mono``; its wall-clock beat is
        read instead.
        """
        now = time.time() if now is None else now
        timeout = self._borrow_timeout_src()
        mono = time.monotonic()

        def silent(borrow: dict) -> bool:
            beat = borrow.get("last_beat_mono")
            if beat is None or mono < float(beat):
                # No monotonic beat yet, or one persisted before a reboot
                # (the monotonic clock restarts at boot, so the stored value
                # reads as the future): fall back to the wall-clock beat. With
                # neither field present the beat reads as 0, so a borrow with
                # no trace of a heartbeat has long lapsed and expires here.
                return now - float(borrow.get("last_beat") or 0) > timeout
            return mono - float(beat) > timeout

        lost = [
            q for q in self._queue
            if q.get("borrow") and not q["borrow"].get("result_file")
            and silent(q["borrow"])
        ]
        for entry in lost:
            self._revoke(entry, "heartbeat-lost", now=now)
        return bool(lost)

    # ---- granting ----------------------------------------------------------- #

    def _blocker(
        self,
        cls: str,
        session: Optional[str],
        ahead: List[dict],
        instance: Optional[str] = None,
        entry: Optional[dict] = None,
    ) -> Optional[str]:
        """Why a request of this class cannot be granted now, or None.

        ``ahead`` is the part of the queue that outranks the request. The
        reason is returned to the requester, so a refused caller learns which
        rule it met instead of guessing from the holder list. ``instance`` is
        the daemon instance the requesting session runs under (None = this
        one): session names are per instance, so ``s92`` here and ``s92`` on
        another instance are two sessions.
        """
        instance = self._instance if instance is None else instance
        if cls == HEAVY:
            return self._heavy_blocker(ahead)
        # Heavy runs are a lane of their own: they neither block nor are
        # blocked by the pytest classes below.
        ahead = [q for q in ahead if q.get("cls") != HEAVY]
        if self._lanes() is not None:
            return self._lane_blocker(cls, session, ahead, instance, entry)
        pytest_holders = [h for h in self._holders if h.get("cls") != HEAVY]
        if cls == SWEEP:
            if pytest_holders:
                # Name what is holding it: an artifact cleanup asks as SWEEP and
                # was told "a sweep is exclusive" while a targeted run held the
                # window, which sent four sessions hunting for a sweep that was
                # not there (claunch-q4cqy.2).
                who = ", ".join(
                    f"{h['cls']}:{h.get('session') or h.get('label') or 'daemon'}"
                    for h in pytest_holders[:4]
                )
                more = "" if len(pytest_holders) <= 4 else f" (+{len(pytest_holders) - 4})"
                return f"the window is held by {who}{more}; a sweep needs it empty"
            unwindowed = self._unwindowed_reason()
            if unwindowed:
                # Test load running without a grant: a sweep is exclusive,
                # and it would run beside that load all the same.
                return f"{unwindowed}; a sweep needs the machine free of test load"
            return None
        if any(h["cls"] == SWEEP for h in self._holders):
            return "a sweep holds the window"
        if any(q["cls"] == SWEEP for q in ahead):
            return "a sweep is queued ahead (writer preference)"
        capped = self._targeted_cap_blocker()
        if capped:
            return capped
        per_session = int(
            self._limits().get(
                "targeted_per_session", DEFAULT_LIMITS["targeted_per_session"]
            )
        )
        if session and per_session > 0:
            mine = sum(
                1
                for h in self._holders
                if h["cls"] == TARGETED
                and h.get("session") == session
                and (h.get("instance") or "") == instance
            )
            if mine >= per_session:
                return (
                    f"session {session} already holds {mine} targeted grant(s); "
                    f"the limit is {per_session} per session"
                )
        left = self._budget_left()
        if left is not None and left < 1:
            unwindowed = self._unwindowed_reason()
            if unwindowed:
                return f"the worker budget ({self._budget()}) is spent ({unwindowed})"
            return f"the worker budget ({self._budget()}) is spent"
        if left is not None and entry is not None and entry.get("min_workers"):
            need = self._need(cls, entry)
            if left < need:
                return (
                    f"the worker budget has {left} free worker(s); "
                    f"this run waits for {need}"
                )
        return None

    def _lane_blocker(
        self,
        cls: str,
        session: Optional[str],
        ahead: List[dict],
        instance: str,
        entry: Optional[dict],
    ) -> Optional[str]:
        """:meth:`_blocker` under worker lanes (claunch-xavjh)."""
        a, b, c = self._lanes()
        need = self._need(cls, entry)
        if cls == SWEEP:
            sweep_cap = self._sweep_cap()
            sweeps = sum(1 for h in self._holders if h["cls"] == SWEEP)
            if sweeps >= sweep_cap:
                return f"the sweep cap ({sweep_cap}) is reached"
            if any(q["cls"] == SWEEP for q in ahead):
                # Sweeps keep their order among themselves: a narrower floor
                # (min_workers) does not jump a sweep that waits for room.
                return "a sweep is queued ahead"
            # Targeted runs in lane C when the sweep arrives keep their
            # workers (no preemption): the sweep starts on what B and C have
            # free -- lane B at least -- and lane C closes to new targeted
            # grants, so the overlap falls back to lane A as they end.
            room = self._lane_room(SWEEP, False, entry)
            if room < need:
                targeted = self._used(TARGETED)
                unwindowed = self._unwindowed_reason()
                return (
                    f"lanes B+C have {max(0, room)} free worker(s) "
                    f"(targeted runs use {targeted}, lane A is {a}); "
                    f"this sweep starts at {need}"
                    + (f" ({unwindowed})" if unwindowed else "")
                )
            return None
        # Only a sweep that may use lane C closes it (a background sweep is
        # held to lane B, claunch-xavjh.2).
        sweep_ahead = any(q["cls"] == SWEEP and not self._background(q) for q in ahead)
        if entry is not None:
            entry["sweep_ahead"] = sweep_ahead
        per_session = self._per_session_blocker(session, instance)
        if per_session:
            return per_session
        capped = self._targeted_cap_blocker()
        if capped:
            return capped
        present = sweep_ahead or any(
            h["cls"] == SWEEP and not self._background(h) for h in self._holders
        )
        room = self._lane_room(TARGETED, present)
        if room < need:
            lane = f"lane A ({a}) while a sweep holds or waits" if present else f"lanes A+C ({a + c})"
            unwindowed = self._unwindowed_reason()
            return (
                f"{lane} are spent" + (f" ({unwindowed})" if unwindowed else "")
            )
        return None

    def _heavy_blocker(self, ahead: List[dict]) -> Optional[str]:
        """Why a heavy request cannot be granted now (claunch-hco3e).

        The heavy lane holds ``heavy_cap`` runs (default 1) and keeps FIFO
        order among heavy requests; nothing of the pytest classes counts."""
        cap = self._heavy_cap()
        held = [h for h in self._holders if h.get("cls") == HEAVY]
        if len(held) >= cap:
            who = ", ".join(
                f"{h.get('session') or 'daemon'} ({h.get('label') or h['grant_id']})"
                for h in held[:4]
            )
            return f"the heavy lane ({cap}) is held by {who}"
        if any(q.get("cls") == HEAVY for q in ahead):
            return "a heavy run is queued ahead"
        return None

    def _targeted_cap_blocker(self) -> Optional[str]:
        """Why a new targeted grant may not start now: the count cap is full.

        A cap of 0 is off. The count is of held targeted grants across every
        daemon instance on this machine -- the window is one machine's
        (claunch-afmzw), so the cap counts what the budget also counts.
        """
        cap = self._targeted_cap()
        if cap <= 0:
            return None
        held = sum(1 for h in self._holders if h.get("cls") == TARGETED)
        if held >= cap:
            return (
                f"the targeted cap ({cap}) is reached: {held} targeted "
                "grant(s) are running"
            )
        return None

    def _per_session_blocker(self, session: Optional[str], instance: str) -> Optional[str]:
        per_session = int(
            self._limits().get(
                "targeted_per_session", DEFAULT_LIMITS["targeted_per_session"]
            )
        )
        if not session or per_session <= 0:
            return None
        mine = sum(
            1
            for h in self._holders
            if h["cls"] == TARGETED
            and h.get("session") == session
            and (h.get("instance") or "") == instance
        )
        if mine >= per_session:
            return (
                f"session {session} already holds {mine} targeted grant(s); "
                f"the limit is {per_session} per session"
            )
        return None

    def _grantable(
        self, cls: str, session: Optional[str] = None, ahead: Optional[List[dict]] = None
    ) -> bool:
        return self._blocker(cls, session, self._queue if ahead is None else ahead) is None

    def _grant(self, entry: dict, *, forced: bool = False) -> dict:
        holder = dict(entry)
        requested = holder.pop("requested", None)
        if holder.get("cls") == HEAVY:
            # One process, not an xdist pool: the width is advisory only.
            holder["workers"] = 1
            if forced:
                holder["forced"] = True
        elif forced:
            # Past every limit by definition; the width still honours the
            # class ceiling and the requester's own ask.
            width = self._class_width(holder["cls"])
            holder["workers"] = min(width, int(requested)) if requested else width
            holder["forced"] = True
        else:
            holder["workers"] = self._width(holder["cls"], requested, holder)
        holder.pop("sweep_ahead", None)
        if holder.get("cls") == SWEEP and self._background(holder):
            # The priority is dropped below; the lane B hold outlives it.
            holder["background"] = True
        holder["acquired_at"] = _utcnow()
        # Sub-second, for the AIMD's "granted before the last decrease".
        holder["acquired_ts"] = time.time()
        if holder.get("bound") and int(holder.get("pid") or 0) > 0:
            # Tells the grant's own process from a later one on the same pid.
            holder["pid_start"] = pid_start(int(holder["pid"]))
        # Kept for the history's wait time; the queue field name goes.
        holder["requested_at"] = holder.pop("enqueued_at", None) or holder["acquired_at"]
        holder.pop("priority", None)
        self._holders.append(holder)
        self._note_open(holder, OPEN_RUNNING)
        self._note_overlap()
        event = self._granted_events.pop(entry["grant_id"], None)
        if event is not None:
            event.set()
        return holder

    @staticmethod
    def _priority(entry: dict) -> int:
        try:
            return int(entry.get("priority") or 0)
        except (TypeError, ValueError):
            return 0

    def _ranked(self, entry: dict, now: Optional[float] = None) -> int:
        """The priority the queue orders by: the entry's own, one higher once
        it has waited ``aging_seconds`` (claunch-xavjh). Without it a
        background sweep (-1) waits behind every default request for as long
        as they keep coming."""
        priority = self._priority(entry)
        aging = int(self._limits().get("aging_seconds", DEFAULT_LIMITS["aging_seconds"]) or 0)
        if aging > 0:
            since = _parse_ts(entry.get("enqueued_at"))
            now = time.time() if now is None else now
            if since is not None and now - since >= aging:
                priority += 1
        return priority

    def _sort_queue(self) -> None:
        # Stable: FIFO order survives inside each priority.
        now = time.time()
        self._queue.sort(key=lambda q: -self._ranked(q, now))

    def _ahead_of(self, priority: int) -> List[dict]:
        """The waiting entries a new request of this priority queues behind."""
        now = time.time()
        return [
            q for q in self._queue
            if self._ranked(q, now) >= priority and not q.get("borrow")
        ]

    def _process_queue(self) -> List[dict]:
        """Grant everything the queue allows, in priority-then-FIFO order.

        Writer preference falls out of the predicates: a queued sweep makes
        every targeted entry behind it ungrantable, and a sweep grants only
        into an empty window. An entry that stays blocked joins ``ahead`` for
        the entries after it.
        """
        granted = []
        ahead: List[dict] = []
        # Aging moves a request up as it waits, so the order is re-read here.
        self._sort_queue()
        for entry in list(self._queue):
            if entry.get("borrow"):
                # Running elsewhere: it neither takes a slot here nor blocks
                # the entries behind it, and keeps its place for a revoke.
                continue
            if entry.get("verdict") and not _handed_defer(entry):
                # A person ended it before it ran (claunch-az237.8): it is
                # never granted, only answered. A deferred waiter is granted
                # once its root handed the place to its runner
                # (claunch-az237.8.3); until the runner rejoins it is
                # detached and skipped below.
                continue
            if entry.get("detached_at"):
                # Its client is not connected to take a grant; it keeps its
                # place until it rejoins (``acquire`` with its request_id) or
                # REATTACH_GRACE runs out (``_reap``).
                continue
            if self._blocker(
                entry["cls"], entry.get("session"), ahead, entry.get("instance") or "",
                entry,
            ) is not None:
                ahead.append(entry)
                continue
            self._queue.remove(entry)
            granted.append(self._grant(entry))
        return granted

    def advisory_n(self, extra: int = 0) -> int:
        """The width one run should take, given how many are running.

        The one number the arbiter knows that no scanning session can: how
        many runs are actually active. ``extra`` counts a grant about to be
        made, so the answer a requester gets already includes itself.
        """
        active = max(1, len(self._holders) + extra)
        return max(ADVISORY_MIN, min(ADVISORY_MAX, self._cores // active))

    # ---- the public surface ------------------------------------------------- #

    async def acquire(
        self,
        cls: str,
        *,
        session: Optional[str],
        pid: int = 0,
        label: str = "",
        wait: float = 0.0,
        workers: int = 0,
        min_workers: int = 0,
        min_wait: float = 0.0,
        priority: int = 0,
        force: bool = False,
        bound: bool = False,
        gone: Optional[Callable[[], bool]] = None,
        requested_by: Optional[str] = None,
        borrow: Optional[dict] = None,
        request_id: Optional[str] = None,
        verdict_signal: bool = False,
        verdict_aware: bool = False,
        defer_aware: bool = False,
        defer_queued: bool = False,
        track: Optional[dict] = None,
        no_lend: bool = False,
        adopt: Optional[str] = None,
    ) -> dict:
        """Grant the window, or queue for it up to ``wait`` seconds.

        ``track`` (claunch-yoqw5, ``claunch window run`` in a session) is the
        request's cwd, command fingerprint, command and commit. The request
        is kept in the session's open windows and keeps its place while the
        session lives. A tracked request whose session, cwd and fingerprint
        match ONE waiter whose client is gone takes that waiter's place
        (``rejoined``); two or more such waiters are not chosen between: the
        answer is ``ambiguous`` with their ids, and nothing is queued.
        ``adopt`` names the waiter to take explicitly (``claunch window wait``).
        ``no_lend`` keeps the request off the worker pool and every peer: it
        waits for this machine's window.

        ``verdict_signal`` (a bound root that is pytest itself) asks for
        ``SIGUSR1`` when a person judges the run (``window_verdict``).
        ``verdict_aware`` says the requester reads a person's verdict and
        turns it into its exit and receipt; only such a run may be judged
        (:meth:`judge`). ``verdict_signal`` implies it. ``defer_aware``
        (claunch-az237.8.1) says the requester also runs its tests in a
        runner it can hand the grant to (:meth:`handoff`), so it may be
        deferred; it implies ``verdict_aware``. Off unless the request says
        so, one run at a time. ``defer_queued`` (claunch-az237.8.3, with
        ``defer_aware``) says the requester can also hand a place in the
        queue to its runner, so it may be deferred while it waits.

        ``bound`` marks a grant held for the requesting pid's lifetime
        (:meth:`_dead`). ``gone`` reports that the long-poll's client has
        disconnected; a queued request whose client is gone leaves the queue,
        and a grant made just as it left is released again, instead of being
        held for nobody (claunch-zawnr).

        A ``wait`` of 0 asks without queueing and jumps nobody: with a
        non-empty queue the answer is ``granted: False`` even into a grantable
        slot, because the slot belongs to the queue's head.

        ``workers`` is the xdist width the requester wants (0 = the class
        ceiling); the grant's ``advisory_n`` never exceeds it. ``min_workers``
        is the narrowest width it starts with; with ``min_wait`` that floor
        holds only that many seconds, then lapses to the class default
        (claunch-xavjh.9). ``force`` is the
        operator's immediate grant, and is refused for a session-held request.

        ``requested_by`` names the session a sessionless run works for -- a
        delayed sweep drops ``CLAUNCH_SESSION`` so it outlives its leader, and
        without the name the Window page showed only a pid (claunch-ersj2).
        It is shown and recorded, never used: liveness, the per-session cap
        and release-by-session still read ``session`` alone.

        ``borrow`` is what another machine needs to run this request in its
        own checkout (claunch-ohsyx; ``test_window.borrow_info``). Only a
        client that sends it can take a remote result, so only such a
        request may be borrowed. A queued request that is borrowed while this
        call waits is answered ``borrowed`` at once; its client then waits
        through :meth:`await_entry`.

        ``request_id`` is an id the client made (12 hex digits) and sends
        again when its long-poll broke. A bound waiter that sent one is not
        dropped with its connection: it waits detached (:meth:`_detach`) and
        a request with the same id and pid takes its place back, or its
        grant if one was made before the break.
        """
        if cls not in CLASSES:
            return {"granted": False, "error": f"unknown window class {cls!r}"}
        if isinstance(priority, bool) or not isinstance(priority, int):
            return {"granted": False, "error": "priority must be an integer"}
        if session and priority > 0:
            return {"granted": False, "error": "positive priority is an operator action"}
        if force and session:
            return {
                "granted": False,
                "error": "force is an operator action; a session-held request "
                "cannot be forced (ask the operator to run `claunch window force`)",
            }
        # The ceiling is read once per request (``window_max_wait``), so the
        # deadlines below agree even if the config changes meanwhile.
        ceiling = self.max_wait()
        rid = request_id if isinstance(request_id, str) and _REQUEST_ID.fullmatch(request_id) else None
        track = clean_track(track) if session else None
        if adopt is not None:
            if not (session and wait > 0 and bound and pid > 0) or force:
                return {"granted": False, "refused": True, "reason": (
                    "taking a waiting request's place needs a session, a bound "
                    "client and a wait")}
            return await self._adopt(str(adopt), session, pid, min(wait, ceiling), gone)
        if rid and wait > 0 and bound and pid > 0 and not force:
            back = await self._rejoin(rid, pid, min(wait, ceiling), gone)
            if back is not None:
                return back
        if track and wait > 0 and bound and pid > 0 and not force:
            back = await self._take_tracked(session, track, pid, min(wait, ceiling), gone)
            if back is not None:
                return back
        if cls == SWEEP:
            # A new sweep is refused under memory pressure (claunch-44qww).
            # Answered as an error, not a timeout: the client then raises
            # WindowUnavailable and does not fall back to the file locks.
            from . import memory_guard

            refusal = memory_guard.admission_refusal("a new sweep", sweep=True)
            if refusal:
                return {"granted": False, "error": refusal, "reason": "memory"}
        if cls in (SWEEP, HEAVY):
            views: List[dict] = []
            fresh: List[Tuple[dict, dict]] = []
            with self._locked():
                scanned = self._scan_leftovers()
                # An unreadable table keeps the records blocking, with the
                # pids they were recorded with: a failed reading is not proof
                # that the processes are gone.
                changed = scanned is not None and len(scanned) != len(self._leftovers)
                if scanned is None:
                    scanned = [(rec, _recorded_pids(rec)) for rec in self._leftovers]
                for rec, live in scanned:
                    view = self._leftover_view(rec, live)
                    views.append(view)
                    if not rec.get("blocked_notified"):
                        rec["blocked_notified"] = True
                        fresh.append((rec, view))
                        changed = True
                    stored = rec.get("pids") or []
                    if len(live) != len(stored):
                        keep = []
                        for item in stored:
                            try:
                                if int(item[0]) in live:
                                    keep.append(item)
                            except (TypeError, ValueError, IndexError):
                                continue
                        rec["pids"] = keep
                        changed = True
                if changed:
                    self._leftovers = [rec for rec, _ in scanned]
                    self._save()
            if views:
                for rec, view in fresh:
                    await self._tell_leftover_block(rec, view)
                return {"granted": False, "error": leftover_refusal(views),
                        "reason": "leftover", "leftovers": views}
        entry = {
            "grant_id": rid if rid and not self._known_id(rid) else secrets.token_hex(6),
            "cls": cls,
            "session": session,
            "pid": pid,
            "label": label,
            "enqueued_at": _utcnow(),
            "priority": priority,
            "instance": self._instance,
            "daemon_pid": self._daemon_pid,
        }
        if requested_by and not session:
            entry["requested_by"] = str(requested_by)[:64]
        if track:
            entry["track"] = track
        if no_lend:
            entry["no_lend"] = True
            borrow = None
        if verdict_aware or verdict_signal or defer_aware:
            entry["verdict_aware"] = True
        if defer_aware:
            entry["defer_aware"] = True
            if defer_queued:
                entry["defer_queued"] = True
        if bound:
            entry["bound"] = True
            if verdict_signal:
                entry["verdict_signal"] = True
            if rid and entry["grant_id"] == rid:
                entry["reattach"] = True
        if workers:
            entry["requested"] = max(1, int(workers))
        if min_workers:
            entry["min_workers"] = max(1, int(min_workers))
            if min_wait and min_wait > 0:
                # Wall clock, like ``wait_deadline``: the floor holds until
                # then and lapses to the default (claunch-xavjh.9).
                entry["min_until"] = time.time() + min(float(min_wait), ceiling)
        if isinstance(borrow, dict) and borrow:
            entry["borrow_info"] = borrow
        if wait > 0:
            # Wall clock, in the entry: the await calls that follow a borrow
            # are other connections, possibly on another daemon instance.
            entry["wait_deadline"] = time.time() + min(wait, ceiling)
        grant_id = entry["grant_id"]
        with self._locked():
            changed = self._reap()
            if changed:
                self._process_queue()
                self._save()
            if force:
                holder = self._grant(entry, forced=True)
                self._save()
                log.info("window: operator forced a %s grant (%s)", cls, grant_id)
                return {
                    "granted": True,
                    "grant_id": grant_id,
                    "advisory_n": holder["workers"],
                    "forced": True,
                }
            # A request whose first slot with room in the pool's dispatch order
            # is a worker (claunch-i5bqz.24) waits in the queue lent to the
            # pool, and the client awaits its remote result as for a borrow.
            lent = self._pool_lend(entry) if wait > 0 else None
            if lent is None:
                ahead = self._ahead_of(priority)
                # The heavy lane and the pytest classes queue apart
                # (claunch-hco3e): a waiter of the other lane is not ahead.
                ahead = [q for q in ahead if (q.get("cls") == HEAVY) == (cls == HEAVY)]
                blocker = self._blocker(cls, session, ahead, entry=entry)
                # Under lanes the blocker already reads ``ahead`` (a queued
                # sweep closes lane C, sweeps keep their order), so an entry of
                # the other class waiting ahead does not hold this one off --
                # the same answer _process_queue would give it a moment later.
                if blocker is None and (not ahead or self._lanes() is not None):
                    holder = self._grant(entry)
                    self._save()
                    return {
                        "granted": True,
                        "grant_id": grant_id,
                        "advisory_n": holder["workers"],
                    }
                reason = blocker or f"{len(ahead)} request(s) are queued ahead"
                if wait <= 0:
                    return {
                        "granted": False,
                        "position": len(ahead) + 1,
                        "reason": reason,
                        "window": self.status(),
                    }
                event = asyncio.Event()
                self._granted_events[grant_id] = event
                self._queue.append(entry)
                self._sort_queue()
                self._note_open(entry, OPEN_WAITING)
                # Entries ahead may be blocked by a rule that does not bind
                # this one (another session's per-session limit); the queue
                # decides, in order.
                self._process_queue()
                self._save()
        if lent is not None:
            answer, token = lent
            self._pool_lent(grant_id, token)
            return answer
        deadline = time.monotonic() + min(wait, ceiling)
        return await self._wait_for(grant_id, cls, workers, event, deadline, gone)

    def _known_id(self, grant_id: str) -> bool:
        return self._holder(grant_id) is not None or self._queued(grant_id) is not None

    def _reattachable(self, entry: dict) -> bool:
        if self._session_kept(entry):
            # Its session, not its client, holds the place (claunch-yoqw5).
            return True
        pid = int(entry.get("pid") or 0)
        return bool(entry.get("reattach") and entry.get("bound")) and pid > 0 and pid_alive(pid)

    def _detach(self, grant_id: str) -> bool:
        """A waiter's long-poll broke: keep a rejoinable one, drop the rest.

        True = the state changed (and wants saving)."""
        entry = self._queued(grant_id)
        if entry is None:
            return False
        if self._reattachable(entry):
            entry["detached_at"] = time.time()
            return True
        return self._unqueue(grant_id, "disconnected")

    async def _rejoin(self, rid: str, pid: int, wait: float, gone) -> Optional[dict]:
        """Answer a request that came back with its id, or None (a new one)."""
        with self._locked():
            changed = self._reap()
            holder = self._holder(rid)
            if holder is not None and int(holder.get("pid") or 0) == pid:
                if changed:
                    self._save()
                return {"granted": True, "grant_id": rid, "advisory_n": holder["workers"],
                        "rejoined": True}
            entry = self._queued(rid)
            if entry is not None and int(entry.get("pid") or 0) == pid:
                judged = self._judged_answer(rid)
                if judged is not None:
                    return judged
            entry = self._queued(rid)
            if entry is None or int(entry.get("pid") or 0) != pid or entry.get("borrow"):
                if changed:
                    self._process_queue()
                    self._save()
                return None
            waiting = self._resume(entry, wait, keep_deadline=True)
            log.info("window: waiter %s rejoined its place", rid)
        return await self._wait_resumed(rid, waiting, gone)

    def _resume(self, entry: dict, wait: float, *, keep_deadline: bool,
                pid: Optional[int] = None) -> tuple:
        """Put a detached waiter back on a live long-poll (under the lock).

        ``keep_deadline``: a client rejoining its own request keeps the
        deadline it first asked for; a new client taking a kept place
        (claunch-yoqw5) waits its own ``wait``."""
        rid = entry["grant_id"]
        entry.pop("detached_at", None)
        if pid is not None:
            entry["pid"] = int(pid)
        entry["daemon_pid"] = self._daemon_pid
        entry["instance"] = self._instance
        limit = time.time() + min(wait, self.max_wait())
        if keep_deadline:
            entry["wait_deadline"] = min(float(entry.get("wait_deadline") or limit), limit)
        else:
            entry["wait_deadline"] = limit
        event = asyncio.Event()
        self._granted_events[rid] = event
        self._note_open(entry, OPEN_WAITING)
        self._process_queue()
        self._save()
        deadline = time.monotonic() + max(0.0, entry["wait_deadline"] - time.time())
        return entry["cls"], int(entry.get("requested") or 0), event, deadline

    async def _wait_resumed(self, rid: str, waiting: tuple, gone, extra: Optional[dict] = None) -> dict:
        cls, workers, event, deadline = waiting
        result = await self._wait_for(rid, cls, workers, event, deadline, gone)
        if result.get("granted"):
            result["rejoined"] = True
        if extra:
            result.update(extra)
        return result

    async def _take_tracked(self, session: str, track: dict, pid: int, wait: float,
                            gone) -> Optional[dict]:
        """A tracked request that matches a kept waiter takes its place
        (claunch-yoqw5); None = no match, queue as a new request."""
        with self._locked():
            if self._reap():
                self._process_queue()
                self._save()
            found = self._candidates(session, track)
            if not found:
                return None
            if len(found) > 1:
                ids = ", ".join(q["grant_id"] for q in found)
                return {
                    "granted": False,
                    "ambiguous": True,
                    "candidates": [self._candidate_view(q) for q in found],
                    "reason": (f"{len(found)} waiting requests of this session run this "
                              f"command here ({ids}); none was taken -- choose one "
                              "with `claunch window wait <request_id>`"),
                }
            entry = found[0]
            rid = entry["grant_id"]
            asked = (entry.get("track") or {}).get("commit")
            waiting = self._resume(entry, wait, keep_deadline=False, pid=pid)
            log.info("window: %s took back its session's waiting place %s", session, rid)
        return await self._wait_resumed(rid, waiting, gone,
                                        {"adopted": True, "asked_commit": asked})

    async def _adopt(self, rid: str, session: str, pid: int, wait: float, gone) -> dict:
        """``claunch window wait <request_id>``: take that waiting place, or
        answer an ended record with its result (claunch-yoqw5)."""
        with self._locked():
            if self._reap():
                self._process_queue()
                self._save()
            record = self._open_record(session, rid)
            entry = self._queued(rid)
            if entry is not None and self._same_session(entry, session) \
                    and self._session_kept(entry) and not entry.get("borrow"):
                if not entry.get("detached_at") and pid_alive(int(entry.get("pid") or 0)):
                    return {"granted": False, "refused": True, "reason": (
                        f"request {rid} is still waited for by pid {entry.get('pid')}; "
                        "its place is not taken from a live client")}
                track = dict(entry.get("track") or {})
                waiting = self._resume(entry, wait, keep_deadline=False, pid=pid)
                log.info("window: %s took waiting place %s by id", session, rid)
            elif record is not None and record.get("state") == OPEN_DONE:
                return {"granted": False, "done": dict(record)}
            elif record is not None and record.get("state") == OPEN_RUNNING:
                return {"granted": False, "refused": True, "reason": (
                    f"request {rid} is running; attaching to a running command is "
                    "not supported yet (claunch-0wuyj)"), "record": dict(record)}
            else:
                return {"granted": False, "refused": True, "reason": (
                    f"no waiting request {rid} of session {session} to take")}
        return await self._wait_resumed(rid, waiting, gone,
                                        {"adopted": True, "asked_commit": track.get("commit"),
                                         "track": track, "cls": entry["cls"]})

    async def _wait_for(self, grant_id: str, cls: str, workers: int,
                        event: asyncio.Event, deadline: float, gone) -> dict:
        """The long-poll of one queued request, until a grant or an end."""
        # The state is shared with every daemon instance on this machine
        # (claunch-afmzw): a grant or a release made by another process sets
        # no event here, so the wait also re-reads the state every poll.
        poll = min(GONE_POLL, SHARED_POLL) if gone else SHARED_POLL
        try:
            while not event.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    raise asyncio.TimeoutError
                try:
                    await asyncio.wait_for(event.wait(), timeout=min(left, poll))
                except asyncio.TimeoutError:
                    pass
                if event.is_set():
                    break
                with self._locked():
                    if self._holder(grant_id) is not None:
                        break
                    judged = self._judged_answer(grant_id)
                    if judged is not None:
                        return judged
                    if self._queued(grant_id) is None:
                        # Cancelled or reaped while waiting, here or elsewhere.
                        return {"granted": False, "cancelled": True}
                    if gone is not None and gone():
                        if self._detach(grant_id):
                            self._save()
                        return {"granted": False, "disconnected": True}
                    if self._reap():
                        self._save()
                    if self._process_queue():
                        self._save()
                    if self._holder(grant_id) is not None:
                        break
                    queued = self._queued(grant_id)
                    if queued is None:
                        return {"granted": False, "cancelled": True}
                    if queued.get("borrow"):
                        return {
                            "granted": False,
                            "grant_id": grant_id,
                            "borrowed": self._borrow_brief(queued["borrow"]),
                        }
        except asyncio.TimeoutError:
            with self._locked():
                queued = self._queued(grant_id)
                if queued is not None and queued.get("borrow"):
                    # Borrowed in the last poll: the borrow holds the
                    # deadline (D4), so the client awaits instead.
                    return {
                        "granted": False,
                        "grant_id": grant_id,
                        "borrowed": self._borrow_brief(queued["borrow"]),
                    }
                if self._holder(grant_id) is None:
                    if self._unqueue(grant_id, "timeout"):
                        self._save()
                    return {
                        "granted": False,
                        "timeout": True,
                        "window": self.status(),
                    }
        except asyncio.CancelledError:
            # A disconnected long-poll must not leave an orphan that can be
            # granted later without a client to receive the grant id.
            with self._locked():
                if self._detach(grant_id):
                    self._save()
            raise
        finally:
            self._granted_events.pop(grant_id, None)
        with self._locked():
            judged = self._judged_answer(grant_id)
            if judged is not None:
                return judged
            holder = self._holder(grant_id) or {}
            if gone is not None and gone() and holder:
                # Granted while its client was leaving: nobody will read the id.
                self._holders = [h for h in self._holders if h["grant_id"] != grant_id]
                self._record(holder, "disconnected")
                self._process_queue()
                self._save()
                return {"granted": False, "disconnected": True}
            result = {
                "granted": True,
                "grant_id": grant_id,
                "advisory_n": holder.get("workers") or self._width(cls, workers or None),
            }
            if holder.get("forced"):
                result["forced"] = True
            return result

    def _holder(self, grant_id: str) -> Optional[dict]:
        return next((h for h in self._holders if h["grant_id"] == grant_id), None)

    def _queued(self, grant_id: str) -> Optional[dict]:
        return next((q for q in self._queue if q["grant_id"] == grant_id), None)

    def _unqueue(self, grant_id: str, end: str) -> bool:
        """Take one waiter out of the queue into the log. False = not queued."""
        entry = self._queued(grant_id)
        if entry is None:
            return False
        self._queue = [q for q in self._queue if q["grant_id"] != grant_id]
        self._record(entry, end)
        return True

    @_shared
    def release(self, grant_id: str, *, owner_pid: int = 0, protect_live: bool = False) -> bool:
        """Hand the window back. False = no such grant (already reaped?)."""
        holder = next((h for h in self._holders if h["grant_id"] == grant_id), None)
        if holder is None:
            return False
        pid = int(holder.get("pid") or 0)
        if protect_live and holder.get("bound") and pid > 0 and pid_alive(pid) and owner_pid != pid:
            return False
        self._holders.remove(holder)
        self._record(holder, "released")
        self._process_queue()
        self._save()
        return True

    @_shared
    def reap_exited(self) -> List[str]:
        """Release every bound grant whose process is gone (claunch-trh9f.4).

        :meth:`status` does not reap, so a bound grant whose pytest died
        stayed listed -- and reminded -- until the next acquire reaped it.
        Only bound grants are judged here: their process is the holder, so
        its end is the release.  The history line carries the reason.
        Returns the released grant ids."""
        gone: List[str] = []
        for holder in list(self._holders):
            reason = bound_exit_reason(holder)
            if reason is None:
                continue
            self._holders.remove(holder)
            self._record(holder, "reaped", reason=reason)
            gone.append(str(holder.get("grant_id")))
        if gone:
            log.info("window: released %d exited bound grant(s): %s", len(gone), gone)
            self._process_queue()
            self._save()
        return gone

    @_shared
    def memory_victims(self) -> List[dict]:
        """The holders the memory guard ends (claunch-yl2gy): this
        instance's grants that name a process. Copies; the caller ends the
        process and then calls :meth:`evict`."""
        return [
            dict(h) for h in self._holders
            if self._mine(h) and int(h.get("pid") or 0) > 0 and not h.get("borrowed")
        ]

    @_shared
    def evict(self, grant_id: str, *, end: str = "evicted", left=None) -> bool:
        """Take a grant back whatever its holder's state, recording ``end``.

        ``left`` are pids the reclaim could not end (claunch-brdp5): they are
        recorded (with their birth times, so a reused pid is not mistaken for
        them) on the history line and kept as an active leftover that window
        status shows and new sweeps/heavy runs are refused while it counts."""
        holder = next((h for h in self._holders if h["grant_id"] == grant_id), None)
        if holder is None:
            return False
        self._holders.remove(holder)
        pids = [int(p) for p in (left or []) if int(p or 0) > 0]
        if pids:
            births = _birth_times(pids)
            self._leftovers.append({
                "grant_id": holder.get("grant_id"),
                "session": holder.get("session"),
                "requested_by": holder.get("requested_by"),
                "cls": holder.get("cls"),
                "label": holder.get("label") or "",
                "at": _utcnow(),
                "pids": [[p, births.get(p)] for p in pids],
            })
        self._record(holder, end, left=pids or None)
        self._process_queue()
        self._save()
        return True

    def _scan_leftovers(self) -> Optional[List[Tuple[dict, List[int]]]]:
        """``[(record, live pids)]``: a leftover pid counts only while the
        process now holding it has the birth time recorded at the reclaim
        (claunch-iw67w's identity). An unreadable birth time (None) never
        counts: the block is the cautious side, so it is not taken on an
        unconfirmed process. Read-only. None when the process table itself
        cannot be read: the caller then keeps every record as it is -- one
        failed reading must not erase the block."""
        from . import memory_guard

        if not self._leftovers:
            return []
        try:
            _kids, born = memory_guard._table()
        except Exception:
            log.warning("window: process table unreadable; leftovers kept as recorded")
            return None
        out: List[Tuple[dict, List[int]]] = []
        for rec in self._leftovers:
            first: Dict[int, Optional[int]] = {}
            for item in rec.get("pids") or []:
                try:
                    first[int(item[0])] = item[1]
                except (TypeError, ValueError, IndexError):
                    continue
            live = [p for p in first if memory_guard._same(born, first, p)]
            if live:
                out.append((rec, live))
        return out

    @staticmethod
    def _leftover_view(rec: dict, live: List[int]) -> dict:
        return {
            "grant_id": rec.get("grant_id"),
            "session": rec.get("session"),
            "requested_by": rec.get("requested_by"),
            "cls": rec.get("cls"),
            "label": rec.get("label") or "",
            "at": rec.get("at"),
            "pids": list(live),
            "processes": [describe_process(p) for p in live],
        }

    def _leftover_views(self) -> List[dict]:
        """Active leftovers as status shows them. An unreadable process
        table keeps every record blocking with the pids it was recorded with
        (claunch-brdp5 review (a)): a failed reading is not proof of death."""
        scanned = self._scan_leftovers()
        if scanned is None:
            return [self._leftover_view(rec, _recorded_pids(rec)) for rec in self._leftovers]
        return [self._leftover_view(rec, live) for rec, live in scanned]

    @_shared
    def leftovers(self) -> List[dict]:
        """Processes a memory reclaim left alive, with what they are now."""
        return self._leftover_views()

    async def _tell_leftover_block(self, rec: dict, view: dict) -> None:
        """Tell the holder's session once that its reclaim leftover is
        blocking new sweeps/heavy runs (claunch-brdp5)."""
        name = str(rec.get("session") or "")
        if not name or self._manager is None:
            return
        try:
            session = self._manager.get(name)
        except Exception:
            return
        if getattr(session, "exited", False):
            return
        with contextlib.suppress(Exception):
            await session.deliver(leftover_block_notice(view))

    @_shared
    def clear_leftover(self, grant_id: str) -> int:
        """Forget the leftover record of ``grant_id`` (or every record for
        ``all`` / ``*``): the person's way out when a process cannot be
        ended. Returns how many records were removed."""
        key = str(grant_id or "").strip()
        if not key:
            return 0
        if key in ("*", "all"):
            removed = len(self._leftovers)
            self._leftovers = []
        else:
            keep = [r for r in self._leftovers if r.get("grant_id") != key]
            removed = len(self._leftovers) - len(keep)
            self._leftovers = keep
        if removed:
            self._save()
        return removed

    @_shared
    def release_session(self, session: str, *, protect_live: bool = False) -> int:
        """Everything this session holds, back. Returns how many."""
        ids = [h["grant_id"] for h in self._holders if self._same_session(h, session)]
        return sum(1 for gid in ids if self.release(gid, protect_live=protect_live))

    @_shared
    def cancel(self, grant_id: str) -> bool:
        """Remove one waiting request.  A holder cannot be cancelled here."""
        entry = next((q for q in self._queue if q["grant_id"] == grant_id), None)
        if entry is None:
            return False
        self._queue.remove(entry)
        self._granted_events.pop(grant_id, None)
        self._record(entry, "cancelled")
        self._save()
        return True

    @_shared
    def cancel_session(self, session: str) -> int:
        """Drop every waiting request from this session (a waiter giving up)."""
        entries = [q for q in self._queue if self._same_session(q, session)]
        for entry in entries:
            self._queue.remove(entry)
            self._granted_events.pop(entry["grant_id"], None)
            self._record(entry, "cancelled")
        if entries:
            self._save()
        return len(entries)

    # ---- a person's verdict on a run (claunch-az237.8) ----------------------- #

    @_shared
    def judge(self, grant_id: str, verdict: str, *, by: str = "",
              reason: str = "") -> dict:
        """Record a person's ``skip`` or ``reject`` on one run.

        A held run keeps its grant: the verdict is written on it first, and
        the caller then ends the root's descendants (:func:`descendants`) --
        the root reads the verdict, exits 0 or 1 and releases. A waiting run
        never starts: the entry leaves the queue and its long-poll answers
        with the verdict instead of a grant. A waiting run that is deferred
        keeps its place: its long-poll answers ``deferred``, its root hands
        the place to its runner (:meth:`handoff`) and the runner waits on
        in it (claunch-az237.8.3). A run borrowed by another
        machine is refused (claunch-az237.8.2 carries that).

        Returns ``{"state": "held"|"queued", "pid", "grant_id", "verdict"}``
        or ``{"error": ...}`` (no such run, a bad verdict, borrowed, judged).
        """
        if verdict not in VERDICTS:
            return {"error": f"verdict must be one of {', '.join(VERDICTS)}"}
        record = clean_verdict({
            "verdict": verdict, "by": by or "user", "at": _utcnow(), "reason": reason,
        })
        holder = self._holder(grant_id)
        queued = None if holder is not None else self._queued(grant_id)
        entry = holder if holder is not None else queued
        if entry is None:
            return {"error": "no such run in the window"}
        if entry.get("borrowed") or entry.get("borrow"):
            return {"error": "this run is borrowed by another machine; "
                             "a verdict on it is not carried there (claunch-az237.8.2)"}
        if entry.get("verdict"):
            return {"error": "this run already has a verdict", "verdict": entry["verdict"]}
        if verdict == "defer" and not entry.get("defer_aware"):
            # Only a root that runs its tests in a runner can step aside and
            # leave the result to it; any other root would end its tests.
            return {"error": "this run cannot be deferred (its request did not "
                             "say defer_aware); skip or reject it instead"}
        if verdict == "defer" and queued is not None and not _defer_queued(queued):
            # A waiter is deferred by handing its place to a runner that asks
            # again with the same request id (claunch-az237.8.3). A request
            # that did not say it can (``defer_queued``, a client from before
            # it) or cannot rejoin would leave the place to nobody.
            return {"error": "a waiting run has nothing to defer: its request "
                             "cannot hand its place in the queue to a runner; "
                             "skip or reject it instead"}
        if not entry.get("verdict_aware"):
            # Its requester (tools/browser_job.py, a daemon cleanup, a shell's
            # ``claunch window acquire``, code from before claunch-az237.8)
            # would not read the verdict: ending its child would record a
            # failure or nothing, not the verdict.
            return {"error": "this run does not read a verdict (its request did not "
                             "say verdict_aware); judging it would leave no result"}
        record["state"] = "held" if holder is not None else "queued"
        entry["verdict"] = record
        if queued is not None:
            event = self._granted_events.get(grant_id)
            if event is not None:
                # Wake the long-poll now; one on another instance reads it at
                # its next poll.
                event.set()
        self._save()
        log.info("window: %s on %s (%s) by %s", verdict, grant_id, record["state"],
                 record.get("by"))
        return {
            "state": record["state"],
            "grant_id": grant_id,
            "pid": int(entry.get("pid") or 0),
            "mine": self._mine(entry),
            "verdict": dict(record),
        }

    @_shared
    def handoff(self, grant_id: str, pid: int,
                descendants: Callable[[int], List[int]]) -> dict:
        """Move a deferred grant from its root to the root's runner.

        After a ``defer`` the root exits 75 and its runner holds the grant
        until the tests end (claunch-az237.8.1). The grant names one pid, and
        a bound grant whose pid is gone is reaped (:meth:`_dead`), so the
        root moves it to the runner first and exits only on this answer.
        A waiting run is handed off the same way (claunch-az237.8.3): its
        place names the runner, which then asks again with the request id
        (:meth:`_rejoin`); until it does, the place is detached and kept for
        :data:`REATTACH_GRACE`.

        Refused unless the run is held or waits here, judged ``defer``, not
        yet handed off, and ``pid`` is a live descendant of the grant's pid
        (``descendants(root)`` lists them -- ``memory_guard.process_tree``
        less the root): only the root can hand its own run on, and only to a
        process it started.
        """
        holder = self._holder(grant_id)
        queued = None if holder is not None else self._queued(grant_id)
        entry = holder if holder is not None else queued
        if entry is None:
            return {"error": "no such run in the window"}
        if (entry.get("verdict") or {}).get("verdict") != "defer":
            return {"error": "only a deferred run is handed off"}
        if entry.get("handed_off"):
            return {"error": "this run was already handed off",
                    "pid": int(entry.get("pid") or 0)}
        root = int(entry.get("pid") or 0)
        if root <= 0 or not self._mine(entry):
            return {"error": "this run has no root process here to hand off from"}
        if queued is not None and not self._reattachable(queued):
            return {"error": "this waiting run cannot be rejoined by a runner"}
        if pid <= 0 or pid == root or pid not in descendants(root):
            return {"error": f"pid {pid} is not a process the run's root {root} started"}
        entry["pid"] = int(pid)
        if holder is not None and holder.get("bound"):
            # The recorded start time is the root's: left as it was, the
            # runner reads as a reused pid and the grant is reaped at the
            # next _reap (claunch-az237.8.3).
            holder["pid_start"] = pid_start(int(pid))
        entry["handed_off"] = {"from": root, "at": _utcnow()}
        state = "held" if holder is not None else "queued"
        self._save()
        log.info("window: %s deferred (%s), handed from pid %s to %s",
                 grant_id, state, root, pid)
        return {"state": state, "grant_id": grant_id, "pid": int(pid), "from": root}

    @_shared
    def holder_view(self, grant_id: str) -> Optional[dict]:
        """A copy of one held grant, or None."""
        holder = self._holder(grant_id)
        return dict(holder) if holder is not None else None

    @_shared
    def run_view(self, grant_id: str) -> Optional[dict]:
        """A copy of one held or waiting run, or None."""
        entry = self._holder(grant_id) or self._queued(grant_id)
        return dict(entry) if entry is not None else None

    @_shared
    def verdict_of(self, grant_id: str) -> Optional[dict]:
        """The verdict a person gave this held or waiting run, or None."""
        entry = self._holder(grant_id) or self._queued(grant_id)
        if entry is None:
            return None
        return clean_verdict(entry.get("verdict"))

    def _judged_answer(self, grant_id: str) -> Optional[dict]:
        """A judged waiter leaves the queue; its long-poll's answer. Locked."""
        entry = self._queued(grant_id)
        if entry is None or not entry.get("verdict"):
            return None
        verdict = clean_verdict(entry["verdict"])
        if (verdict or {}).get("verdict") == "defer":
            # A deferred waiter keeps its place (claunch-az237.8.3). Its root
            # is answered ``deferred`` and hands the place to its runner;
            # the runner's own request then waits on in it (None here).
            if entry.get("handed_off"):
                return None
            # The root's long-poll ends with this answer: the place waits
            # detached for the runner, as after a broken connection.
            entry.setdefault("detached_at", time.time())
            self._save()
            return {"granted": False, "grant_id": grant_id, "verdict": verdict,
                    "deferred": True}
        self._unqueue(grant_id, "judged")
        self._save()
        return {"granted": False, "grant_id": grant_id, "verdict": verdict}

    @_shared
    def overdue_verdicts(self, now: Optional[float] = None) -> List[dict]:
        """Held runs judged more than :data:`VERDICT_GRACE` ago whose root
        still holds the window: the caller ends the root and evicts them."""
        now = time.time() if now is None else now
        out = []
        for holder in self._holders:
            verdict = holder.get("verdict") or {}
            if verdict.get("verdict") not in ENDING_VERDICTS:
                # A deferred run is meant to go on: its runner holds the
                # window until the tests end.
                continue
            at = _parse_ts(verdict.get("at"))
            if at is not None and now - at > VERDICT_GRACE and self._mine(holder):
                out.append(dict(holder))
        return out

    # ---- operator overrides (claunch-8kald) ------------------------------------ #

    @_shared
    def prioritize(self, grant_id: str, priority: Optional[int] = None) -> Optional[dict]:
        """Give one waiting request a priority; None = move it to the top.

        Higher priorities are granted first and FIFO holds inside a priority.
        The queue is processed right away, so a request moved above a queued
        sweep may be granted on the spot. Returns None for no such request.
        """
        entry = next((q for q in self._queue if q["grant_id"] == grant_id), None)
        if entry is None:
            return None
        if priority is None:
            others = [self._priority(q) for q in self._queue if q is not entry]
            priority = max(others + [self._priority(entry) - 1]) + 1
        entry["priority"] = int(priority)
        self._sort_queue()
        self._process_queue()
        self._save()
        granted = any(h["grant_id"] == grant_id for h in self._holders)
        position = (
            None
            if granted
            else next(i for i, q in enumerate(self._queue, 1) if q["grant_id"] == grant_id)
        )
        log.info(
            "window: operator set priority %d on %s (%s)",
            entry["priority"], grant_id, "granted" if granted else f"position {position}",
        )
        return {"priority": entry["priority"], "granted": granted, "position": position}

    @_shared
    def force(self, grant_id: str) -> Optional[dict]:
        """Grant one waiting request now, past every limit. None = no such request.

        The running holders keep running; the forced holder is added next to
        them and counts against the caps and the budget for everyone after.
        """
        entry = next((q for q in self._queue if q["grant_id"] == grant_id), None)
        if entry is None:
            return None
        self._queue.remove(entry)
        holder = self._grant(entry, forced=True)
        self._save()
        log.info("window: operator forced %s (%s)", grant_id, holder["cls"])
        return holder

    # ---- remote borrowing (claunch-ohsyx) ----------------------------------- #
    #
    # A waiting request whose client sent ``borrow_info`` can be run by another
    # machine's daemon. The request stays in the queue at its place, marked
    # ``borrow``; it is neither granted here nor blocks anything while marked.
    # The borrower holds a token that every beat, result and release must
    # carry -- the relay does not say who sent a request, so the token is what
    # keeps a third party from answering for the borrower. A beat that stops
    # revokes the borrow; the request then waits here again, at the same place
    # and with the wait it had left.

    @staticmethod
    def _borrow_brief(borrow: dict) -> dict:
        """A borrow as anyone may see it: everything but the token, and
        without the in-process monotonic beat (meaningless to a reader)."""
        return {k: v for k, v in borrow.items()
                if k not in ("token", "last_beat_mono")}

    def _public(self, entry: dict) -> dict:
        out = dict(entry)
        if out.get("borrow"):
            out["borrow"] = self._borrow_brief(out["borrow"])
        return out

    def _revoke(self, entry: dict, end: str, *, now: Optional[float] = None) -> None:
        """End one borrow and put its request back to waiting here."""
        borrow = entry.pop("borrow", None)
        if borrow is None:
            return
        now = time.time() if now is None else now
        left = borrow.get("paused_left")
        if left is not None:
            # The borrowed time does not count against the wait (D4).
            entry["wait_deadline"] = now + max(0.0, float(left))
        past = entry.setdefault("borrows", [])
        past.append({
            "machine": borrow.get("machine"),
            "since": borrow.get("since"),
            "ended_at": _utcnow(),
            "end": end,
        })
        del past[:-5]
        self._drop_result_file(borrow)
        log.info("window: borrow of %s by %s ended (%s); waiting here again",
                 entry.get("grant_id"), borrow.get("machine"), end)

    def _drop_result_file(self, borrow: dict) -> None:
        name = borrow.get("result_file")
        if name:
            with contextlib.suppress(OSError):
                (self._results_dir / name).unlink()

    def _borrowed(self, grant_id: str, token: str) -> Tuple[Optional[dict], str]:
        """The queued entry this token borrows, or why not: ``unknown`` (no
        such waiter here -- answered, cancelled, or a daemon restart dropped
        it) or ``revoked`` (it waits, under no borrow or another one)."""
        entry = self._queued(grant_id)
        if entry is None:
            return None, "unknown"
        borrow = entry.get("borrow")
        if not borrow or not token or not secrets.compare_digest(
            str(borrow.get("token") or ""), str(token)
        ):
            return None, "revoked"
        return entry, "ok"

    @_shared
    def borrowable(self) -> List[dict]:
        """Every waiting request a peer could be offered, with its borrow
        info; whether its tree can be reproduced is the caller's question
        (``window_borrow.recipe``), answered outside this lock."""
        return [
            self._public(q) for q in self._queue
            if (q.get("borrow_info") or q.get("borrow")) and not q.get("no_lend")
        ]

    @_shared
    def borrow(self, grant_id: str, machine: str) -> dict:
        """Lend one waiting request to ``machine``. ``ok`` with the token, or
        ``ok: False`` and the reason; the queue is unchanged on a refusal."""
        if self._reap():
            self._process_queue()
            self._save()
        entry = self._queued(grant_id)
        if entry is None:
            return {"ok": False, "error": f"no waiting request {grant_id}"}
        if entry.get("no_lend"):
            return {"ok": False, "error": (
                "this request asked to wait for the local window (--no-lend)")}
        if not entry.get("borrow_info"):
            return {"ok": False, "error": (
                "this request's client cannot take a remote result "
                "(a test_window from before claunch-ohsyx)")}
        if entry.get("borrow"):
            return {"ok": False, "error": (
                f"already borrowed by {entry['borrow'].get('machine')}")}
        token = self._lend(entry, machine)
        # A borrowed sweep no longer holds back the targeted runs behind it.
        self._process_queue()
        self._save()
        log.info("window: %s borrowed by %s", grant_id, machine)
        return {"ok": True, "token": token, "entry": self._public(entry)}

    def _lend(self, entry: dict, machine: str) -> str:
        """Mark ``entry`` borrowed by ``machine``; the borrow's token."""
        now = time.time()
        deadline = entry.get("wait_deadline")
        token = secrets.token_hex(16)
        entry["borrow"] = {
            "machine": str(machine)[:80],
            "token": token,
            "since": _utcnow(),
            "last_beat": now,
            "last_beat_mono": time.monotonic(),
            "phase": "claimed",
            "paused_left": (float(deadline) - now) if deadline else None,
        }
        return token

    def _local_free(self, entry: dict) -> bool:
        """Could this window grant a new request now: nothing blocks it and
        nothing outranks it in the queue (what ``acquire`` asks before it
        grants). The pool's dispatch order reads it as local's room."""
        ahead = self._ahead_of(int(entry.get("priority") or 0))
        blocker = self._blocker(entry["cls"], entry.get("session"), ahead, entry=entry)
        return blocker is None and (not ahead or self._lanes() is not None)

    def _pool_lend(self, entry: dict) -> Optional[Tuple[dict, str]]:
        """Lend a new request to the worker pool at acquisition, or None.

        Asked before a local grant; only the scheduler's ``wants`` decides
        which requests (the first slot of its dispatch order with room for
        the request is a worker, claunch-i5bqz.24). The entry joins the
        queue at its place, borrowed by the pool, and the answer is the one
        a borrowed waiter gets (``borrowed``)."""
        router = self.pool_router
        if router is None or not entry.get("borrow_info") or entry.get("no_lend"):
            return None
        try:
            machine = router.wants(entry, local_free=self._local_free(entry))
        except Exception:  # noqa: BLE001 -- the pool must never break acquisition
            log.exception("window: pool router failed; granting here")
            return None
        if not machine:
            return None
        self._queue.append(entry)
        self._sort_queue()
        self._note_open(entry, OPEN_WAITING)
        token = self._lend(entry, machine)
        self._process_queue()
        self._save()
        log.info("window: %s lent to the worker pool", entry["grant_id"])
        return ({"granted": False, "grant_id": entry["grant_id"],
                 "borrowed": self._borrow_brief(entry["borrow"])}, token)

    def _pool_lent(self, grant_id: str, token: str) -> None:
        router = self.pool_router
        if router is None:
            return
        try:
            router.lent(grant_id, token)
        except Exception:  # noqa: BLE001
            log.exception("window: pool router could not take loan %s", grant_id)

    @_shared
    def pool_note(self, grant_id: str, note: Optional[dict]) -> bool:
        """Keep the pool's word on one waiting request (``entry["pool"]``):
        why it runs here instead (``refused``), the attempts made. None
        clears it. False = no such waiter."""
        entry = self._queued(grant_id)
        if entry is None:
            return False
        if note:
            entry["pool"] = dict(note)
        else:
            entry.pop("pool", None)
        self._save()
        return True

    @_shared
    def borrow_beat(self, grant_id: str, token: str, phase: str = "",
                    machine: str = "") -> str:
        """The borrower is alive: ``ok``, else ``revoked``/``unknown`` and the
        borrower stops (D5, D12). ``machine`` renames the borrower: the pool
        lends to itself first and names the worker once one takes the lease."""
        if self._reap():
            self._process_queue()
            self._save()
        entry, verdict = self._borrowed(grant_id, token)
        if entry is None:
            return verdict
        entry["borrow"]["last_beat"] = time.time()
        entry["borrow"]["last_beat_mono"] = time.monotonic()
        if phase:
            entry["borrow"]["phase"] = str(phase)[:40]
        if machine:
            entry["borrow"]["machine"] = str(machine)[:80]
        self._save()
        return "ok"

    @_shared
    def borrow_result(self, grant_id: str, token: str, result: dict) -> str:
        """The borrowed run's result: ``ok`` when kept for the waiter, else
        why it was discarded (D7: a result after a revoke is nobody's)."""
        if self._reap():
            self._process_queue()
            self._save()
        entry, verdict = self._borrowed(grant_id, token)
        if entry is None:
            return verdict
        if entry["borrow"].get("result_file"):
            return "ok"  # a retried post of a result already kept
        self._prune_results()
        name = f"{grant_id}.json"
        try:
            self._results_dir.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(self._results_dir / name) as tmp:
                tmp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
                atomic.replace(tmp, self._results_dir / name)
        except OSError as exc:
            log.warning("window: borrowed result for %s not kept: %s", grant_id, exc)
            return "unkept"
        borrow = entry["borrow"]
        borrow["result_file"] = name
        borrow["phase"] = "done"
        borrow["exit_code"] = result.get("exit_code")
        self._save()
        return "ok"

    def _prune_results(self) -> None:
        try:
            files = list(self._results_dir.iterdir())
        except OSError:
            return
        cutoff = time.time() - BORROW_RESULT_TTL
        for path in files:
            with contextlib.suppress(OSError):
                if path.stat().st_mtime < cutoff:
                    path.unlink()

    @_shared
    def borrow_release(self, grant_id: str, token: str, reason: str = "") -> bool:
        """The borrower gives the request back (it could not reproduce the
        tree, it stopped, its daemon restarted): it waits here again now
        instead of after the heartbeat deadline."""
        entry, _ = self._borrowed(grant_id, token)
        if entry is None:
            return False
        self._revoke(entry, "released" + (f": {reason[:120]}" if reason else ""))
        self._process_queue()
        self._save()
        return True

    def _await_answer(self, grant_id: str) -> Optional[dict]:
        """What a waiter's await call answers now, or None to keep waiting."""
        holder = self._holder(grant_id)
        if holder is not None:
            answer = {"granted": True, "grant_id": grant_id,
                      "advisory_n": holder.get("workers")
                      or self._width(holder.get("cls", TARGETED), None)}
            if holder.get("forced"):
                answer["forced"] = True
            return answer
        entry = self._queued(grant_id)
        if entry is None:
            return {"granted": False, "cancelled": True}
        borrow = entry.get("borrow")
        if borrow and borrow.get("result_file"):
            path = self._results_dir / borrow["result_file"]
            try:
                remote = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                log.warning("window: borrowed result for %s unreadable: %s", grant_id, exc)
                self._revoke(entry, "result-unreadable")
                self._process_queue()
                self._save()
                return None
            cleaned = clean_result(remote.get("window_result"))
            if cleaned is not None:
                entry["result"] = cleaned
            self._unqueue(grant_id, "borrowed")
            self._drop_result_file(borrow)
            self._save()
            return {"granted": False, "grant_id": grant_id, "remote": remote}
        if not borrow:
            deadline = entry.get("wait_deadline")
            if deadline is not None and time.time() >= float(deadline):
                self._unqueue(grant_id, "timeout")
                self._save()
                return {"granted": False, "timeout": True}
        return None

    async def await_entry(
        self,
        grant_id: str,
        *,
        wait: float = AWAIT_STEP,
        gone: Optional[Callable[[], bool]] = None,
    ) -> dict:
        """One step of a waiter's wait after ``acquire`` answered ``borrowed``.

        Answers ``granted`` (it ran out of borrows and was granted here),
        ``remote`` (the borrowed run's result), ``cancelled``, ``timeout``
        (unborrowed past its wait), or ``pending`` after ``wait`` seconds (at
        most :data:`AWAIT_STEP`) -- then the client asks again.
        """
        end = time.monotonic() + max(0.0, min(float(wait), AWAIT_STEP))
        while True:
            with self._locked():
                if self._reap():
                    self._process_queue()
                    self._save()
                answer = self._await_answer(grant_id)
                if answer is not None:
                    return answer
                entry = self._queued(grant_id) or {}
                if time.monotonic() >= end or (gone is not None and gone()):
                    borrow = entry.get("borrow")
                    return {
                        "granted": False,
                        "pending": True,
                        "grant_id": grant_id,
                        "borrowed": self._borrow_brief(borrow) if borrow else None,
                    }
            await asyncio.sleep(min(SHARED_POLL, max(0.05, end - time.monotonic())))

    @_shared
    def limits_view(self) -> dict:
        """Who sets the limits and what is in force (claunch-k7x63)."""
        return {
            "values": self._all_limits(),
            "overrides": dict(self._overrides),
            "editable": self._owns_limits,
            # "published": a sub daemon enforcing the main daemon's limits;
            # "own": the owner, or a sub daemon nobody has published to yet.
            "source": (
                "own" if self._owns_limits or not self._published else "published"
            ),
            "by": self._limits_meta.get("by")
            or (self._instance or "default" if self._owns_limits else None),
            "set_by": self._limits_meta.get("set_by"),
            "set_at": self._limits_meta.get("set_at"),
            "bounds": {k: list(v) for k, v in LIMIT_BOUNDS.items()},
        }

    @_shared
    def set_limits(self, changes: dict, *, by: str = "") -> dict:
        """Override limits on the daemon that owns them (the main one).

        A value replaces the config key it overrides; ``None`` drops the
        override so the config default applies again. Raises
        :class:`LimitsNotEditable` on a daemon that enforces another
        daemon's limits, and ValueError on a bad request (nothing applied).
        """
        if not self._owns_limits:
            raise LimitsNotEditable(
                "the test window's limits are set on the main daemon "
                f"({self._limits_meta.get('by') or 'default'}); this daemon "
                f"({self._instance or 'default'}) shares its window and queue"
            )
        cleaned = validate_limits(changes)
        before = self._all_limits()
        for key, value in cleaned.items():
            if value is None:
                self._overrides.pop(key, None)
            else:
                self._overrides[key] = value
        self._limits_meta["set_by"] = by or None
        self._limits_meta["set_at"] = _utcnow()
        after = self._all_limits()
        # A raised cap or budget may admit a waiter now.
        self._process_queue()
        self._save()
        changed = {
            k: [before.get(k), after.get(k)]
            for k in after
            if before.get(k) != after.get(k)
        }
        log.info("window: limits changed by %s: %s", by or "?", changed)
        return self.limits_view()

    @_shared
    def status(self) -> dict:
        """The window as state anyone can read -- the whole point.

        Deliberately does not reap: status is a read, and a read with side
        effects is how a quiet ``status`` call ends up releasing somebody's
        grant. Reaping happens where grants are decided (``acquire``).
        """
        sweep_cap = self._sweep_cap()
        targeted_cap = self._targeted_cap()
        return {
            "holders": list(self._holders),
            "queue": [self._public(q) for q in self._queue],
            "leftovers": self._leftover_views(),
            "caps": {"sweep": sweep_cap, "targeted": targeted_cap,
                     "heavy": self._heavy_cap()},
            "max_wait": self.max_wait(),
            "borrow_timeout": self._borrow_timeout_src(),
            "reminder_interval": REMINDER_INTERVAL,
            "reminder_schedule": list(REMINDER_SCHEDULE),
            "cores": self._cores,
            # The width a targeted request made now would be granted.
            "advisory_n_now": self._width(TARGETED, None),
            "limits": dict(self._limits()),
            "workers_in_use": self.workers_in_use(),
            # The budget in force: limits.worker_budget (0 = off).
            "worker_budget": self._budget(),
            # Lane sizes and use (claunch-xavjh); None while lanes are off.
            "lanes": self.lanes_view(),
            "limits_control": self.limits_view(),
            "instance": self._instance,
            "state_path": str(self._state_path),
            "history_retention_days": HISTORY_RETENTION_DAYS,
            # Test load running without a grant (daemon/window_unwindowed.py):
            # the last scan, and what of it is charged against the budget.
            "unwindowed": self.unwindowed_view(),
        }

    def unwindowed_view(self) -> dict:
        source = self.unwindowed
        view: dict = {"enabled": False, "supported": False, "scanned_at": None, "groups": []}
        if source is not None:
            try:
                view = dict(source.view(covered=self.covered_pids()))
            except Exception:
                log.exception("window: unwindowed view unreadable")
        charges = self.unwindowed_charges()
        view["charges"] = charges
        view["charged_workers"] = sum(c["charge"] for c in charges)
        return view

    # ---- one session's view (the terminal header's strip) ------------------ #

    @_shared
    def estimate(self, cls: str, label: str = "") -> Optional[dict]:
        """How long a grant like this one usually holds, from the kept log.

        Same class and label first -- a label names the command, and one
        module's run says nothing about the full suite's -- then the class.
        ``ESTIMATE_MIN_SAMPLES`` runs are needed before a median is offered:
        one past run is an anecdote, and a countdown built on it is a guess
        dressed as a measurement. Runs that ended with their client gone are
        left out; their hold is not the run's length.

        The answer is kept per (cls, label) until the log changes: session_view
        asks once per holder and per waiting entry, and each scan was the whole
        log on the event loop (claunch-9fiyj). The cache dict is captured
        before the log is read and the writers rebind it after changing the
        log, so a scan that raced a change fills the dict that was dropped.
        """
        cache = self._estimates
        key = (cls, label)
        if key in cache:
            hit = cache[key]
            return dict(hit) if hit is not None else None
        answer = self._compute_estimate(cls, label)
        cache[key] = answer
        return dict(answer) if answer is not None else None

    def _compute_estimate(self, cls: str, label: str) -> Optional[dict]:
        runs = [
            r
            for r in self._history
            if r.get("cls") == cls
            and r.get("held_seconds") is not None
            and r.get("end") != "disconnected"
        ]
        candidates = []
        if label:
            candidates.append(("label", [r for r in runs if (r.get("label") or "") == label]))
        candidates.append(("class", runs))
        for basis, rows in candidates:
            if len(rows) < ESTIMATE_MIN_SAMPLES:
                continue
            held = [float(r["held_seconds"]) for r in rows]
            return {
                "basis": basis,
                "samples": len(held),
                "p50": _quantile(held, 0.5),
                "p90": _quantile(held, 0.9),
            }
        return None

    @_shared
    def session_episodes(self) -> Dict[str, float]:
        """``{session: start}`` for every session of this instance that holds
        or waits for the window now (claunch-uz50d).

        ``start`` is the earliest wall-clock moment the session's current
        episode began: a waiter's ``enqueued_at``, a holder's
        ``requested_at`` (its enqueue time, kept at grant) or else its
        ``acquired_at``. The keep-warm clock counts its window guarantee from
        it. A read, like :meth:`status`; it reaps nothing.
        """
        out: Dict[str, float] = {}
        entries = [(h, ("requested_at", "acquired_at")) for h in self._holders]
        entries += [(q, ("enqueued_at",)) for q in self._queue]
        for entry, fields in entries:
            session = entry.get("session")
            if not session or not self._mine(entry):
                continue
            start = None
            for field in fields:
                start = _parse_ts(entry.get(field))
                if start is not None:
                    break
            if start is None:
                continue
            name = str(session)
            out[name] = min(out.get(name, start), start)
        return out

    def _brief_holder(self, holder: dict, now: float) -> dict:
        acquired = _parse_ts(holder.get("acquired_at"))
        elapsed = round(max(0.0, now - acquired), 1) if acquired is not None else None
        estimate = self.estimate(holder.get("cls", TARGETED), holder.get("label") or "")
        remaining = None
        if estimate and estimate.get("p50") is not None and elapsed is not None:
            remaining = round(estimate["p50"] - elapsed, 1)
        return {
            "grant_id": holder.get("grant_id"),
            "cls": holder.get("cls"),
            "session": holder.get("session"),
            "instance": holder.get("instance") or "",
            "label": holder.get("label") or "",
            "workers": holder.get("workers"),
            "forced": bool(holder.get("forced")),
            "acquired_at": holder.get("acquired_at"),
            "elapsed_seconds": elapsed,
            "estimate": estimate,
            # Negative once the run has outlived its median: the strip says
            # "over", it does not count below zero.
            "remaining_seconds": remaining,
            "result": holder.get("result"),
            "verdict": clean_verdict(holder.get("verdict")),
            # Whether a verdict reaches its result (judge refuses it otherwise).
            "verdict_aware": bool(holder.get("verdict_aware")),
            # Whether it may be deferred (the defer button shows only then).
            "defer_aware": bool(holder.get("defer_aware")),
            # A borrowed holder runs on another machine: no verdict here.
            "borrowed": bool(holder.get("borrowed")),
        }

    @_shared
    def session_view(self, session: str, now: Optional[float] = None) -> dict:
        """The window as it concerns ONE session: what it holds, where it waits.

        A read, like :meth:`status` -- it reaps nothing. ``holding`` carries
        the elapsed time and the history's median for a grant like it;
        ``waiting`` carries the queue position, how many are ahead, how long
        it has waited and the rule that keeps it out (the same words
        :meth:`acquire` gives the requester). ``window`` is the whole
        machine in a few numbers, with every holder's elapsed/remaining, so
        a waiter can see whom it waits on. ``last`` is the session's most
        recent finished run in the kept log.
        """
        now = time.time() if now is None else now
        holders = [self._brief_holder(h, now) for h in self._holders]
        holding = [h for h in holders if self._same_session(h, session)]
        waiting = []
        for index, entry in enumerate(self._queue):
            if not self._same_session(entry, session):
                continue
            ahead = [q for q in self._queue[:index] if not q.get("borrow")
                     and (q.get("cls") == HEAVY) == (entry.get("cls") == HEAVY)]
            enqueued = _parse_ts(entry.get("enqueued_at"))
            borrow = entry.get("borrow")
            reason = (
                f"borrowed by {borrow.get('machine')} ({borrow.get('phase')})"
                if borrow
                else self._blocker(entry["cls"], session, ahead, entry=dict(entry))
            )
            if reason is None:
                reason = (
                    f"{len(ahead)} request(s) are queued ahead"
                    if ahead
                    else "about to be granted"
                )
            waiting.append(
                {
                    "grant_id": entry.get("grant_id"),
                    "cls": entry.get("cls"),
                    "label": entry.get("label") or "",
                    "priority": self._priority(entry),
                    "position": index + 1,
                    "ahead": len(ahead),
                    "enqueued_at": entry.get("enqueued_at"),
                    "waited_seconds": (
                        round(max(0.0, now - enqueued), 1) if enqueued is not None else None
                    ),
                    "reason": reason,
                    "borrowed": self._borrow_brief(borrow) if borrow else None,
                    "verdict": clean_verdict(entry.get("verdict")),
                    "verdict_aware": bool(entry.get("verdict_aware")),
                    "defer_aware": bool(entry.get("defer_aware")),
                    # A waiter may be deferred only when its runner can take
                    # its place (judge; claunch-az237.8.3).
                    "defer_queued": _defer_queued(entry),
                    "estimate": self.estimate(entry["cls"], entry.get("label") or ""),
                }
            )
        last = next(
            (r for r in reversed(self._history) if self._same_session(r, session)),
            None,
        )
        sweep_cap = self._sweep_cap()
        budget = self._budget()
        return {
            "session": session,
            "holding": holding,
            "waiting": waiting,
            "last": last,
            "window": {
                "holders": holders,
                "queued": len(self._queue),
                "sweep_queued": any(q["cls"] == SWEEP for q in self._queue),
                "caps": {"sweep": sweep_cap, "targeted": self._targeted_cap(),
                         "heavy": self._heavy_cap()},
                "workers_in_use": self.workers_in_use(),
                "worker_budget": budget if budget > 0 else None,
                "unwindowed_charge": self.unwindowed_charge(),
            },
        }

    # ---- the exit hook -------------------------------------------------------- #

    @_shared
    def session_exited(self, session) -> None:
        """The manager's exit funnel: a session that ends gives the window back.

        Called synchronously in the loop. A bound process may outlive its
        session, so its grant stays until that process exits or releases it.
        """
        name = session.sdef.name
        held = [h for h in self._holders if self._same_session(h, name)
                and not (h.get("bound") and int(h.get("pid") or 0) > 0
                         and pid_alive(int(h["pid"])))]
        queued = [q for q in self._queue if self._same_session(q, name)]
        if not held and not queued:
            if self._open.pop(name, None) is not None:
                self._save()
            return
        for entry in held + queued:
            self._record(entry, "session_exited")
        self._holders = [h for h in self._holders if h not in held]
        self._queue = [q for q in self._queue if not self._same_session(q, name)]
        self._open.pop(name, None)
        self._process_queue()
        self._save()


def _gap_text(seconds: float) -> str:
    minutes = int(round(seconds / 60))
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def schedule_text() -> str:
    """``30m, 1h, 2h, 4h, 5h, then every 5h`` -- the reminder backoff."""
    gaps = ", ".join(_gap_text(g) for g in REMINDER_SCHEDULE)
    return f"{gaps}, then every {_gap_text(REMINDER_SCHEDULE[-1])}"


def reminder_block(
    holder: dict, *, next_gap: Optional[float] = None, unreleased: bool = False,
) -> str:
    """The independent reminder sent while a session keeps a test grant.

    ``next_gap`` is the wait until the following reminder.  ``unreleased``
    is the one immediate notice: the grant's bound process is gone but the
    daemon could not release the grant."""
    grant_id = holder.get("grant_id") or "?"
    cls = holder.get("cls") or "unknown"
    label = holder.get("label") or "no label"
    acquired = holder.get("acquired_at") or "unknown time"
    pid = int(holder.get("pid") or 0)
    bound = bool(holder.get("bound")) and pid > 0
    process = (f"pid: {pid} ({'alive' if pid_alive(pid) else 'not alive'})"
               if bound else "pid: not bound")
    release = f"`claunch window release --grant-id {grant_id}`"
    if unreleased:
        guidance = ("This grant's process has ended but the daemon could not "
                    f"release the grant. Release it with {release}.")
    elif bound:
        guidance = ("This grant is bound to the process. Keep it while the process "
                    "is alive; it releases the grant when it finishes.")
    else:
        guidance = ("If the test completed or failed, release it now with "
                    f"{release}. "
                    "If it is still running, keep the grant and continue with its result.")
    if unreleased:
        cadence = "sent once because the grant could not be released"
    else:
        cadence = f"repeats on a backoff ({schedule_text()}) while this grant is held"
    lines = [
        "---",
        "# claunch window: release reminder -- machine-generated, not typed by "
        f"the user; {cadence}",
        f"grant: {grant_id} ({cls})",
        f"held since: {acquired}",
        f"label: {label}",
        process,
    ]
    if next_gap is not None and not unreleased:
        lines.append(f"next reminder: in {_gap_text(next_gap)}")
    lines += [f"protocol: {guidance}", "---"]
    return "\n".join(lines)


def _held_since(holder: dict) -> Optional[float]:
    """Wall-clock seconds at which ``holder`` was granted, if recorded."""
    stamp = holder.get("acquired_ts")
    if stamp is not None:
        try:
            return float(stamp)
        except (TypeError, ValueError):
            pass
    return _parse_ts(holder.get("acquired_at"))


class WindowReminderClock:
    """Remind live session holders to release the measurement window.

    The clock has no authority to release a live holder: a process can still
    be running after its terminal stops producing output, and releasing such
    a grant would permit an overlapping measurement.  It does release a
    *bound* grant whose process is gone (:meth:`WindowManager.reap_exited`,
    claunch-trh9f.4) -- that end is mechanical and nobody needs telling.  An
    unbound grant (``claunch window acquire``: no process stands behind it)
    is only reminded.  Reminders back off along :data:`REMINDER_SCHEDULE`,
    counted from the grant's ``held since``.
    """

    def __init__(
        self,
        manager,
        window: WindowManager,
        *,
        poll: float = REMINDER_POLL,
    ) -> None:
        self.manager = manager
        self.window = window
        self.poll = poll
        #: grant id -> how many schedule slots are spent (delivered, or
        #: already past when this daemon first saw the grant).
        self._spent: Dict[str, int] = {}
        #: Grants whose dead process could not be released: told once.
        self._stuck: Dict[str, bool] = {}
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.poll)
                # The scan takes the state lock and reads the state file: on
                # a saturated disk that held the loop (claunch-lrt95.6). The
                # books it keeps are this task's own, and the deliveries wait
                # for it, so nothing else touches them meanwhile.
                due = await pools.background(off_loop, self.scan, time.time())
                for holder in due:
                    await self._deliver(holder)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("window reminder clock tick failed")

    def _release_exited(self) -> bool:
        try:
            self.window.reap_exited()
            return True
        except Exception:
            log.exception("window: releasing exited bound grants failed")
            return False

    def scan(self, now: Optional[float] = None) -> List[dict]:
        """Release exited bound grants, then return the holders a reminder is
        due for (wall-clock ``now``).  A due entry carries ``_unreleased``
        when it is the one notice for a grant that could not be released."""
        stamp = time.time() if now is None else now
        self._release_exited()
        status = self.window.status()
        holders = status.get("holders") or []
        here = status.get("instance") or ""
        live = set()
        due: List[dict] = []
        for holder in holders:
            grant_id = str(holder.get("grant_id") or "")
            session = holder.get("session")
            if not grant_id or not session:
                continue
            if (holder.get("instance") or "") != here:
                # Another daemon instance's session: its name means nothing
                # in this manager (claunch-afmzw).
                continue
            live.add(grant_id)
            if bound_exit_reason(holder) is not None:
                # Its process is gone and it is still here: the release
                # failed (or raced). Say so once, now; no backoff for it.
                if not self._stuck.get(grant_id):
                    due.append(dict(holder, _unreleased=True))
                continue
            held = _held_since(holder)
            elapsed = max(0.0, stamp - held) if held is not None else 0.0
            if grant_id not in self._spent:
                # First sight (a new grant, or this daemon restarted): the
                # slots already past are spent, so a restart reminds nobody.
                self._spent[grant_id] = reminders_passed(elapsed)
                continue
            if elapsed >= reminder_offset(self._spent[grant_id]):
                due.append(dict(holder, _elapsed=elapsed))
        for book in (self._spent, self._stuck):
            for grant_id in list(book):
                if grant_id not in live:
                    del book[grant_id]
        return due

    async def _deliver(self, holder: dict) -> None:
        """Deliver one due reminder; only a successful delivery spends its
        slot (a failed one is retried at the next poll)."""
        session_name = str(holder.get("session") or "")
        grant_id = str(holder.get("grant_id") or "")
        if not session_name or not grant_id:
            return
        try:
            session = self.manager.get(session_name)
        except Exception:
            return
        if getattr(session, "exited", False):
            return
        unreleased = bool(holder.get("_unreleased"))
        elapsed = float(holder.get("_elapsed") or 0.0)
        spent = reminders_passed(elapsed)
        text = (reminder_block(holder, unreleased=True) if unreleased
                else reminder_block(holder, next_gap=reminder_gap(spent)))
        try:
            with delivery_wake("notice"):
                delivered = await session.deliver(text)
        except Exception:
            log.exception("window reminder delivery to %r failed", session_name)
            return
        if delivered:
            if unreleased:
                self._stuck[grant_id] = True
            else:
                # Every slot up to now is spent: a reminder that was late
                # (the session was busy) does not make the next one early.
                self._spent[grant_id] = spent
            log.info("window release reminder delivered to %r (%s)", session_name, grant_id)
