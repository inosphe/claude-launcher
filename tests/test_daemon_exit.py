"""The daemon ends itself once the teardown is done (claunch-4rie4).

``main`` returns with the successor spawned, the singleton lock released and
``daemon.json`` removed, but the interpreter's own exit joins every non-daemon
executor thread. On 2026-11-12 the outgoing daemon was still alive five
minutes later, one ``background_3`` thread in D state and the main thread
waiting on it, while the successor served. ``finish_process`` bounds that
wait, names what outlasted it, and ends the process.

The behaviour is a process exit, so these run a child interpreter; calling it
in-process would take pytest's interpreter with it.
"""

from __future__ import annotations

import subprocess
import sys
import time

CHILD = """
import threading, time
from claude_launcher.daemon import __main__ as daemon_main

probe = threading.Thread(target=time.sleep, args=({seconds},), name="{name}")
probe.start()
daemon_main.finish_process(0, grace={grace})
"""


def _run(tmp_path, *, name: str, seconds: float, grace: float):
    code = CHILD.format(seconds=seconds, name=name, grace=grace)
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
    )


def test_a_stuck_background_thread_does_not_keep_the_process_alive(tmp_path):
    began = time.monotonic()
    done = _run(tmp_path, name="background_probe", seconds=60, grace=0.3)
    took = time.monotonic() - began
    assert done.returncode == 0
    assert took < 10, f"the process outlived its grace ({took:.1f}s)"
    assert "background_probe" in done.stderr, "the thread that held the exit is named"


def test_a_thread_outside_the_pool_is_not_waited_for(tmp_path):
    done = _run(tmp_path, name="not-a-pool-thread", seconds=60, grace=0.3)
    assert done.returncode == 0
    assert "still running after teardown" not in done.stderr


def test_no_lingering_thread_exits_immediately(tmp_path):
    done = _run(tmp_path, name="background_probe", seconds=0, grace=5)
    assert done.returncode == 0
    assert "still running after teardown" not in done.stderr
