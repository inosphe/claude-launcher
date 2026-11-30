"""The leader's sweep-script warning bar (claunch-jkrxm, daemon/sweep_warning.py).

A session driving an ``improv-leader-v2`` run gets ``sweep_warning`` on its
``GET /api/cflow2/rail`` row while its repository has no ``tools/sweep.py``,
or while the newest ended job of that repository was skipped because its
script could not be used. Any other session's row never carries it.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import delayed_sweep
from claude_launcher.cflow2 import layers, runtime
from claude_launcher.daemon import api as api_mod, cflow2_web, sweep_warning
from claude_launcher.daemon.manager import SessionManager

LEADER = """\
cflow: 2
name: improv-leader-v2
description: stand-in for the leader workflow
nodes:
  w: {title: W, prompt: work}
body: w
"""

WORKER = LEADER.replace("improv-leader-v2", "improv-worker-v2")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


@pytest.fixture
def repo(home, tmp_path, monkeypatch):
    d = tmp_path / "repo"
    v2 = d / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "improv-leader-v2.yaml").write_text(LEADER, encoding="utf-8")
    (v2 / "improv-worker-v2.yaml").write_text(WORKER, encoding="utf-8")
    git(d, "init", "-q")
    git(d, "config", "user.email", "t@example.com")
    git(d, "config", "user.name", "t")
    (d / "base").write_text("b")
    git(d, "add", "base")
    git(d, "commit", "-qm", "base")
    git(d, "branch", "-M", "master")
    monkeypatch.setattr(layers, "package_dir", lambda: tmp_path / "no-package-v2")
    monkeypatch.setattr(cflow2_web, "_RAIL", {})
    monkeypatch.setattr(delayed_sweep, "default_database", lambda: tmp_path / "jobs.sqlite3")
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.chdir(d)
    sweep_warning.reset()
    yield d
    sweep_warning.reset()


def merge(repo, name):
    git(repo, "switch", "-qc", name)
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "commit", "-qm", name)
    git(repo, "switch", "-q", "master")
    git(repo, "merge", "--no-ff", "-qm", "merge " + name, name)
    return git(repo, "rev-parse", "HEAD")


def rail(repo):
    """``GET /api/cflow2/rail`` with a leader ``lead`` and a worker ``work``,
    both standing in ``repo``."""
    from aiohttp.test_utils import TestClient, TestServer

    cwd = str(repo)
    runtime.start(layers.load("improv-leader-v2", cwd), cwd=cwd, scope="lead", caps={})
    runtime.start(layers.load("improv-worker-v2", cwd), cwd=cwd, scope="work", caps={})
    sessions = [SimpleNamespace(sdef=SimpleNamespace(name=n, cwd=cwd),
                                status=lambda: "idle", exited=False)
                for n in ("lead", "work")]

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
        mgr.list = lambda *a, **k: sessions
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/api/cflow2/rail", headers={"Authorization": "Bearer sekrit"})
            assert resp.status == 200
            return (await resp.json())["rows"]
        finally:
            await client.close()

    return asyncio.run(run())


def test_a_leader_in_a_repository_without_a_sweep_script_gets_the_missing_bar(repo):
    rows = rail(repo)
    path = str(Path(git(repo, "rev-parse", "--show-toplevel")) / "tools" / "sweep.py")
    assert rows["lead"]["workflow"] == "improv-leader-v2"
    assert rows["lead"]["sweep_warning"] == {"kind": "missing", "path": path}
    assert "sweep_warning" not in rows["work"], "workers do not run the sweep"


def test_a_leader_whose_last_job_skipped_an_unusable_script_gets_that_error(repo):
    (repo / "tools").mkdir()
    tool = repo / "tools" / "sweep.py"
    tool.write_text("raise SystemExit(2)\n")
    q = delayed_sweep.Queue()
    job = q.enqueue(repo, merge(repo, "a"), "a", "lead", tool)
    assert job["status"] == "queued"
    q.claim()
    delayed_sweep.run_one(q, job["id"], repo.parent / "scratch")
    assert delayed_sweep.script_skip(q.get(job["id"]))["kind"] == "unusable"
    warning = rail(repo)["lead"]["sweep_warning"]
    assert warning == {"kind": "unusable", "path": str(tool.resolve()),
                       "error": "import failed: SystemExit(2)", "job": job["id"]}


def test_the_bar_clears_once_a_later_job_ends_another_way(repo):
    (repo / "tools").mkdir()
    tool = repo / "tools" / "sweep.py"
    tool.write_text("raise SystemExit(2)\n")
    q = delayed_sweep.Queue()
    first = q.enqueue(repo, merge(repo, "a"), "a", "lead", tool)
    q.claim()
    delayed_sweep.run_one(q, first["id"], repo.parent / "scratch")
    second = q.enqueue(repo, merge(repo, "b"), "b", "lead", tool)
    q.finish(second["id"], "passed", "receipt.json")
    assert "sweep_warning" not in rail(repo)["lead"]


def test_a_repository_with_a_working_script_and_no_jobs_has_no_bar(repo):
    (repo / "tools").mkdir()
    (repo / "tools" / "sweep.py").write_text("")
    assert "sweep_warning" not in rail(repo)["lead"]


def test_the_answer_is_cached_per_repository_and_git_is_read_once_per_directory(
        repo, monkeypatch):
    reads, spawned = [], []
    real_run = subprocess.run

    def run(args, **kwargs):
        if list(args[:1]) == ["git"]:
            spawned.append(args)
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)

    def factory():
        def latest(common):
            reads.append(common)
            return None
        return latest

    rows = {"lead": {"workflow": "improv-leader-v2", "cwd": str(repo)}}
    sweep_warning.stamp(rows, factory)
    sweep_warning.stamp(rows, factory)
    assert rows["lead"]["sweep_warning"]["kind"] == "missing"
    assert len(spawned) == 1
    (repo / "tools").mkdir()
    (repo / "tools" / "sweep.py").write_text("")
    assert sweep_warning.cached_warning(str(repo), factory, now=time.monotonic()
                                        + sweep_warning.TTL + 1) is None
    assert len(reads) == 1 and len(spawned) == 1


def test_a_row_outside_a_repository_has_no_bar(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    sweep_warning.reset()
    rows = {"lead": {"workflow": "improv-leader-v2", "cwd": str(tmp_path)},
            "gone": {"workflow": "improv-leader-v2", "sweep_warning": {"kind": "missing"}}}
    sweep_warning.stamp(rows, lambda: (lambda common: None))
    assert "sweep_warning" not in rows["lead"] and "sweep_warning" not in rows["gone"]
