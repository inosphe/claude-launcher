"""claunch-2ybw3.14: the clock's heartbeat says the clock is working, or stops.

Three times on 2026-11-23 the cflow2 clock stopped with no exception logged.
The heartbeat was written through the same background pool as the passes, so
it went silent with them, and nothing recorded what the pool threads were
doing. The heartbeat now runs on its own thread and is written only while the
last pass started or made progress recently; a stall is logged once with every
thread's stack, and SIGUSR1 dumps them to ``<daemon dir>/stacks.log``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import threading
import time

import pytest

from claude_launcher.cflow2 import executors
from claude_launcher.daemon import cflow2_clock, pools


class FakeManager:
    def list(self):
        return []

    def get(self, name):
        raise KeyError(name)


def _clock(**kw):
    kw.setdefault("probe_runner", None)
    kw.setdefault("threaded", False)
    kw.setdefault("heartbeat", True)
    return cflow2_clock.Cflow2Clock(FakeManager(), poll=5, **kw)


@pytest.fixture(autouse=True)
def _no_dispatcher():
    executors.register(None)
    yield
    executors.register(None)
    executors.clear_heartbeat()


def _beat_written(clock, now):
    """Whether a due, unforced heartbeat write happens at ``now``."""
    executors.clear_heartbeat()
    clock._last_beat = 0.0
    clock._beat(now=now)
    return executors.read_heartbeat() is not None


# -- the condition -----------------------------------------------------------------


def test_nothing_is_judged_before_the_first_pass():
    clock = _clock()
    assert clock.stalled(now=time.time()) is None
    assert _beat_written(clock, time.time())


def test_a_pass_waiting_for_a_pool_thread_within_schedule_max_writes():
    clock = _clock()
    now = time.time()
    clock._submitted = now - cflow2_clock.SCHEDULE_MAX + 5
    assert clock.stalled(now) is None
    assert _beat_written(clock, now)


def test_a_pass_never_scheduled_past_schedule_max_withholds_the_heartbeat():
    """The 2026-11-23 shape: every background thread held, the pass queued."""
    clock = _clock()
    now = time.time()
    clock._progress = now - 30            # the previous pass was recent ...
    clock._submitted = now - cflow2_clock.SCHEDULE_MAX - 1   # ... this one never ran
    why = clock.stalled(now)
    assert why and "has not started" in why and "no free pool thread" in why
    assert not _beat_written(clock, now)


def test_a_running_pass_follows_progress_max():
    clock = _clock()
    now = time.time()
    clock._scanning = True
    clock._progress = now - cflow2_clock.PROGRESS_MAX + 5
    assert clock.stalled(now) is None and _beat_written(clock, now)
    clock._progress = now - cflow2_clock.PROGRESS_MAX - 1
    assert "no progress" in clock.stalled(now)
    assert not _beat_written(clock, now)


def test_between_passes_no_pass_started_for_progress_max_withholds_it():
    """The loop held up before it submits a pass (a trigger, a restart)."""
    clock = _clock()
    now = time.time()
    clock._progress = now - 30
    assert clock.stalled(now) is None and _beat_written(clock, now)
    clock._progress = now - cflow2_clock.PROGRESS_MAX - 1
    assert "no pass has started" in clock.stalled(now)
    assert not _beat_written(clock, now)


def test_starting_the_pass_clears_the_submission(tmp_path):
    clock = _clock()
    clock._submitted = time.time() - cflow2_clock.SCHEDULE_MAX - 100
    seen = []
    clock.cwds = lambda: (seen.append((clock._scanning, clock._submitted)) or [])
    clock.scan()
    assert seen == [(True, 0.0)]
    assert not clock._scanning and clock._progress > 0
    assert clock.stalled() is None


def test_a_forced_write_at_pass_start_ignores_the_old_stall():
    clock = _clock()
    clock._submitted = time.time() - cflow2_clock.SCHEDULE_MAX - 100
    clock.cwds = lambda: []
    clock.scan()
    assert executors.read_heartbeat() is not None


# -- the published state (claunch-2ybw3.14 (4)) ----------------------------------


def test_the_state_is_idle_before_the_first_pass_and_ok_while_working():
    clock = _clock()
    now = time.time()
    assert clock.state(now) == {"state": "idle", "kind": None, "since": None}
    clock._progress = now - 30
    assert clock.state(now) == {"state": "ok", "kind": None, "since": None}


@pytest.mark.parametrize("kind", ["no-progress", "not-scheduled", "no-pass"])
def test_each_stall_condition_is_published_with_its_kind_and_last_working_moment(kind):
    clock = _clock()
    now = time.time()
    if kind == "no-progress":
        clock._scanning = True
        last = clock._progress = now - cflow2_clock.PROGRESS_MAX - 1
    elif kind == "not-scheduled":
        clock._progress = now - 30
        last = clock._submitted = now - cflow2_clock.SCHEDULE_MAX - 1
    else:
        last = clock._progress = now - cflow2_clock.PROGRESS_MAX - 1
    assert clock.state(now) == {"state": "stalled", "kind": kind, "since": last}
    assert clock.stalled(now)        # the same judgement the heartbeat follows


def test_the_state_does_not_change_while_one_stall_lasts():
    """The run page redraws when its payload changes; a field that ticked
    with the clock would redraw it on every poll for the whole stall."""
    clock = _clock()
    now = time.time()
    clock._progress = now - cflow2_clock.PROGRESS_MAX - 1
    assert clock.state(now) == clock.state(now + 300)
    assert clock.stalled(now) != clock.stalled(now + 300)   # the log line does tick


# -- the log -----------------------------------------------------------------------


def test_a_stall_logs_every_threads_stack_once_and_its_end(caplog):
    clock = _clock()
    now = time.time()
    clock._submitted = now - cflow2_clock.SCHEDULE_MAX - 1
    caplog.set_level(logging.WARNING, logger=cflow2_clock.log.name)
    stacks = clock.watch(now)
    assert stacks and f"--- thread {threading.current_thread().name}" in stacks
    assert "test_a_stall_logs_every_threads_stack_once_and_its_end" in stacks
    assert clock.watch(now + 20) is None                # same stall: once
    stalled = [r for r in caplog.records if "cflow2 clock stalled" in r.getMessage()]
    assert len(stalled) == 1 and "Thread stacks:" in stalled[0].getMessage()
    clock._submitted = 0.0
    clock._progress = now + 21                          # a pass ran
    assert clock.watch(now + 22) is None
    assert any("cflow2 clock resumed" in r.getMessage() for r in caplog.records)
    clock._submitted = now + 30                         # a new stall logs again
    assert clock.watch(now + 30 + cflow2_clock.SCHEDULE_MAX + 1)


def test_no_log_while_working(caplog):
    clock = _clock()
    caplog.set_level(logging.WARNING, logger=cflow2_clock.log.name)
    assert clock.watch(time.time()) is None
    assert not caplog.records


# -- end to end: a full background pool --------------------------------------------


def test_a_full_pool_stops_the_heartbeat_and_logs_the_stacks(monkeypatch, caplog):
    """The heartbeat thread keeps running while the pool never runs the pass:
    it withholds the write and logs the stall, instead of going silent."""
    monkeypatch.setattr(cflow2_clock, "HEARTBEAT_EVERY", 0.05)
    monkeypatch.setattr(cflow2_clock, "SCHEDULE_MAX", 0.3)
    caplog.set_level(logging.WARNING, logger=cflow2_clock.log.name)
    gate = threading.Event()

    async def never(func, *args, **kwargs):     # every pool thread is held
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return []

    monkeypatch.setattr(pools, "background", never)

    async def go():
        clock = cflow2_clock.Cflow2Clock(FakeManager(), poll=0.01, probe_runner=None,
                                         threaded=False, heartbeat=True)
        clock.start()
        try:
            # the beat thread writes at first (no pass judged yet) ...
            deadline = time.time() + 5
            while executors.read_heartbeat() is None and time.time() < deadline:
                await asyncio.sleep(0.02)
            assert executors.read_heartbeat() is not None
            deadline = time.time() + 5
            while (not any("cflow2 clock stalled" in r.getMessage() for r in caplog.records)
                   and time.time() < deadline):
                await asyncio.sleep(0.02)
            last = executors.read_heartbeat()["ts"]
            await asyncio.sleep(0.3)
            assert executors.read_heartbeat()["ts"] == last    # ... then withholds it
        finally:
            gate.set()
            await clock.shutdown()
        assert clock._beat_thread is None

    asyncio.run(go())
    msgs = [r.getMessage() for r in caplog.records if "cflow2 clock stalled" in r.getMessage()]
    assert len(msgs) == 1
    assert "no free pool thread" in msgs[0] and "--- thread cflow2-heartbeat" in msgs[0]


# -- SIGUSR1 -----------------------------------------------------------------------


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="no SIGUSR1 on this platform")
def test_sigusr1_appends_every_threads_stack_under_the_daemon_dir(monkeypatch, tmp_path):
    from claude_launcher.daemon import __main__ as daemon_main

    monkeypatch.setattr(daemon_main, "stack_dump_path", lambda: tmp_path / "stacks.log")
    release = threading.Event()
    threads = [threading.Thread(target=release.wait, name=f"filler-{i}", daemon=True)
               for i in range(120)]  # more than faulthandler's 100-thread cap
    try:
        for t in threads:
            t.start()
        path = daemon_main._register_stack_dump()
        assert path == tmp_path / "stacks.log"
        os.kill(os.getpid(), signal.SIGUSR1)
        deadline = time.time() + 5
        while "MainThread" not in (path.read_text() if path.exists() else "") \
                and time.time() < deadline:
            time.sleep(0.02)  # the Python handler runs once the main thread is back in Python
        text = path.read_text()
        assert "Stack (most recent call first)" in text  # faulthandler: the receiving (main) thread
        assert "MainThread" in text
        assert "test_sigusr1_appends_every_threads_stack_under_the_daemon_dir" in text
        assert text.count("\nThread 0x") >= 121
        assert "filler-0" in text and "filler-119" in text
    finally:
        release.set()
        daemon_main._unregister_stack_dump()


#: ``futex`` syscall numbers by machine. Only x86_64 was measured (2026-11-27,
#: ``/proc/self/task/<tid>/syscall`` read ``202 <mutex address> 0x80`` while the
#: main thread waited in ``pthread_mutex_lock``); aarch64 is the generic table's
#: number and was not measured on a machine.
_FUTEX_SYSCALL = {"x86_64": 202, "aarch64": 98}


def _waits_on_futex(syscall_path: str, futex_nr: int, address: int) -> bool:
    """Whether the thread behind ``syscall_path`` sits in ``futex(address, ...)``.

    The file reads ``running`` while the thread executes, and ``<nr> <arg1> ...``
    (hex arguments) while it is blocked in a syscall.
    """
    with open(syscall_path) as handle:
        fields = handle.read().split()
    if len(fields) < 2 or fields[0] == "running":
        return False
    return int(fields[0]) == futex_nr and int(fields[1], 16) == address


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="pthread mutex via libc")
def test_sigusr1_writes_the_main_stack_while_main_is_stuck_in_a_c_call(monkeypatch, tmp_path):
    """The main thread waits on a pthread mutex (a C call that restarts after a signal and
    never returns to bytecode). faulthandler writes its stack at once; the all-thread dump
    comes from the Python handler, so it appears only after the main thread runs Python.

    The helper sends the signal only once the main thread is seen blocked in the futex of
    that mutex. Sent earlier, the signal reaches the main thread while it still runs
    bytecode on its way into ``pthread_mutex_lock``, the Python handler writes the
    all-thread dump at once, and ``MainThread`` is in the file before the helper reads it
    (sweep 3d8476d2, claunch-0ephi.4.1)."""
    import ctypes
    import platform

    from claude_launcher.daemon import __main__ as daemon_main

    futex_nr = _FUTEX_SYSCALL.get(platform.machine())
    if futex_nr is None:
        pytest.skip(f"no futex syscall number recorded for {platform.machine()!r}")
    syscall_path = f"/proc/self/task/{threading.main_thread().native_id}/syscall"
    try:
        with open(syscall_path) as handle:
            handle.read()
    except OSError as exc:
        pytest.skip(f"cannot read {syscall_path} to see the main thread block ({exc})")

    monkeypatch.setattr(daemon_main, "stack_dump_path", lambda: tmp_path / "stacks.log")
    libc = ctypes.CDLL(None)
    mutex = ctypes.create_string_buffer(128)
    assert libc.pthread_mutex_init(mutex, None) == 0
    assert libc.pthread_mutex_lock(mutex) == 0  # held by the main thread
    seen = {}

    def send_and_watch():
        path = tmp_path / "stacks.log"
        deadline = time.time() + 10
        while not _waits_on_futex(syscall_path, futex_nr, ctypes.addressof(mutex)):
            if time.time() > deadline:
                with open(syscall_path) as handle:
                    seen["not_blocked"] = handle.read().strip()
                libc.pthread_mutex_unlock(mutex)
                return
            time.sleep(0.005)
        os.kill(os.getpid(), signal.SIGUSR1)
        deadline = time.time() + 5
        while time.time() < deadline:
            text = path.read_text() if path.exists() else ""
            if "Stack (most recent call first)" in text:
                break
            time.sleep(0.02)
        seen["while_stuck"] = path.read_text() if path.exists() else ""
        libc.pthread_mutex_unlock(mutex)  # release the main thread (a normal mutex)

    helper = threading.Thread(target=send_and_watch, name="send-and-watch", daemon=True)
    try:
        daemon_main._register_stack_dump()
        helper.start()
        libc.pthread_mutex_lock(mutex)  # blocks in C until the helper unlocks it
        helper.join(5)
        assert "not_blocked" not in seen, (
            f"the main thread was not seen in the mutex futex within 10 s: {seen}")
        stuck = seen["while_stuck"]
        assert "Stack (most recent call first)" in stuck
        assert "test_sigusr1_writes_the_main_stack_while_main_is_stuck_in_a_c_call" in stuck
        assert "MainThread" not in stuck  # the all-thread dump waits for Python bytecode
        deadline = time.time() + 5
        while "MainThread" not in (tmp_path / "stacks.log").read_text() and time.time() < deadline:
            time.sleep(0.02)
        assert "MainThread" in (tmp_path / "stacks.log").read_text()
    finally:
        daemon_main._unregister_stack_dump()


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="no SIGUSR1 on this platform")
def test_registering_the_dump_leaves_sigusr1_unblocked_for_child_processes(monkeypatch, tmp_path):
    """A signal mask is inherited across fork/exec; a blocked SIGUSR1 would reach every
    session shell and window-verdict root the daemon starts."""
    import subprocess
    import sys

    from claude_launcher.daemon import __main__ as daemon_main

    monkeypatch.setattr(daemon_main, "stack_dump_path", lambda: tmp_path / "stacks.log")
    try:
        daemon_main._register_stack_dump()
        assert signal.SIGUSR1 not in signal.pthread_sigmask(signal.SIG_BLOCK, set())
        out = subprocess.run(
            [sys.executable, "-c",
             "import re;print(re.search(r'SigBlk:\\s*([0-9a-f]+)', open('/proc/self/status').read()).group(1))"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert not int(out, 16) & (1 << (signal.SIGUSR1 - 1))
    finally:
        daemon_main._unregister_stack_dump()
