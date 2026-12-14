"""A shell's shutdown hangs it up instead of waiting out its grace.

An interactive bash ignores SIGTERM. ``ShellPty.shutdown`` stopped it softly
with SIGTERM, so every shell sat out the whole grace (2.0 s) before the
SIGKILL, and the daemon's two shell hooks held each shutdown for 4 s
(claunch-t9z1o). SIGHUP -- what a closed terminal sends -- ends the shell at
once, and the shell passes it on to the command it is running, so nothing it
started is left behind.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

import pytest

from claude_launcher import posix_shell
from claude_launcher.daemon import clipty

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or posix_shell.find_posix_bash() is None,
    reason="needs a POSIX pty and bash",
)

GRACE = 2.0


def _session_pids(sid: int) -> set[int]:
    pids = set()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            if os.getsid(int(entry)) == sid:
                pids.add(int(entry))
        except OSError:
            continue
    return pids


async def _until(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


def test_shutdown_ends_an_interactive_shell_and_its_running_command(tmp_path):
    async def go():
        shell = clipty.ShellPty(
            argv=["bash", "--norc", "--noprofile", "-i"], cwd=str(tmp_path)
        )
        assert await shell.restart()
        sid = os.getsid(shell.pid)
        shell._pty.write(b"sleep 300\n")  # noqa: SLF001 -- the user's keystrokes
        assert await _until(lambda: len(_session_pids(sid)) >= 2), (
            "the command never started under the shell"
        )
        started = time.monotonic()
        await shell.shutdown(grace=GRACE)
        took = time.monotonic() - started
        gone = await _until(lambda: not _session_pids(sid), timeout=2.0)
        left = _session_pids(sid)
        for pid in left:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        return took, gone, left

    took, gone, left = asyncio.run(go())
    assert took < GRACE / 2, f"shutdown waited {took:.2f}s: the shell outlived the soft stop"
    assert gone, f"processes left in the shell's session: {sorted(left)}"
