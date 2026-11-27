"""Helpers for the test worker tests (claunch-i5bqz.2): a daemon that serves
only the pool routes on a real TCP port, and a small git repository whose
commit and tree a lease names."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Tuple

from aiohttp import web

from claude_launcher.daemon import worker_pool

#: Short protocol timings so a test sees several heartbeats in a second.
FAST = {"enabled": True, "heartbeat": 0.3, "lease_timeout": 5.0, "worker_timeout": 5.0}
#: How long ``stop`` lets open requests finish before it cancels them. aiohttp
#: waits 60 s by default, and a worker's lease long-poll (up to 25 s, held by
#: the daemon) kept ``stop`` waiting ~24 s after a separate worker process was
#: terminated (claunch-g0c9c MEASURED). This daemon is the test's own.
SHUTDOWN_TIMEOUT = 0.5


class PoolDaemon:
    """``worker_pool.install`` on its own aiohttp app, bound to 127.0.0.1.

    Each instance keeps its registry in ``root`` (the module's
    ``pool_path`` is pointed there while the pool is built), so two of them
    in one test are two daemons."""

    def __init__(self, root: Path, name: str = "d1", settings: dict = FAST) -> None:
        self.root = root
        self.name = name
        self.settings = dict(settings)
        self.app = None
        self.runner = None
        self.url = ""

    @property
    def pool(self) -> worker_pool.WorkerPool:
        return self.app["worker_pool"]

    async def start(self, port: int = 0) -> "PoolDaemon":
        app = web.Application()
        app["relay_state"] = lambda: {"name": self.name}
        saved = worker_pool.pool_path
        worker_pool.pool_path = lambda: self.root / "pool" / "workers.json"
        try:
            worker_pool.install(app, app.router)
        finally:
            worker_pool.pool_path = saved
        app["worker_pool"].config = lambda: dict(self.settings)
        self.app = app
        self.runner = web.AppRunner(app, shutdown_timeout=SHUTDOWN_TIMEOUT)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", port)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        return self

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None

    def workers(self):
        return list(self.pool.workers.values())

    def approve_all(self) -> int:
        n = 0
        for rec in self.workers():
            if rec["status"] == "pending":
                self.pool.approve(rec["worker_id"])
                n += 1
        return n


async def until(cond, what: str, timeout: float = 20.0, step: float = 0.05):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        value = cond()
        if value:
            return value
        if loop.time() >= deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(step)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def make_repo(root: Path, files: dict = None) -> Tuple[Path, str, str]:
    """A git repository with one commit; returns (path, sha, tree)."""
    repo = root / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "t")
    files = files or {
        "tests/test_ok.py": "def test_ok():\n    assert True\n\n\ndef test_two():\n    assert 1 + 1 == 2\n",
        "tests/test_bad.py": "def test_bad():\n    assert False\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo, git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD^{tree}")
