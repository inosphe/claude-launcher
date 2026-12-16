"""A person's skip / reject on a windowed test run (claunch-az237.8).

The window knows one pid per grant: the process that acquired it (the
``claunch window run`` CLI, ``tools/changed_tests.py``, ``tools/sweep.py``,
or pytest itself through ``pytest_window_plugin``). That root writes the
receipt the run's consumers read, so the root must not be the process that
is ended -- a run whose root died leaves no receipt, and its verdict would
reach nobody.

So a verdict on a held run goes in this order:

1. :meth:`WindowManager.judge` writes the verdict on the grant (saved first).
2. :func:`end_descendants` ends the root's descendants -- the pytest, its
   xdist workers, a browser -- SIGTERM, then SIGKILL after a grace.
3. A root that registered ``verdict_signal`` (pytest holding its own grant,
   which may have no child at all) also gets ``SIGUSR1``.
4. The root sees its child end, reads the verdict (``GET
   /api/window/verdict``), exits 0 for ``skip`` and 1 for ``reject``, writes
   the verdict into its receipt and releases the window.
5. :class:`VerdictClock` ends a root still holding the window
   :data:`window.VERDICT_GRACE` seconds after the verdict, and evicts it:
   the history then says ``human_<verdict>_forced`` -- no receipt was written.

A waiting run is simpler: it leaves the queue and its acquire answers with
the verdict, so the root never starts the tests.

``defer`` (claunch-az237.8.1) ends nothing. It is taken only on a held run
whose request said ``defer_aware``: that root runs its tests in a runner
process it started. The root reads the verdict at its next poll, moves the
grant to the runner (``POST /api/window/handoff``, :meth:`WindowManager.handoff`)
and exits 75 only once that is answered; the runner finishes the tests,
writes their real result with the verdict and releases the window. The clock
does not end a deferred run.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import time
from typing import Callable, List, Optional

from . import memory_guard
from . import window as window_mod

log = logging.getLogger(__name__)

#: Seconds between the clock's looks for overdue verdicts.
POLL = 5.0
#: The signal a ``verdict_signal`` root is sent (pytest's handler reads the
#: verdict and exits; see ``pytest_window_plugin``).
ROOT_SIGNAL = getattr(signal, "SIGUSR1", None)


def end_descendants(pid: int, *, grace: float = memory_guard.KILL_GRACE,
                    spare_children: bool = False) -> int:
    """SIGTERM every descendant of ``pid`` (not ``pid`` itself), then SIGKILL
    what is left after ``grace`` seconds. Returns how many were signalled.
    ``spare_children`` leaves ``pid``'s own children alive and ends only
    their descendants: a ``defer_aware`` root's child is its runner, which
    must outlive its tests to write the verdict into the receipt
    (claunch-az237.8.1). Blocking: run it off the event loop."""
    if pid <= 0 or pid == os.getpid():
        return 0
    tree = [p for p in memory_guard.process_tree(pid)[1:] if p != os.getpid()]
    if spare_children:
        kids = set(memory_guard._children_map().get(pid, []))
        tree = [p for p in tree if p not in kids]
    sent = 0
    for p in tree:
        with contextlib.suppress(OSError):
            os.kill(p, signal.SIGTERM)
            sent += 1
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and any(memory_guard._alive(p) for p in tree):
        time.sleep(0.2)
    kill = getattr(signal, "SIGKILL", signal.SIGTERM)
    for p in tree:
        if memory_guard._alive(p):
            with contextlib.suppress(OSError):
                os.kill(p, kill)
    return sent


def signal_root(pid: int) -> bool:
    """Tell a ``verdict_signal`` root to read its verdict. False = not sent."""
    if ROOT_SIGNAL is None or pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, ROOT_SIGNAL)
    except OSError:
        return False
    return True


async def apply(window, grant_id: str, verdict: str, *, by: str = "",
                reason: str = "",
                ender: Optional[Callable[[int], int]] = None,
                signaller: Optional[Callable[[int], bool]] = None) -> dict:
    """Judge one run and, if it is held here, end the root's descendants.

    Returns :meth:`WindowManager.judge`'s answer with ``ended`` (how many
    processes were signalled) and ``signalled`` (whether the root got
    :data:`ROOT_SIGNAL`) for a held run.
    """
    answer = window.judge(grant_id, verdict, by=by, reason=reason)
    if answer.get("error") or answer.get("state") != "held":
        return answer
    if verdict not in window_mod.ENDING_VERDICTS:
        # A deferred run goes on; its root reads the verdict at its next poll.
        answer["ended"] = 0
        answer["signalled"] = False
        return answer
    pid = int(answer.get("pid") or 0)
    answer["ended"] = 0
    answer["signalled"] = False
    if pid <= 0 or not answer.get("mine"):
        # A pid-less grant (``claunch window acquire`` from a shell) has no
        # process to end; another instance's holder is that daemon's. Both
        # read the verdict when they next look, or the clock ends them.
        return answer
    holder = window.holder_view(grant_id) or {}
    if holder.get("verdict_signal"):
        answer["signalled"] = (signaller or signal_root)(pid)
    spare = bool(holder.get("defer_aware"))
    try:
        if ender is not None:
            answer["ended"] = await asyncio.to_thread(ender, pid)
        else:
            answer["ended"] = await asyncio.to_thread(
                end_descendants, pid, spare_children=spare)
    except Exception:  # noqa: BLE001 - the clock still ends the root later
        log.exception("window verdict: could not end the descendants of pid %s", pid)
    return answer


def runner_descendants(root: int) -> list:
    """The live processes ``root`` started, for :meth:`WindowManager.handoff`
    (``memory_guard.process_tree``: psutil when present, else the ``/proc``
    ppid chain, or on Windows the Toolhelp32 snapshot, claunch-iw67w).
    Blocking: run it off the event loop."""
    return [p for p in memory_guard.process_tree(root)[1:] if p != root]


def forced_notice(holder: dict) -> str:
    """What the holder's session is told when the clock ended its root."""
    record = holder.get("verdict") or {}
    return "\n".join([
        "---",
        "# claunch window: a judged test run was ended -- machine-generated, "
        "not typed by the user",
        f"grant: {holder.get('grant_id') or '?'} ({holder.get('cls') or '?'})",
        f"label: {holder.get('label') or 'no label'}",
        f"verdict: {record.get('verdict') or '?'} by {record.get('by') or 'a person'}",
        f"The run did not end within {int(window_mod.VERDICT_GRACE)}s of the "
        "verdict, so the daemon ended its whole process tree and took the "
        "window back. No receipt was written: the verdict did not reach the "
        "run's result, and the run counts as not measured. Run it again, or "
        "ask the person to judge the new run.",
        "---",
    ])


