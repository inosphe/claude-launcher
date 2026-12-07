"""A session's git branch is never read on the daemon's event loop.

A daemon was once found frozen: every session unreachable, every socket
unanswered, the shutdown it was sent unread — because the rail's poll had
called ``_branch_of``, which ran ``git rev-parse`` inline, and that git never
came back. One hung read of one checkout stopped the whole daemon.

So two things hold here. The branch reading happens off the loop (the loop
answers from cache and never waits on a subprocess), and the git underneath
it is bounded (a read that outstays its welcome is a failure, not a wait).

The reading itself no longer spawns git -- ``worktree.current_branch`` reads
the checkout's HEAD file (that is the whole of ``tests/
test_branch_from_head_file.py``). What these tests hold is the half that did
not change: the daemon still never reads it on the loop, and the ``_git``
helper the rest of this module carries still bounds its calls.
"""

from __future__ import annotations

import asyncio
import subprocess
import threading
import time

from claude_launcher import worktree as worktree_mod
from claude_launcher.daemon import api as api_mod


def _clear_cache() -> None:
    api_mod._branch_cache.clear()
    api_mod._branch_reading.clear()


def test_a_hung_git_does_not_hold_the_event_loop(tmp_path, monkeypatch):
    _clear_cache()
    started = threading.Event()
    release = threading.Event()

    def _slow(cwd):
        started.set()
        release.wait(10)
        return "wedged-branch"

    monkeypatch.setattr(worktree_mod, "current_branch", lambda p: _slow(str(p)))
    monkeypatch.setattr(api_mod.worktree_mod, "current_branch", lambda p: _slow(str(p)))

    async def scenario():
        began = time.monotonic()
        # The reading is in flight and has answered nothing yet: the poll gets
        # the empty branch it can render, immediately.
        assert api_mod._branch_of(str(tmp_path)) == ""
        assert time.monotonic() - began < 2.0
        assert started.wait(5), "the reading never started"
        # And the loop is still the loop: it schedules, sleeps and wakes while
        # the git it asked for is still hanging.
        await asyncio.sleep(0)
        assert api_mod._branch_of(str(tmp_path)) == ""
        release.set()
        for _ in range(100):
            await asyncio.sleep(0.05)
            if api_mod._branch_cache.get(str(tmp_path), ("", 0))[0]:
                break
        # Once it lands, the next asker gets it without a git of their own.
        assert api_mod._branch_of(str(tmp_path)) == "wedged-branch"

    asyncio.run(scenario())
    _clear_cache()


def test_one_reading_per_directory_no_matter_how_often_it_is_polled(
    tmp_path, monkeypatch
):
    _clear_cache()
    calls = []
    release = threading.Event()

    def _slow(_path):
        calls.append(1)
        release.wait(10)
        return "b"

    monkeypatch.setattr(api_mod.worktree_mod, "current_branch", _slow)

    async def scenario():
        for _ in range(20):
            assert api_mod._branch_of(str(tmp_path)) == ""
        await asyncio.sleep(0.2)
        release.set()

    asyncio.run(scenario())
    assert len(calls) == 1, f"a git per poll: {len(calls)}"
    _clear_cache()


