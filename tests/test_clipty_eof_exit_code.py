"""ShellPty's EOF handler and an exit status that is not collectable yet.

The PTY's EOF can reach the loop before the child's exit status can be
collected (the claunch-hc19g race, claunch-0j6gb.1): the first
``exit_code()`` after EOF answers ``None`` for a child that did exit with a
code. ``ShellPty._on_eof`` read it once, so the shell's ``exit`` frame and its
snapshot carried ``None`` for a shell that had exited 0 (claunch-gqmdj).

The tests drive ``_on_eof`` with a fake pty, so the order of EOF and reap is
fixed by the test and not by the machine's scheduler.
"""

from __future__ import annotations

import asyncio
import logging

from claude_launcher.daemon import clipty, pty_backend


class FakePty:
    """A pty whose exit status is unknown for the first ``unknown_reads`` reads."""

    def __init__(self, code, unknown_reads):
        self.code = code
        self.unknown_reads = unknown_reads
        self.reads = 0
        self.closed = False
        self.pid = 4242

    def exit_code(self):
        self.reads += 1
        if self.reads <= self.unknown_reads:
            return None
        return self.code

    def close(self):
        self.closed = True

    def terminate(self, force=False):
        pass


def _shell_on(pty):
    """A ShellPty whose current child is ``pty``, without spawning one."""
    shell = clipty.ShellPty(argv=["true"], cwd=".", config={})
    shell._pty = pty
    shell.exited = False
    shell._ever_started = True
    return shell


def _frames(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


async def _settle(shell, timeout=2.0):
    """Wait until the exit frame of the current EOF has been broadcast."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        task = getattr(shell, "_eof_task", None)
        if task is None or task.done():
            return
        assert asyncio.get_running_loop().time() < deadline, "EOF wait never ended"
        await asyncio.sleep(0.01)


def test_an_exit_code_collected_after_eof_reaches_the_exit_frame():
    async def go():
        pty = FakePty(code=0, unknown_reads=1)
        shell = _shell_on(pty)
        q, _ = shell.attach()
        shell._on_eof(pty)
        await _settle(shell)
        assert shell.exited is True
        assert shell.exit_code == 0
        assert pty.closed is True
        assert _frames(q) == [("exit", 0)]

    asyncio.run(go())


def test_an_exit_code_known_at_eof_is_broadcast_without_waiting():
    async def go():
        pty = FakePty(code=3, unknown_reads=0)
        shell = _shell_on(pty)
        q, _ = shell.attach()
        shell._on_eof(pty)
        # Synchronous: no loop turn is needed for a code that is already known.
        assert shell.exit_code == 3
        assert pty.closed is True
        assert _frames(q) == [("exit", 3)]

    asyncio.run(go())


def test_an_exit_code_never_collected_ends_as_none_within_the_reap_bound(
        monkeypatch, caplog):
    monkeypatch.setattr(pty_backend, "REAP_TIMEOUT", 0.1)

    async def go():
        pty = FakePty(code=0, unknown_reads=10**9)
        shell = _shell_on(pty)
        q, _ = shell.attach()
        loop = asyncio.get_running_loop()
        started = loop.time()
        shell._on_eof(pty)
        await _settle(shell)
        elapsed = loop.time() - started
        assert shell.exit_code is None
        assert pty.closed is True
        assert _frames(q) == [("exit", None)]
        # 0.02 s steps over a 0.1 s bound: a handful of reads, not a spin.
        assert pty.reads <= 10
        assert elapsed < 1.0

    with caplog.at_level(logging.WARNING, logger=clipty.log.name):
        asyncio.run(go())
    assert any("exit code of the shell unknown" in r.getMessage()
               for r in caplog.records)


def test_a_restart_during_the_wait_leaves_the_new_child_alone():
    async def go():
        old = FakePty(code=0, unknown_reads=3)
        shell = _shell_on(old)
        q, _ = shell.attach()
        shell._on_eof(old)
        # restart() replaces the child while the old one's code is pending:
        # it retires the old child, then spawns the successor.
        shell._retire_child(*shell._detach_child())
        new = FakePty(code=7, unknown_reads=0)
        shell._pty = new
        shell.exited = False
        shell.exit_code = None
        await _settle(shell)
        assert shell._pty is new
        assert shell.exited is False
        assert shell.exit_code is None
        assert new.closed is False
        assert new.reads == 0
        assert _frames(q) == []

    asyncio.run(go())