class VerdictClock:
    """Ends a judged run's root that still holds the window after the grace.

    That root did not read its verdict (code from before claunch-az237.8, a
    root that hangs): the daemon ends its whole tree and takes the window
    back, so the window is not held for a run a person already ended.
    """

    def __init__(self, window, manager=None, *, poll: float = POLL,
                 ender: Optional[Callable[[int], int]] = None) -> None:
        self.window = window
        self.manager = manager
        self.poll = poll
        self._ender = ender or memory_guard.end_tree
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
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("window verdict clock tick failed")

    async def tick(self, now: Optional[float] = None) -> List[dict]:
        """One look; returns the holders ended."""
        ended: List[dict] = []
        for holder in self.window.overdue_verdicts(now):
            pid = int(holder.get("pid") or 0)
            if pid > 0:
                try:
                    await asyncio.to_thread(self._ender, pid)
                except Exception:  # noqa: BLE001 - the grant still comes back
                    log.exception("window verdict: could not end pid %s", pid)
            self.window.evict(holder["grant_id"], end="evicted")
            log.warning(
                "window verdict: %s still held %ss after its %s; ended pid %s",
                holder.get("grant_id"), int(window_mod.VERDICT_GRACE),
                (holder.get("verdict") or {}).get("verdict"), pid,
            )
            ended.append(holder)
            await self._tell(holder)
        return ended

    async def _tell(self, holder: dict) -> None:
        name = str(holder.get("session") or "")
        if not name or self.manager is None:
            return
        try:
            session = self.manager.get(name)
        except Exception:  # noqa: BLE001 - no such session
            return
        if getattr(session, "exited", False):
            return
        with contextlib.suppress(Exception):
            await session.deliver(forced_notice(holder))