def test_a_reading_asked_from_another_thread_is_scheduled_on_the_named_loop(
    tmp_path, monkeypatch
):
    """The precompute builder runs on its own thread and answers the rail's
    polls, so it is the one that must ask for the branch reading -- with the
    daemon's loop named. The scheduling is handed to that loop's thread;
    the builder neither blocks nor touches the loop's internals
    (claunch-0ephi.10)."""
    _clear_cache()
    reads = []
    monkeypatch.setattr(api_mod.worktree_mod, "current_branch",
                        lambda p: (reads.append(threading.get_ident()), "b")[1])
    loop = asyncio.new_event_loop()
    driving = threading.Event()

    def drive():
        asyncio.set_event_loop(loop)
        driving.set()
        loop.run_forever()

    daemon = threading.Thread(target=drive, daemon=True)
    daemon.start()
    assert driving.wait(5)
    answered = {}

    def builder():
        answered["branch"] = api_mod._branch_of(str(tmp_path), loop=loop)

    asker = threading.Thread(target=builder)
    try:
        asker.start()
        asker.join(5)
        # The builder got the empty answer a poll can render, immediately.
        assert answered["branch"] == ""
        for _ in range(200):
            if api_mod._branch_cache.get(str(tmp_path), ("", 0))[0] == "b":
                break
            time.sleep(0.02)
        assert api_mod._branch_cache[str(tmp_path)][0] == "b"
        # The git ran on the daemon loop's executor, not on either thread.
        assert reads and threading.get_ident() not in reads
    finally:
        loop.call_soon_threadsafe(loop.stop)
        daemon.join(5)
        loop.close()
        _clear_cache()


def test_a_read_only_git_that_outstays_its_timeout_is_a_failure_not_a_wait(
    monkeypatch, tmp_path
):
    def _timeout(*a, **kw):
        assert kw.get("timeout"), "a reading git must carry a timeout"
        raise subprocess.TimeoutExpired(cmd="git", timeout=kw["timeout"])

    monkeypatch.setattr(subprocess, "run", _timeout)
    done = worktree_mod._git(["rev-parse", "HEAD"], cwd=str(tmp_path), timeout=1)
    assert done.returncode != 0
    assert "did not finish" in done.stderr
    # And the caller above it turns that into "no branch", not an exception.
    assert worktree_mod.current_branch(tmp_path) == ""


def test_the_branch_directory_check_is_a_separate_step(tmp_path, monkeypatch):
    # claunch-6oxg6 (B): the session list runs ``_branch_dir`` (an isdir) in a
    # worker and hands the loop ``checked=True``, so the loop does no stat.
    _clear_cache()
    assert api_mod._branch_dir(str(tmp_path)) == str(tmp_path)
    assert api_mod._branch_dir(str(tmp_path / "missing")) == ""
    assert api_mod._branch_dir("") == ""
    import os
    calls = []
    real = os.path.isdir
    monkeypatch.setattr(api_mod.os.path, "isdir", lambda p: calls.append(p) or real(p))
    api_mod._branch_cache[str(tmp_path)] = ("main", time.monotonic())
    assert api_mod._branch_of(str(tmp_path), checked=True) == "main"
    assert calls == []


def test_a_saturated_interactive_pool_does_not_hold_the_branch_reading(
    tmp_path, monkeypatch
):
    """claunch-lrt95.13: the reading has a pool of its own.

    On the loop's default executor this millisecond read queued behind jobs
    that hold a worker for minutes (a definition sweep, an index swap). Here
    every interactive worker is held, and the reading must still land.
    """
    from claude_launcher.daemon import pools

    _clear_cache()
    monkeypatch.setattr(
        api_mod.worktree_mod, "current_branch", lambda p: "free-branch")
    release = threading.Event()

    async def scenario():
        loop = asyncio.get_running_loop()
        pools.install(loop, {"thread_pool_interactive": 2})
        started = [threading.Event(), threading.Event()]
        busy = [
            loop.run_in_executor(None, lambda e=e: (e.set(), release.wait(10)))
            for e in started
        ]
        for e in started:
            assert e.wait(5), "the interactive workers never started"
        try:
            assert api_mod._branch_of(str(tmp_path)) == ""
            for _ in range(40):
                await asyncio.sleep(0.05)
                if str(tmp_path) not in api_mod._branch_reading:
                    break
            # Every interactive worker is still held; the reading landed anyway.
            assert not any(f.done() for f in busy)
            assert api_mod._branch_of(str(tmp_path)) == "free-branch"
        finally:
            release.set()
            await asyncio.gather(*busy)

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        pools.shutdown()
        _clear_cache()
