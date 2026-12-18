"""A lease ends, so its budget comes back (claunch-i5bqz.48).

``WorkerProcess.used()`` is the width of the leases in ``running``. A lease
leaves ``running`` only when ``_drive`` reaches its ``finally``, so anything
in a lease's run that never ends keeps the budget taken. Two such places:

* the checkout cleanup (``git worktree remove`` / ``prune``) had no time limit
  and the run waits for it uncancellably;
* nothing bounded the lease as a whole.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import types

import pytest

from claude_launcher import worker_lease as wl
from claude_launcher import worker_policy as wp
from claude_launcher import worker_process as wproc

from _pool_daemon import make_repo

PLATFORM = {"os": "linux", "wsl": False, "arch": "x86_64", "python": "3.12.1"}
IDLE = wp.Reading(cpu_pct=1.0, mem_available_mb=64000.0, idle_seconds=None, cpus=8)

SUITES = {
    "tests/test_ok.py": "def test_ok():\n    pass\n",
    "tests/test_slow.py": "import time\n\n\ndef test_slow():\n    time.sleep(120)\n",
}


class Hang:
    """``git worktree remove`` and ``git worktree prune`` that do not end.

    A call that names no ``timeout`` waits on ``release`` (the test sets it
    at its end so no thread is left behind); a call with a ``timeout``
    raises ``TimeoutExpired`` as ``subprocess.run`` does when it runs out.
    """

    def __init__(self, monkeypatch) -> None:
        self.release = threading.Event()
        self.calls = []
        real = subprocess.run

        def run(argv, *a, **kw):
            words = [str(x) for x in argv] if isinstance(argv, (list, tuple)) else []
            if words[:1] == ["git"] and ("prune" in words or ("worktree" in words and "remove" in words)):
                self.calls.append(("timeout" in kw and kw["timeout"], words[-1]))
                if kw.get("timeout") is None:
                    self.release.wait(60)
                    return subprocess.CompletedProcess(argv, 0, b"", b"")
                raise subprocess.TimeoutExpired(argv, kw["timeout"])
            return real(argv, *a, **kw)

        monkeypatch.setattr(subprocess, "run", run)


def _worker(tmp_path):
    return wproc.WorkerProcess(
        "w1", config_file=tmp_path / "wcfg" / "config.json",
        status_file=tmp_path / "wcfg" / "status.json",
        measure=lambda: IDLE, platform=PLATFORM, disk=lambda: (10 ** 7, "X:\\"))


def _start(worker, repo, sha, tree, files, *, limit=None, timeout=None, baseline=False):
    """Hand ``worker`` one lease the way ``lease_round`` does; its result posts."""
    posted = []

    async def call(conn, path, body):
        posted.append((path, body))
        return 200, {"accepted": True}

    worker._call = call
    worker.cfg["workspaces"] = {"ws": {"path": str(repo), "python": sys.executable,
                                       "setup": [sys.executable, "-c", "pass"]}}
    job = {"job_id": "j-1", "kind": "targeted", "workspace": "ws", "commit": sha, "tree": tree,
           "files": files}
    if limit is not None:
        job["lease_limit"] = limit
    if timeout is not None:
        job["timeout"] = timeout
    if baseline:
        job["baseline"] = True
    conn = types.SimpleNamespace(key="d1", token=None, error=None)
    lid = worker._start(conn, {"lease_id": "l-1", "job": job},
                        wp.Budget(total=2, sweep_width=2, targeted_width=1))
    return lid, posted


async def _used_returns_to_zero(worker, seconds):
    deadline = asyncio.get_running_loop().time() + seconds
    while worker.used() and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.1)
    return worker.used()


def _scenario(tmp_path, files, *, wait, **kw):
    repo, sha, tree = make_repo(tmp_path, SUITES)
    worker = _worker(tmp_path)
    box = {}

    async def go():
        lid, posted = _start(worker, repo, sha, tree, files, **kw)
        assert worker.used() == 1
        box["used"] = await _used_returns_to_zero(worker, wait)
        box["posted"] = posted
        for entry in list(worker.running.values()):
            entry.task.cancel()

    return worker, box, go


def _outcome(posted):
    return next(b for p, b in posted if p.endswith("/result"))["outcome"]


def test_a_cleanup_git_that_never_ends_does_not_keep_the_budget(tmp_path, monkeypatch):
    hang = Hang(monkeypatch)
    _, box, go = _scenario(tmp_path, ["tests/test_ok.py"], wait=20)
    try:
        asyncio.run(go())
    finally:
        hang.release.set()
    assert box["used"] == 0
    assert _outcome(box["posted"]) == "passed"
    assert hang.calls, "the cleanup ran no git worktree command"


def test_a_lease_past_its_limit_is_ended_and_gives_the_budget_back(tmp_path):
    _, box, go = _scenario(tmp_path, ["tests/test_slow.py"], wait=30, limit=2, timeout=100)
    asyncio.run(go())
    assert box["used"] == 0
    assert _outcome(box["posted"]) == "timeout"


def test_a_lease_past_its_limit_with_a_cleanup_git_that_never_ends_gives_the_budget_back(
        tmp_path, monkeypatch):
    """The two together: the limit ends the run and the cleanup after it
    does not end. Either fix alone leaves ``used()`` at 1."""
    hang = Hang(monkeypatch)
    _, box, go = _scenario(tmp_path, ["tests/test_slow.py"], wait=30, limit=2)
    try:
        asyncio.run(go())
    finally:
        hang.release.set()
    assert box["used"] == 0
    assert _outcome(box["posted"]) == "timeout"


def test_a_job_without_a_limit_gets_the_worker_default(tmp_path, monkeypatch):
    """A daemon from before the setting sends no ``lease_limit``."""
    monkeypatch.setattr(wl, "DEFAULT_LEASE_LIMIT", 2.0)
    _, box, go = _scenario(tmp_path, ["tests/test_slow.py"], wait=30)
    asyncio.run(go())
    assert box["used"] == 0
    assert _outcome(box["posted"]) == "timeout"


def test_the_default_limit_is_three_hours():
    assert wl.DEFAULT_LEASE_LIMIT == 10800


@pytest.mark.parametrize("given, want", [(None, 10800.0), (0, 10800.0), (-5, 10800.0),
                                         ("x", 10800.0), (True, 10800.0), (60, 60.0), ("90", 90.0)])
def test_the_limit_of_a_job_reads_a_positive_number_and_falls_back_otherwise(given, want):
    assert wl.lease_limit_of({"lease_limit": given}) == want
    assert wl.lease_limit_of({}) == 10800.0
