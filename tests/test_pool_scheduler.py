"""The test worker pool's scheduler (claunch-i5bqz.4, daemon/pool_scheduler.py,
docs/test-worker-pool.md section 10).

A window (``WindowManager``) and a registry (``WorkerPool``) in this test's
temporary directory, a fake worker client driving the registry's own
methods, and a local bare repository as the remote: nothing reaches a real
daemon, a real worker process (claunch-i5bqz.2) or a real remote.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path
from typing import Optional

import pytest

from claude_launcher import test_window, workspaces
from claude_launcher.daemon import pool_baseline, pool_scheduler, window_borrow, worker_pool
from claude_launcher.daemon import window as window_mod
from claude_launcher.daemon.pool_scheduler import PoolScheduler
from claude_launcher.daemon.window import WindowManager
from claude_launcher.daemon.worker_pool import WorkerPool

LINUX = {"os": "linux", "arch": "x86_64", "wsl": True, "python": "3.12.4"}
WINDOWS = {"os": "windows", "arch": "x86_64", "python": "3.12.4"}
SECRET = "s" * 40
POOL_CFG = {"enabled": True, "heartbeat": 15.0, "lease_timeout": 60.0, "worker_timeout": 60.0}


class Clock:
    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=master",
         "-C", str(cwd), *args],
        check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    """A clone whose origin is a bare repository on disk, master pushed."""
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(bare)], check=True)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(bare), str(clone)], check=True, capture_output=True)
    (clone / "tests").mkdir()
    _commit(clone, "tests/test_ok.py", "def test_ok():\n    assert True\n")
    _git(clone, "push", "-q", "origin", "HEAD:master")
    _git(clone, "fetch", "-q", "origin")
    return clone, bare


class Rig:
    """A window, a registry and the scheduler between them."""

    def __init__(self, tmp_path, repo_top: Path, **cfg) -> None:
        shape = dict(window_mod.DEFAULT_LIMITS, lane_targeted=0, lane_sweep=0)
        self.window = WindowManager(None, caps=lambda: (1, 0), limits=lambda: shape,
                                    state_path=tmp_path / "window.json", cores=8)
        self.pool_cfg = dict(POOL_CFG)
        self.pool = WorkerPool(tmp_path / "pool" / "workers.json", clock=time.time,
                               daemon_name=lambda: "d1", config=lambda: dict(self.pool_cfg))
        self.cfg = dict(pool_scheduler.DEFAULTS, enabled=True, heartbeat=15.0,
                        push_protected=["master", "main"], **cfg)
        self.clock = Clock()
        self.top = str(repo_top.resolve())
        #: other checkouts of the workspace (a session's worktree)
        self.tops: tuple = ()
        #: the workspace's registered path (workspaces.get), None when unregistered
        self.registered: Optional[str] = None
        self.sched = self.scheduler()

    def scheduler(self) -> PoolScheduler:
        def config():
            out = dict(self.cfg)
            out["enabled"] = self.pool_cfg["enabled"] and self.cfg["enabled"]
            return out

        sched = PoolScheduler(self.window, self.pool, config=config, clock=self.clock,
                              workspace_of=lambda top: "claunch" if top in (self.top, *self.tops)
                              else None,
                              workspace_path=lambda name: self.registered if name == "claunch" else None)
        self.pool.on_done = sched.on_done
        self.pool.on_requeue = sched.on_requeue
        self.window.pool_router = sched
        return sched

    def seed_baseline(self, platform, failures=None, workspace="claunch"):
        """A ready baseline of ``platform`` (claunch-i5bqz.5), as if its run
        had finished: the tests that would take no job before it."""
        key = worker_pool.platform_key(platform)
        store = self.sched.baselines
        store.request(workspace, key, platform_info=dict(platform), toplevel=self.top,
                      args=["tests"], by="test")
        store.update_run(workspace, key, state="running", job_id="b-seed.1",
                         commit="c" * 40, tree="t" * 40, branch="master")
        return store.finish(workspace, key, failures=dict(failures or {}), worker="seed")

    def worker(self, name="w1", platform=LINUX, *, total=1, eligible=True, baseline=True):
        wid = self.pool.register({"protocol": 1, "name": name, "platform": dict(platform),
                                  "version": "0.1", "workspaces": ["claunch"],
                                  "enroll_secret": SECRET})["worker_id"]
        self.pool.approve(wid)
        token = self.pool.register_status({"protocol": 1, "worker_id": wid,
                                           "enroll_secret": SECRET})["token"]
        rec = self.pool.authenticate(f"Bearer {token}")
        self.beat(rec, total=total, eligible=eligible)
        if baseline and self.sched.baselines.ready("claunch", worker_pool.platform_key(platform)) is None:
            self.seed_baseline(platform)
        return rec

    def beat(self, rec, *, total=1, eligible=True):
        self.pool.heartbeat(rec, {"protocol": 1, "budget": {"total": total},
                                  "policy_state": {"mode": "dedicated", "eligible": eligible,
                                                   "reasons": []}})

    def info(self, args=("tests", "-q"), **over) -> dict:
        info = test_window.borrow_info(list(args), cwd=self.top)
        info.update(over)
        return info


async def _claim(rig: Rig, rec) -> dict:
    return await rig.pool.claim(rec, {"protocol": 1, "wait": 0})


def _result(rig: Rig, rec, lease, *, outcome="passed", code=0, platform=WINDOWS, **extra):
    body = {"protocol": 1, "outcome": outcome, "exit_code": code, "platform": platform,
            "commit": lease["job"]["commit"], "tree": lease["job"]["tree"], "duration": 3.5,
            "counts": {"passed": 2, "failed": 0 if outcome == "passed" else 1,
                       "skipped": 0, "errors": 0},
            "output_tail": "2 passed in 3.5s\n", "junit": "<testsuite/>",
            "origin": lease["job"]["origin"], **extra}
    return rig.pool.result(rec, lease["lease_id"], body)


async def _sweep(rig: Rig, info=None, wait=30.0):
    """A sweep acquisition with borrow info, as tools/sweep.py and the
    conftest send it."""
    return await rig.window.acquire("sweep", session=None, pid=os.getpid(), label="sweep",
                                    wait=wait, borrow=info if info is not None else rig.info())


async def _queued_targeted(rig: Rig, info=None):
    task = asyncio.create_task(rig.window.acquire(
        "targeted", session=None, pid=os.getpid(), label="pytest t", wait=30.0,
        borrow=info if info is not None else rig.info(("tests/test_ok.py",))))
    for _ in range(200):
        await asyncio.sleep(0.01)
        queue = rig.window.status()["queue"]
        if queue:
            return task, queue[-1]["grant_id"]
    raise AssertionError("never queued")


def _entry(rig: Rig, gid: str) -> dict:
    return next(q for q in rig.window.status()["queue"] if q["grant_id"] == gid)


# ---- the default: nothing changes when no worker can take it ---------------- #

def _shape(answer: dict) -> dict:
    return {k: answer.get(k) for k in ("granted", "advisory_n", "borrowed")}


@pytest.mark.parametrize("setup", ["no-worker", "pool-off", "schedule-off", "no-router"])
def test_acquisition_is_unchanged_when_the_pool_cannot_take_it(tmp_path, repo, setup):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        if setup != "no-worker":
            rig.worker()
        if setup == "pool-off":
            rig.pool_cfg["enabled"] = False
        elif setup == "schedule-off":
            rig.cfg["schedule"] = False
        elif setup == "no-router":
            rig.window.pool_router = None
        first = await _sweep(rig)
        # Behind the held sweep, a targeted waiter: the queue reads as before.
        waiter, gid = await _queued_targeted(rig)
        await rig.sched.run_once()
        queue = rig.window.status()["queue"]
        waiter.cancel()
        return first, [q["grant_id"] for q in queue], [q.get("borrow") for q in queue], gid

    first, order, borrows, gid = asyncio.run(run())
    assert first["granted"] is True and first.get("borrowed") is None
    assert order == [gid] and borrows == [None]


# ---- sweep: worker first, the result back to the requester ------------------ #

def test_a_sweep_goes_to_a_free_worker_and_its_result_comes_back(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker(platform=WINDOWS)
        answer = await _sweep(rig)
        # Worker first: not granted here although the window is free.
        assert answer["granted"] is False and answer["borrowed"]["machine"] == "pool"
        gid = answer["grant_id"]
        await rig.sched.run_once()
        lease = await _claim(rig, rec)
        job = lease["job"]
        info = rig.info()
        assert job["kind"] == "sweep" and job["commit"] == info["head"]
        assert job["tree"] == info["tree"] and job["ref"] == "master"
        assert job["args"] == ["tests", "-q"] and job["workspace"] == "claunch"
        assert "require_platform" not in job or job["require_platform"] is None
        await rig.sched.run_once()
        assert _entry(rig, gid)["borrow"]["machine"] == "pool:w1"
        assert _result(rig, rec, lease)["accepted"]
        done = await rig.window.await_entry(gid, wait=1)
        return rig, done["remote"], gid

    rig, remote, gid = asyncio.run(run())
    assert remote["exit_code"] == 0 and remote["output"].startswith("2 passed")
    assert remote["machine"] == "pool:w1" and remote["worker"] == "w1"
    assert remote["platform"] == "windows-py3.12" and remote["junit"] == "<testsuite/>"
    assert remote["window_result"]["outcome"] == "passed"
    line = rig.window.history()["entries"][0]
    assert line["end"] == "borrowed" and line["borrowed_by"] == "pool:w1"
    assert rig.pool.pending_results() == [] and rig.sched.loans == {}


def test_the_requesters_receipt_names_the_worker_and_its_platform(tmp_path, repo):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "sweep_tool", Path(__file__).resolve().parents[1] / "tools" / "sweep.py")
    sweep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sweep)
    remote = PoolScheduler.remote_result(
        {"job_id": "g.1", "kind": "sweep", "args": ["tests"], "tree": "t"},
        {"outcome": "failed", "exit_code": 1, "platform": WINDOWS, "worker": "w1",
         "worker_id": "w-1", "output_tail": "1 failed\n", "duration": 2.0,
         "counts": {"failed": 1}})
    _, proc, _, _, window = sweep._remote_run(remote)
    assert proc.returncode == 1
    assert window["borrowed"]["machine"] == "pool:w1"
    assert window["borrowed"]["platform"] == "windows-py3.12"
    assert window["borrowed"]["worker"] == "w1"


def test_a_sweep_queued_before_a_worker_was_free_goes_at_the_next_pass(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        held = await rig.window.acquire("sweep", session=None, pid=os.getpid())
        task = asyncio.create_task(_sweep(rig))
        await asyncio.sleep(0.1)
        gid = rig.window.status()["queue"][0]["grant_id"]
        assert rig.window.status()["queue"][0].get("borrow") is None
        rec = rig.worker()
        await rig.sched.run_once()
        answer = await asyncio.wait_for(task, 5)
        assert answer["borrowed"]["machine"] == "pool"
        lease = await _claim(rig, rec)
        assert lease["job"]["origin"]["grant_id"] == gid
        rig.window.release(held["grant_id"])

    asyncio.run(run())


# ---- targeted: here first ----------------------------------------------------- #

def test_a_targeted_run_is_granted_here_even_with_a_free_worker(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        return await rig.window.acquire("targeted", session=None, pid=os.getpid(), wait=30,
                                        borrow=rig.info(("tests/test_ok.py",)))

    assert asyncio.run(run())["granted"] is True


def test_a_targeted_run_goes_to_the_pool_only_after_it_waited(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, targeted_after=120.0)
        rec = rig.worker()
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # held, no info
        waiter, gid = await _queued_targeted(rig)
        await rig.sched.run_once()
        assert _entry(rig, gid).get("borrow") is None
        rig.clock.offset = 121.0
        await rig.sched.run_once()
        assert _entry(rig, gid)["borrow"]["machine"] == "pool"
        lease = await _claim(rig, rec)
        assert lease["job"]["kind"] == "targeted"
        assert lease["job"]["args"] == ["tests/test_ok.py"]
        _result(rig, rec, lease, outcome="failed", code=1)
        answer = await asyncio.wait_for(waiter, 5)
        assert answer["borrowed"]
        done = await rig.window.await_entry(gid, wait=1)
        return done["remote"]

    remote = asyncio.run(run())
    assert remote["exit_code"] == 1 and remote["window_result"]["failed"] == 1


# ---- shard ------------------------------------------------------------------ #

def test_a_shard_carries_its_files_and_a_peer_borrow_still_refuses_it(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker()
        info = rig.info(("@shard-files", "-q"), files=["tests/test_ok.py"],
                        shard={"index": 1, "total": 4})
        # What a peer's borrow page would answer for the same request.
        assert "reads its arguments from a file" in window_borrow.vet_borrow(info)
        answer = await _sweep(rig, info)
        assert answer["borrowed"]["machine"] == "pool"
        await rig.sched.run_once()
        return (await _claim(rig, rec))["job"]

    job = asyncio.run(run())
    assert job["kind"] == "shard" and job["files"] == ["tests/test_ok.py"]
    assert job["shard"] == {"index": 1, "total": 4} and job["args"] == ["-q"]


def test_test_window_sends_shard_files_and_the_pool_opt_out(monkeypatch, repo):
    clone, _ = repo
    sent = {}

    def post(client, body, wait, started):
        sent.update(body)
        return {"granted": True, "grant_id": "g1", "advisory_n": 2}, client

    # Not the grant of the window run that started this pytest.
    for name in (test_window.WINDOW_MODE_ENV, test_window.WINDOW_GRANT_ENV,
                 test_window.WINDOW_CLASS_ENV, test_window.WINDOW_WORKERS_ENV,
                 test_window.WINDOW_BORROW_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda *a, **k: object())
    monkeypatch.setattr(test_window, "_post_acquire", post)
    monkeypatch.setenv(test_window.WINDOW_POOL_ENV, "0")
    try:
        test_window.acquire("sweep", wait=5, borrow_args=["@x", "-q"], borrow_cwd=str(clone),
                            borrow_files=["tests/test_ok.py"],
                            borrow_shard={"index": 0, "total": 4})
    except Exception:  # noqa: BLE001 -- only the request body is under test
        pass
    assert sent["borrow"]["files"] == ["tests/test_ok.py"]
    assert sent["borrow"]["shard"] == {"index": 0, "total": 4}
    assert sent["borrow"]["pool"] is False
    sent.clear()
    monkeypatch.delenv(test_window.WINDOW_POOL_ENV)
    try:
        test_window.acquire("sweep", wait=5, borrow_args=["tests"], borrow_cwd=str(clone))
    except Exception:  # noqa: BLE001
        pass
    assert "pool" not in sent["borrow"] and "files" not in sent["borrow"]


# ---- what may go, and the push at assignment -------------------------------- #

def test_a_dirty_tree_or_an_opted_out_run_is_not_lent(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        dirty = await _sweep(rig, rig.info(dirty=True))
        rig.window.release(dirty["grant_id"])
        opted = await _sweep(rig, rig.info(pool=False))
        return dirty, opted

    dirty, opted = asyncio.run(run())
    assert dirty["granted"] is True and opted["granted"] is True


def test_assignment_pushes_the_recorded_head_under_the_branch_name(tmp_path, repo):
    clone, bare = repo
    _git(clone, "switch", "-q", "-c", "s1-feature")
    recorded = _commit(clone, "tests/test_new.py", "def test_new():\n    pass\n")

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker()
        info = rig.info()
        # The session moves on after asking: the recorded head is pushed.
        _commit(clone, "tests/test_later.py", "def test_later():\n    pass\n")
        await _sweep(rig, info)
        await rig.sched.run_once()
        return (await _claim(rig, rec))["job"]

    job = asyncio.run(run())
    assert job["ref"] == "s1-feature" and job["commit"] == recorded
    assert _git(bare, "rev-parse", "refs/heads/s1-feature") == recorded


def _local_after_refusal(tmp_path, clone):
    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        answer = await _sweep(rig)
        assert answer["borrowed"]
        gid = answer["grant_id"]
        await rig.sched.run_once()
        back = await rig.window.await_entry(gid, wait=1)
        assert back["granted"] is True, back
        return rig, gid

    rig, gid = asyncio.run(run())
    assert rig.pool.list_leases()["jobs"] == []
    return rig, gid


def test_a_non_fast_forward_push_runs_the_request_here(tmp_path, repo):
    clone, bare = repo
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True, capture_output=True)
    _git(other, "switch", "-q", "-c", "s1-feature")
    _commit(other, "tests/test_theirs.py", "x = 1\n")
    _git(other, "push", "-q", "origin", "s1-feature")
    _git(clone, "switch", "-q", "-c", "s1-feature")
    _commit(clone, "tests/test_mine.py", "y = 1\n")
    seen = {}

    real_note = WindowManager.pool_note

    def note(self, gid, value):
        seen[gid] = value
        return real_note(self, gid, value)

    WindowManager.pool_note = note
    try:
        _, gid = _local_after_refusal(tmp_path, clone)
    finally:
        WindowManager.pool_note = real_note
    assert "push of s1-feature to origin refused" in seen[gid]["refused"]


def test_a_detached_head_on_no_remote_runs_here(tmp_path, repo):
    clone, _ = repo
    _commit(clone, "tests/test_d.py", "z = 1\n")
    _git(clone, "switch", "-q", "--detach", "HEAD")
    seen = {}
    real_note = WindowManager.pool_note
    WindowManager.pool_note = lambda self, gid, value: seen.setdefault(gid, value) and \
        real_note(self, gid, value)
    try:
        _, gid = _local_after_refusal(tmp_path, clone)
    finally:
        WindowManager.pool_note = real_note
    assert "HEAD is detached" in seen[gid]["refused"]


def test_a_protected_branch_is_never_pushed(tmp_path, repo):
    clone, bare = repo
    before = _git(bare, "rev-parse", "refs/heads/master")
    _commit(clone, "tests/test_m.py", "m = 1\n")
    _local_after_refusal(tmp_path, clone)
    assert _git(bare, "rev-parse", "refs/heads/master") == before



def _refusal_of(tmp_path, clone, info_edit=None, after_ask=None):
    seen = {}
    real_note = WindowManager.pool_note

    def note(self, gid, value):
        seen.setdefault(gid, value)
        return real_note(self, gid, value)

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        info = rig.info()
        if info_edit is not None:
            info_edit(info)
        if after_ask is not None:
            after_ask()
        answer = await _sweep(rig, info)
        await rig.sched.run_once()
        return rig, answer["grant_id"]

    WindowManager.pool_note = note
    try:
        rig, gid = asyncio.run(run())
    finally:
        WindowManager.pool_note = real_note
    return rig, seen.get(gid) or {}


def test_the_branch_is_recorded_when_the_request_is_made(tmp_path, repo):
    """claunch-i5bqz.10: the checkout moving to another branch while the
    request waits does not change the name the head is pushed under."""
    clone, bare = repo
    _git(clone, "switch", "-q", "-c", "s1-asked")
    recorded = _commit(clone, "tests/test_asked.py", "a = 1\n")

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker()
        info = rig.info()
        assert info["branch"] == "s1-asked"
        _git(clone, "switch", "-q", "-c", "s1-elsewhere")
        await _sweep(rig, info)
        await rig.sched.run_once()
        return (await _claim(rig, rec))["job"]

    job = asyncio.run(run())
    assert job["ref"] == "s1-asked" and job["commit"] == recorded
    assert _git(bare, "rev-parse", "refs/heads/s1-asked") == recorded
    assert subprocess.run(["git", "-C", str(bare), "rev-parse", "--verify", "-q",
                           "refs/heads/s1-elsewhere"], capture_output=True).returncode != 0


def test_a_recorded_branch_that_dropped_the_head_runs_here(tmp_path, repo):
    clone, bare = repo
    _git(clone, "switch", "-q", "-c", "s1-reset")
    base = _git(clone, "rev-parse", "HEAD")
    _commit(clone, "tests/test_gone.py", "g = 1\n")
    rig, note = _refusal_of(tmp_path, clone,
                            after_ask=lambda: _git(clone, "reset", "-q", "--hard", base))
    assert "s1-reset no longer contains it" in note.get("refused", ""), note
    assert rig.pool.list_leases()["jobs"] == []
    assert subprocess.run(["git", "-C", str(bare), "rev-parse", "--verify", "-q",
                           "refs/heads/s1-reset"], capture_output=True).returncode != 0


def test_a_request_from_a_detached_head_records_no_branch_and_runs_here(tmp_path, repo):
    clone, _ = repo
    _commit(clone, "tests/test_det.py", "d = 1\n")
    _git(clone, "switch", "-q", "--detach", "HEAD")
    recorded = {}
    _, note = _refusal_of(tmp_path, clone, info_edit=lambda info: recorded.update(info))
    assert recorded["branch"] is None
    assert "HEAD is detached" in note.get("refused", ""), note


def test_an_old_client_without_the_branch_field_reads_the_checkout(tmp_path, repo):
    """A request from a client before claunch-i5bqz.10 carries no ``branch``:
    the checkout's branch stands in, as before."""
    clone, bare = repo
    _git(clone, "switch", "-q", "-c", "s1-old")
    recorded = _commit(clone, "tests/test_old.py", "o = 1\n")

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker()
        info = rig.info()
        info.pop("branch")
        await _sweep(rig, info)
        await rig.sched.run_once()
        return (await _claim(rig, rec))["job"]

    job = asyncio.run(run())
    assert job["ref"] == "s1-old"
    assert _git(bare, "rev-parse", "refs/heads/s1-old") == recorded


# ---- giving back: the window queue's own place, and the attempt cap ---------- #

def test_a_silent_lease_returns_the_request_to_its_place_then_it_runs_here(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, max_attempts=2)
        rec = rig.worker(total=1)  # one at a time: each claim is the first request's
        held = await rig.window.acquire("sweep", session=None, pid=os.getpid())  # no info
        waiter, first = await _queued_targeted(rig)
        _, second = await _queued_targeted(rig, rig.info(("tests",)))
        rig.clock.offset = 500.0
        await rig.sched.run_once()
        assert _entry(rig, first)["borrow"]["machine"] == "pool"
        # One free lease: the second due request waits, lent in the same pass or not.
        assert _entry(rig, second).get("borrow") is None
        lease = await _claim(rig, rec)
        assert lease["job"]["job_id"] == f"{first}.1"
        rig.pool.clock = lambda: time.time() + 120.0
        rig.pool.reap()  # silent for longer than pool_lease_timeout
        queue = rig.window.status()["queue"]
        assert [q["grant_id"] for q in queue][:2] == [first, second]
        assert queue[0].get("borrow") is None
        assert queue[0]["pool"]["attempts"] == 1 and "expired" in queue[0]["pool"]["last"]
        assert queue[0]["borrows"][-1]["end"].startswith("released: pool: lease expired")
        rig.pool.clock = time.time
        rig.beat(rec, total=1)
        await rig.sched.run_once()
        jobs = {j["job_id"] for j in rig.pool.list_leases()["jobs"]}
        assert f"{first}.2" in jobs
        lease = await _claim(rig, rec)
        rig.pool.release(rec, lease["lease_id"], {"protocol": 1, "reason": "policy"})
        entry = _entry(rig, first)
        assert entry["pool"]["refused"] and entry.get("borrow") is None
        await rig.sched.run_once()
        assert _entry(rig, first).get("borrow") is None  # runs here from now on
        rig.window.release(held["grant_id"])
        answer = await asyncio.wait_for(waiter, 5)
        assert answer["granted"] is True

    asyncio.run(run())


def test_a_released_request_is_not_offered_to_the_worker_that_released_it(tmp_path, repo):
    """claunch-i5bqz.8: with one worker the request runs here instead."""
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, max_attempts=5)
        rec = rig.worker()
        gid = (await _sweep(rig))["grant_id"]
        await rig.sched.run_once()
        lease = await _claim(rig, rec)
        rig.pool.release(rec, lease["lease_id"], {"protocol": 1, "reason": "no sha"})
        await rig.sched.run_once()
        assert rig.pool.list_leases()["jobs"] == []  # no second job for w1
        assert await _claim(rig, rec) is None
        # Back at its place in a free window: granted here.
        [holder] = [h for h in rig.window.status()["holders"] if h["grant_id"] == gid]
        assert holder.get("borrow") is None

    asyncio.run(run())


def test_a_released_request_goes_to_another_worker(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, max_attempts=5)
        one = rig.worker("w1")
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # keeps it queued
        gid = (await _sweep(rig))["grant_id"]
        await rig.sched.run_once()
        lease = await _claim(rig, one)
        two = rig.worker("w2")
        rig.pool.release(one, lease["lease_id"], {"protocol": 1, "reason": "no sha"})
        await rig.sched.run_once()
        [job] = rig.pool.list_leases()["jobs"]
        assert job["job_id"] == f"{gid}.2" and job["exclude_workers"] == [one["worker_id"]]
        assert await _claim(rig, one) is None
        lease = await _claim(rig, two)
        assert lease["job"]["job_id"] == f"{gid}.2"
        assert "exclude_workers" not in lease["job"]  # not the worker's business

    asyncio.run(run())


def test_a_borrow_revoked_while_the_push_ran_is_not_offered(tmp_path, repo, monkeypatch):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # keeps it queued
        gid = (await _sweep(rig))["grant_id"]
        rig.window._borrow_timeout_src = lambda: 0.05
        monkeypatch.setattr(pool_scheduler, "PREPARE_BEAT", 100.0)

        def slow(info):
            time.sleep(0.3)  # longer than the window waits for a beat
            return {"ref": "master", "pushed": None}

        rig.sched.prepare = slow
        await rig.sched.run_once()
        assert rig.pool.list_leases()["jobs"] == [] and gid not in rig.sched.loans
        assert _entry(rig, gid).get("borrow") is None

    asyncio.run(run())


class StepClock:
    """``window``'s clock with settable offsets, so a test can move the wall
    clock and the elapsed-time clock independently."""

    wall = 0.0
    mono = 0.0

    def __getattr__(self, name):
        return getattr(time, name)

    def time(self):
        return time.time() + self.wall

    def monotonic(self):
        return time.monotonic() + self.mono


def test_a_long_push_keeps_its_borrow_alive(tmp_path, repo, monkeypatch):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        clock = StepClock()
        monkeypatch.setattr(window_mod, "time", clock)
        gid = (await _sweep(rig))["grant_id"]
        rig.window._borrow_timeout_src = lambda: 1.0
        monkeypatch.setattr(pool_scheduler, "PREPARE_BEAT", 0.01)

        def slow(info):
            # 1.2 s of borrow time pass, past the 1 s deadline: only the
            # scheduler's beats keep the borrow alive. The elapsed time is
            # injected, not slept for, and each step is 2 % of the deadline,
            # so a loaded machine would have to starve the loop for ~0.5 s
            # (50 missed beats) to expire it (claunch-trh9f.17.1).
            for _ in range(60):
                time.sleep(0.01)
                clock.mono += 0.02
            return {"ref": "master", "pushed": None}

        rig.sched.prepare = slow
        await rig.sched.run_once()
        assert [j["job_id"] for j in rig.pool.list_leases()["jobs"]] == [f"{gid}.1"]
        assert _entry(rig, gid)["borrow"]["machine"] == "pool"

    asyncio.run(run())


def test_a_wall_clock_step_does_not_end_a_beating_borrow(tmp_path, repo, monkeypatch):
    """claunch-trh9f.17.1: the borrow deadline must not run on the wall clock.

    This machine's wall clock steps back ~0.6 s every ~32 s and is corrected
    forward again (claunch-qf4vx.1). A forward correction of the clock used to
    expire a borrow whose borrower was beating on schedule, and the pool then
    dropped the loan without offering the job -- the sweep's failure.
    """
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        clock = StepClock()
        monkeypatch.setattr(window_mod, "time", clock)
        gid = (await _sweep(rig))["grant_id"]
        rig.window._borrow_timeout_src = lambda: 5.0
        token = rig.sched.loans[gid]["token"]
        assert rig.window.borrow_beat(gid, token, "pool:pushing") == "ok"
        clock.wall = 30.0  # a forward correction, far past the timeout
        return rig.window.borrow_beat(gid, token, "pool:pushing")

    assert asyncio.run(run()) == "ok"


@pytest.mark.parametrize("trace", ["before-a-reboot", "no-beat-at-all"])
def test_a_borrow_without_a_live_monotonic_beat_expires(tmp_path, repo, trace):
    """The ``mono < beat`` branch of the deadline, not the normal path.

    The monotonic clock restarts at boot, so a borrow persisted before a
    reboot carries a ``last_beat_mono`` that reads as the future; without
    that branch the elapsed time would be negative and the borrow would never
    expire. The same fallback covers a borrow with no beat trace at all (its
    beat reads as 0, so it has long lapsed).
    """
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        gid = (await _sweep(rig))["grant_id"]
        rig.window._borrow_timeout_src = lambda: 5.0
        token = rig.sched.loans[gid]["token"]
        borrow = rig.window._queued(gid)["borrow"]
        if trace == "before-a-reboot":
            borrow["last_beat_mono"] = time.monotonic() + 10 ** 6
            borrow["last_beat"] = time.time() - 100
        else:
            borrow.pop("last_beat_mono")
            borrow.pop("last_beat")
        # Every public window call reloads the state file under its lock, so
        # the edit has to be written back or the beat reads the old borrow.
        rig.window._save()
        return rig.window.borrow_beat(gid, token)

    assert asyncio.run(run()) != "ok"


def test_revoking_the_worker_gives_its_request_back(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker()
        await rig.window.acquire("sweep", session=None, pid=os.getpid())
        task = asyncio.create_task(_sweep(rig))
        await asyncio.sleep(0.1)
        await rig.sched.run_once()
        await task
        gid = rig.window.status()["queue"][0]["grant_id"]
        await _claim(rig, rec)
        rig.pool.revoke(rec["worker_id"])
        entry = _entry(rig, gid)
        assert entry.get("borrow") is None and "revoked" in entry["pool"]["last"]

    asyncio.run(run())


def test_a_job_no_worker_takes_goes_back_after_the_claim_timeout(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, claim_timeout=120.0)
        rig.worker()
        answer = await _sweep(rig)
        gid = answer["grant_id"]
        await rig.sched.run_once()
        assert [j["job_id"] for j in rig.pool.list_leases()["jobs"]] == [f"{gid}.1"]
        rig.clock.offset = 121.0
        await rig.sched.run_once()
        back = await rig.window.await_entry(gid, wait=1)
        assert back["granted"] is True
        assert rig.pool.jobs[f"{gid}.1"]["state"] == "withdrawn"

    asyncio.run(run())


def test_a_worker_that_could_not_prepare_gives_the_request_back(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker()
        await rig.window.acquire("sweep", session=None, pid=os.getpid())
        task = asyncio.create_task(_sweep(rig))
        await asyncio.sleep(0.1)
        await rig.sched.run_once()
        await task
        gid = rig.window.status()["queue"][0]["grant_id"]
        lease = await _claim(rig, rec)
        _result(rig, rec, lease, outcome="error", code=None, output_tail="tree mismatch")
        entry = _entry(rig, gid)
        assert entry.get("borrow") is None and "tree mismatch" in entry["pool"]["last"]
        assert rig.pool.pending_results() == []

    asyncio.run(run())


def test_a_cancelled_waiter_withdraws_its_job(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        answer = await _sweep(rig)
        gid = answer["grant_id"]
        await rig.sched.run_once()
        rig.window.cancel(gid)
        await rig.sched.run_once()
        return rig, gid

    rig, gid = asyncio.run(run())
    assert rig.pool.jobs[f"{gid}.1"]["state"] == "withdrawn" and rig.sched.loans == {}


# ---- restart: unacknowledged results ------------------------------------------- #

def test_a_result_missed_by_on_done_is_delivered_by_the_next_scheduler(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker()
        answer = await _sweep(rig)
        gid = answer["grant_id"]
        await rig.sched.run_once()
        lease = await _claim(rig, rec)
        rig.pool.on_done = None  # the daemon went down before the hook ran
        _result(rig, rec, lease)
        assert len(rig.pool.pending_results()) == 1
        rig.sched = rig.scheduler()  # a new process reads scheduler.json
        await rig.sched.run_once()
        done = await rig.window.await_entry(gid, wait=1)
        return rig, done

    rig, done = asyncio.run(run())
    assert done["remote"]["machine"] == "pool:w1"
    assert rig.pool.pending_results() == []


def test_a_job_the_scheduler_did_not_offer_is_left_alone(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker()
        rig.pool.offer({"job_id": "other-1", "kind": "sweep", "workspace": "claunch",
                        "commit": "c" * 40, "tree": "t" * 40, "args": ["-q"],
                        "origin": {"grant_id": "g1"}})
        lease = await _claim(rig, rec)
        _result(rig, rec, lease)
        await rig.sched.run_once()
        return rig

    rig = asyncio.run(run())
    assert [j["job_id"] for j in rig.pool.pending_results()] == ["other-1"]
    assert rig.pool.result_body("other-1")["outcome"] == "passed"


# ---- platform limit ------------------------------------------------------------ #

def test_pool_require_platform_narrows_the_workers(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, require_platform={"os": "windows"})
        rig.worker("lin", LINUX)
        first = await _sweep(rig)
        assert first["granted"] is True
        rig.window.release(first["grant_id"])
        win = rig.worker("win", WINDOWS)
        second = await _sweep(rig)
        assert second["borrowed"]
        await rig.sched.run_once()
        return (await _claim(rig, win))["job"]

    job = asyncio.run(run())
    assert job["require_platform"] == {"os": "windows"}


def test_a_worker_whose_policy_says_no_or_without_budget_takes_nothing(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker(eligible=False)
        a = await _sweep(rig)
        rig.window.release(a["grant_id"])
        rig.beat(rec, total=1, eligible=True)
        b = await _sweep(rig)  # lent: the one slot is now promised
        await rig.sched.run_once()
        c = await rig.window.acquire("sweep", session=None, pid=os.getpid(), wait=0,
                                     borrow=rig.info())
        return a, b, c

    a, b, c = asyncio.run(run())
    assert a["granted"] is True and b.get("borrowed") and c.get("borrowed") is None


# ---- per-platform baselines (claunch-i5bqz.5) -------------------------------- #

def _junit(failed=(), errors=(), passed=()) -> str:
    """A junit report as pytest (xunit2) writes it: classname is the dotted
    module path, then the classes."""
    def case(nodeid, child=""):
        path, _, rest = nodeid.partition("::")
        parts = rest.split("::")
        classname = ".".join([path[:-3].replace("/", "."), *parts[:-1]])
        return f'<testcase classname="{classname}" name="{parts[-1]}">{child}</testcase>'
    cases = [case(n, '<failure message="x"/>') for n in failed]
    cases += [case(n, '<error message="x"/>') for n in errors]
    cases += [case(n) for n in passed]
    return f'<testsuites><testsuite name="pytest">{"".join(cases)}</testsuite></testsuites>'


def _failing_result(rig, rec, lease, failed=(), errors=(), passed=("tests/test_ok.py::test_ok",),
                    platform=LINUX, code=1, outcome=None, output=None, junit=True, counts=None):
    n_bad = len(failed) + len(errors)
    outcome = outcome or ("failed" if n_bad else "passed")
    parts = [f"{len(failed)} failed" if failed else "", f"{len(passed)} passed",
             f"{len(errors)} errors" if errors else ""]
    summary = ", ".join(p for p in parts if p) + " in 1.0s"
    body = {"protocol": 1, "outcome": outcome, "exit_code": code, "platform": platform,
            "commit": lease["job"]["commit"], "tree": lease["job"]["tree"], "duration": 1.0,
            "counts": counts or {"passed": len(passed), "failed": len(failed),
                                 "errors": len(errors), "skipped": 0},
            "output_tail": output if output is not None else
            "".join(f"FAILED {n} - x\n" for n in failed) + summary + "\n",
            "junit": _junit(failed, errors, passed) if junit else None,
            "origin": lease["job"]["origin"]}
    return rig.pool.result(rec, lease["lease_id"], body)


def test_junit_testcases_become_pytest_node_ids():
    report = _junit(failed=["tests/test_a.py::TestX::test_one"], errors=["tests/sub/test_b.py::test_two"],
                    passed=["tests/test_a.py::test_three"])
    parsed = pool_baseline.parse_junit(report)
    assert parsed["failed"] == {"tests/test_a.py::TestX::test_one": "failure",
                                "tests/sub/test_b.py::test_two": "error"}
    assert parsed["passed"] == ["tests/test_a.py::test_three"]
    collection = '<testsuite><testcase classname="" name="tests.test_broken"><error/></testcase></testsuite>'
    assert pool_baseline.parse_junit(collection)["failed"] == {"tests/test_broken.py": "error"}
    assert pool_baseline.parse_junit("<not xml") is None and pool_baseline.parse_junit(None) is None


def test_xunit1_testcases_name_their_file():
    """``claunch worker`` runs ``junit_family=xunit1`` (worker_lease), which
    names each testcase's file. These rows are pytest 8's own xunit1 output for
    the node ids its FAILED/ERROR lines printed; the module path comes from
    ``file``, so a parameter id with a dot and a lower-case class keep their
    places."""
    rows = [("tests.sub.test_b", "test_two", "tests/sub/test_b.py", "<error/>"),
            ("tests.sub.test_b", "test_p[a.b]", "tests/sub/test_b.py", "<failure/>"),
            ("tests.sub.test_b", "test_p[c]", "tests/sub/test_b.py", ""),
            ("tests.test_a.TestX", "test_one", "tests/test_a.py", "<failure/>"),
            ("tests.test_a.lower_case", "test_q", "tests/test_a.py", "<failure/>"),
            ("tests.test_a", "test_three", "tests/test_a.py", ""),
            ("", "tests.test_broken", "tests/test_broken.py", "<error/>")]
    report = "<testsuites><testsuite>" + "".join(
        f'<testcase classname="{c}" name="{n}" file="{f}">{k}</testcase>' for c, n, f, k in rows
    ) + "</testsuite></testsuites>"
    parsed = pool_baseline.parse_junit(report)
    assert parsed["failed"] == {"tests/sub/test_b.py::test_two": "error",
                                "tests/sub/test_b.py::test_p[a.b]": "failure",
                                "tests/test_a.py::TestX::test_one": "failure",
                                "tests/test_a.py::lower_case::test_q": "failure",
                                "tests/test_broken.py": "error"}
    assert parsed["passed"] == ["tests/sub/test_b.py::test_p[c]", "tests/test_a.py::test_three"]


def test_the_first_sweep_of_a_new_platform_asks_for_its_baseline(tmp_path, repo):
    """No baseline: the sweep runs here, and the platform's baseline is
    offered at the remote's default branch, pinned to that platform."""
    clone, _ = repo
    tip = _git(clone, "rev-parse", "refs/remotes/origin/master")
    _git(clone, "switch", "-q", "-c", "s1-work")
    _commit(clone, "tests/test_w.py", "w = 1\n")

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker(platform=LINUX, baseline=False)
        answer = await _sweep(rig, rig.info(("tests", "-q", "-m", "not browser")))
        # Before its baseline the platform takes no job: the sweep runs here.
        assert answer["granted"] is True and not answer.get("borrowed")
        await rig.sched.run_once()
        doc = rig.sched.baselines.get("claunch", "linux-wsl-py3.12")
        lease = await _claim(rig, rec)
        return rig, doc, lease["job"]

    rig, doc, job = asyncio.run(run())
    assert doc["run"]["state"] == "running" and doc["ready"] is None
    assert doc["run"]["branch"] == "master" and doc["run"]["commit"] == tip
    assert job["job_id"] == doc["run"]["job_id"] and job["commit"] == tip and job["ref"] == "master"
    assert job["args"] == ["tests", "-q", "-m", "not browser"]
    assert job["require_platform"] == {"os": "linux", "wsl": True, "python": "3.12.4"}
    assert job["origin"]["by"] == pool_baseline.ORIGIN_BY
    assert rig.sched.baselines.path("claunch", "linux-wsl-py3.12").parent.parent == \
        tmp_path / "pool" / "baselines"


def test_a_shard_asks_for_a_baseline_of_the_whole_suite():
    info = {"pytest_args": ["@/scratch/shard-0.txt", "-q", "-m", "not browser"],
            "files": ["tests/test_a.py"]}
    assert PoolScheduler.baseline_args(info) == ["-q", "-m", "not browser"]


def test_a_baseline_result_becomes_the_known_failure_list_and_opens_the_platform(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker(platform=LINUX, baseline=False)
        await _sweep(rig)
        await rig.sched.run_once()
        # Waiting for its baseline, the platform takes no sweep (and the
        # queued baseline job holds its one lease).
        assert rig.sched.capacity("claunch") <= 0
        assert not rig.sched._baseline_ready("claunch", rec)
        lease = await _claim(rig, rec)
        _failing_result(rig, rec, lease, failed=["tests/test_ok.py::test_unix"],
                        errors=["tests/test_ok.py::test_tmp"])
        await rig.sched.run_once()
        doc = rig.sched.baselines.get("claunch", "linux-wsl-py3.12")
        answer = await _sweep(rig)
        return rig, doc, answer

    rig, doc, answer = asyncio.run(run())
    assert doc["run"] is None and doc["ready"]["failures"] == {
        "tests/test_ok.py::test_unix": "failure", "tests/test_ok.py::test_tmp": "error"}
    assert doc["ready"]["worker"] == "w1" and doc["history"][-1]["state"] == "ready"
    assert rig.pool.pending_results() == []
    # Ready: the next sweep is lent to it.
    assert answer["borrowed"]["machine"] == "pool"


async def _lent_sweep(rig, rec):
    answer = await _sweep(rig)
    assert answer["borrowed"], answer
    await rig.sched.run_once()
    return answer["grant_id"], await _claim(rig, rec)


def test_known_failures_are_taken_out_of_the_verdict(tmp_path, repo):
    clone, _ = repo
    known = ["tests/test_ok.py::test_unix", "tests/test_ok.py::test_tmp"]

    async def run():
        rig = Rig(tmp_path, clone)
        rig.seed_baseline(LINUX, {known[0]: "failure", known[1]: "error"})
        rec = rig.worker(platform=LINUX)
        gid, lease = await _lent_sweep(rig, rec)
        _failing_result(rig, rec, lease, failed=[known[0]], errors=[known[1]])
        await rig.sched.run_once()
        return (await rig.window.await_entry(gid, wait=1))["remote"]

    remote = asyncio.run(run())
    assert remote["exit_code"] == 0 and remote["window_result"]["outcome"] == "passed"
    base = remote["pool"]["baseline"]
    assert base["excluded"] == sorted(known) and base["counted"] == [] and base["skipped"] is None
    assert base["all_failures"] == sorted(known) and base["raw_exit_code"] == 1
    assert base["key"] == "claunch/linux-wsl-py3.12" and base["commit"] == "c" * 40
    # The output still names every failure.
    assert "FAILED tests/test_ok.py::test_unix" in remote["output"]


def test_a_failure_not_on_the_list_is_counted(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.seed_baseline(LINUX, {"tests/test_ok.py::test_unix": "failure"})
        rec = rig.worker(platform=LINUX)
        gid, lease = await _lent_sweep(rig, rec)
        _failing_result(rig, rec, lease,
                        failed=["tests/test_ok.py::test_unix", "tests/test_ok.py::test_new"])
        await rig.sched.run_once()
        return (await rig.window.await_entry(gid, wait=1))["remote"]

    remote = asyncio.run(run())
    assert remote["exit_code"] == 1 and remote["window_result"]["outcome"] == "failed"
    assert remote["pool"]["baseline"]["excluded"] == ["tests/test_ok.py::test_unix"]
    assert remote["pool"]["baseline"]["counted"] == ["tests/test_ok.py::test_new"]


@pytest.mark.parametrize("case, why", [
    ({"code": 2, "outcome": "failed"}, "exit 2"),
    ({"code": 1, "outcome": "timeout"}, "not a test failure"),
    ({"junit": False}, "no junit report"),
    ({"counts": {"passed": 1, "failed": 2, "errors": 0}}, "the worker counted 2"),
    ({"output": "truncated, no summary line\n"}, "the output's summary None"),
])
def test_no_exclusion_unless_every_count_agrees(tmp_path, repo, case, why):
    clone, _ = repo
    known = "tests/test_ok.py::test_unix"

    async def run():
        rig = Rig(tmp_path, clone)
        rig.seed_baseline(LINUX, {known: "failure"})
        rec = rig.worker(platform=LINUX)
        gid, lease = await _lent_sweep(rig, rec)
        _failing_result(rig, rec, lease, failed=[known], **case)
        await rig.sched.run_once()
        return (await rig.window.await_entry(gid, wait=1))["remote"]

    remote = asyncio.run(run())
    assert remote["exit_code"] == case.get("code", 1)
    assert remote["pool"]["baseline"]["excluded"] == []
    assert why in remote["pool"]["baseline"]["skipped"]


@pytest.mark.parametrize("judged", [True, False], ids=["gate-run", "hand-run"])
def test_a_targeted_run_is_judged_only_when_its_requester_files_the_exclusions(
    tmp_path, repo, judged
):
    """claunch-i5bqz.9 (user decision d-targeted-gate): a gate run
    (``info.judge``, which ``tools/changed_tests.py`` sets) has its platform's
    known failures taken out; a hand-run pytest has no receipt to name them
    in, so it ends as the borrowed pytest's own exit with every failure."""
    clone, _ = repo
    known = "tests/test_ok.py::test_unix"

    async def run():
        rig = Rig(tmp_path, clone, targeted_after=120.0)
        rig.seed_baseline(LINUX, {known: "failure"})
        rec = rig.worker(platform=LINUX)
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # held, no info
        info = rig.info(("tests/test_ok.py",))
        if judged:
            info["judge"] = True
        waiter, gid = await _queued_targeted(rig, info)
        rig.clock.offset = 121.0
        await rig.sched.run_once()
        lease = await _claim(rig, rec)
        assert lease["job"]["kind"] == "targeted"
        assert bool(lease["job"]["origin"].get("judge")) is judged
        _failing_result(rig, rec, lease, failed=[known])
        await asyncio.wait_for(waiter, 5)
        return (await rig.window.await_entry(gid, wait=1))["remote"]

    remote = asyncio.run(run())
    assert remote["pool"]["kind"] == "targeted"
    if judged:
        assert remote["exit_code"] == 0
        assert remote["pool"]["baseline"]["excluded"] == [known]
        assert remote["pool"]["baseline"]["skipped"] is None
    else:
        assert remote["exit_code"] == 1
        assert remote["pool"]["baseline"]["skipped"] == "a targeted run keeps every failure"


def test_a_listed_test_that_passes_is_marked_now_passing(tmp_path, repo):
    clone, _ = repo
    known = "tests/test_ok.py::test_ok"

    async def run():
        rig = Rig(tmp_path, clone)
        rig.seed_baseline(LINUX, {known: "failure", "tests/test_ok.py::test_unix": "failure"})
        rec = rig.worker(platform=LINUX)
        gid, lease = await _lent_sweep(rig, rec)
        _failing_result(rig, rec, lease, failed=["tests/test_ok.py::test_unix"], passed=[known])
        await rig.sched.run_once()
        return rig, lease["job"]["commit"]

    rig, commit = asyncio.run(run())
    ready = rig.sched.baselines.ready("claunch", "linux-wsl-py3.12")
    assert ready["now_passing"] == {known: {"commit": commit, "at": ready["now_passing"][known]["at"],
                                            "worker": "w1"}}
    # It stays on the list until a person runs the baseline again.
    assert known in ready["failures"]


def test_a_baseline_that_cannot_run_is_retried_then_failed(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, max_attempts=2)
        rec = rig.worker(platform=LINUX, baseline=False)
        await _sweep(rig)
        await rig.sched.run_once()
        for _ in range(2):
            lease = await _claim(rig, rec)
            assert lease is not None and lease["job"]["origin"]["by"] == pool_baseline.ORIGIN_BY
            _failing_result(rig, rec, lease, code=2, outcome="failed",
                            failed=["tests/test_ok.py::test_x"], output="Interrupted\n")
            await rig.sched.run_once()
        return rig

    rig = asyncio.run(run())
    doc = rig.sched.baselines.get("claunch", "linux-wsl-py3.12")
    assert doc["ready"] is None and doc["run"]["state"] == "failed"
    assert "exit 2" in doc["run"]["reason"] and doc["run"]["attempts"] == 2
    # No new run starts by itself: a person asks for it.
    assert rig.sched.capacity("claunch") == 0
    assert rig.pool.list_leases()["jobs"] == [] or all(
        j["state"] != "queued" for j in rig.pool.list_leases()["jobs"])


def test_the_default_branch_follows_the_remote_head_then_the_protected_list(tmp_path, repo):
    clone, _ = repo
    rig = Rig(tmp_path, clone)
    tip = _git(clone, "rev-parse", "refs/remotes/origin/master")
    _git(clone, "remote", "set-head", "origin", "master")
    assert rig.sched.default_branch(rig.top) == ("master", tip)
    _git(clone, "remote", "set-head", "origin", "-d")
    assert rig.sched.default_branch(rig.top) == ("master", tip)
    rig.cfg["push_protected"] = ["trunk"]
    assert rig.sched.default_branch(rig.top) == (None, None)


def test_a_person_runs_a_baseline_again_and_the_old_list_stays_in_use(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.seed_baseline(LINUX, {"tests/test_ok.py::test_unix": "failure"})
        rec = rig.worker(platform=LINUX)
        doc = rig.sched.request_baseline("claunch", "linux-wsl-py3.12", by="user:cli")
        assert rig.sched.request_baseline("claunch", "linux-wsl-py3.12", by="user:cli") is None
        with pytest.raises(KeyError):
            rig.sched.request_baseline("claunch", "darwin-py3.11", by="user:cli")
        await rig.sched.run_once()
        # The old list is in use while the new run waits: the platform
        # stays open, and the jobs offered do not exclude its worker.
        assert rig.sched._baseline_ready("claunch", rec)
        entry = {"grant_id": "g-x", "borrow_info": rig.info()}
        assert "exclude_workers" not in rig.sched.job_for(entry, 1, "master")
        lease = await _claim(rig, rec)
        assert lease["job"]["origin"]["by"] == pool_baseline.ORIGIN_BY
        view = pool_baseline.view(rig.sched.baselines.get("claunch", "linux-wsl-py3.12"))
        _failing_result(rig, rec, lease)
        await rig.sched.run_once()
        return rig, doc, view

    rig, doc, view = asyncio.run(run())
    assert doc["run"]["state"] == "requested" and doc["run"]["args"] == ["tests"]
    assert view["state"] == "ready" and view["rerun"]["state"] == "running"
    assert view["failures"] == [{"nodeid": "tests/test_ok.py::test_unix", "kind": "failure"}]
    ready = rig.sched.baselines.ready("claunch", "linux-wsl-py3.12")
    assert ready["failures"] == {} and ready["by"] == "user:cli"


def test_http_baselines_list_and_rerun_refuses_a_session(tmp_path, repo):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import actors
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    clone, _ = repo

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        rig = Rig(tmp_path, clone)
        rig.seed_baseline(LINUX, {"tests/test_ok.py::test_unix": "failure"})
        app["pool_scheduler"] = rig.sched
        client = TestClient(TestServer(app))
        await client.start_server()
        person = {"Authorization": "Bearer secret"}
        agent = {**person, actors.HEADER: "agent:s1"}
        try:
            listed = await (await client.get("/api/pool/baselines", headers=person)).json()
            url = "/api/pool/baselines/claunch/linux-wsl-py3.12/rerun"
            refused = await client.post(url, headers=agent)
            refused_body = await refused.json()
            ok = await client.post(url, headers=person)
            ok_body = await ok.json()
            again = await client.post(url, headers=person)
            unknown = await client.post("/api/pool/baselines/claunch/darwin-py3.11/rerun",
                                        headers=person)
            return (listed, refused.status, refused_body, ok.status, ok_body,
                    again.status, (await again.json())["code"],
                    unknown.status, (await unknown.json())["code"])
        finally:
            await client.close()
            await manager.shutdown_all()

    (listed, refused, refused_body, ok, ok_body, again, again_code,
     unknown, unknown_code) = asyncio.run(run())
    [item] = listed["baselines"]
    assert item["workspace"] == "claunch" and item["platform"] == "linux-wsl-py3.12"
    assert item["state"] == "ready" and item["failures"][0]["nodeid"] == "tests/test_ok.py::test_unix"
    assert item["rerun"] is None and "behind" in item
    assert refused == 403 and refused_body["code"] == "agent_refused"
    assert ok == 202 and ok_body["baseline"]["rerun"]["state"] == "requested"
    assert again == 409 and again_code == "already_running"
    assert unknown == 404 and unknown_code == "unknown_baseline"


def test_a_worker_of_a_platform_without_a_baseline_takes_no_sweep(tmp_path, repo):
    """d-pre: next to a worker that may take it, the job offered excludes
    the worker whose platform's baseline is not ready."""
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        ready = rig.worker("w1", platform=LINUX)
        fresh = rig.worker("w2", platform=WINDOWS, baseline=False)
        gid, lease = await _lent_sweep(rig, ready)
        return rig, fresh, lease["job"]

    rig, fresh, job = asyncio.run(run())
    assert job["origin"]["by"] == pool_scheduler.ORIGIN_BY
    assert rig.pool.jobs[job["job_id"]]["exclude_workers"] == [fresh["worker_id"]]
    # Its baseline was asked for by that sweep, for exactly that platform:
    # a non-WSL key says wsl false, so no WSL worker takes it.
    run = rig.sched.baselines.get("claunch", "windows-py3.12")["run"]
    assert run["state"] == "running"
    baseline_job = rig.pool.jobs[run["job_id"]]
    assert baseline_job["require_platform"] == {"os": "windows", "wsl": False, "python": "3.12.4"}
    assert not worker_pool.platform_matches(dict(WINDOWS, wsl=True), baseline_job["require_platform"])



def test_a_baseline_outlives_the_worktree_that_asked_for_it(tmp_path, repo):
    """R1: the request that asks for a baseline comes from a session's
    worktree, removed when the session ends. Its rerun and its ``behind``
    read the workspace's registered checkout."""
    clone, _ = repo
    tip = _git(clone, "rev-parse", "refs/remotes/origin/master")
    tree = tmp_path / "wt"
    _git(clone, "worktree", "add", "-q", "-b", "s1-wt", str(tree))

    async def run():
        rig = Rig(tmp_path, clone)
        rig.tops = (str(tree.resolve()),)
        rig.registered = rig.top
        rec = rig.worker(platform=LINUX, baseline=False)
        await _sweep(rig, test_window.borrow_info(["tests", "-q"], cwd=str(tree)))
        await rig.sched.run_once()
        lease = await _claim(rig, rec)
        _failing_result(rig, rec, lease)
        await rig.sched.run_once()
        doc = rig.sched.baselines.get("claunch", "linux-wsl-py3.12")
        assert doc["toplevel"] == str(tree.resolve()) and doc["ready"] is not None
        _git(clone, "worktree", "remove", "--force", str(tree))
        assert not tree.exists()
        behind = rig.sched.behind(doc)
        rig.sched.request_baseline("claunch", "linux-wsl-py3.12", by="user:cli")
        await rig.sched.run_once()
        again = rig.sched.baselines.get("claunch", "linux-wsl-py3.12")
        # Neither the registered checkout nor the worktree: failed, and says so.
        rig.registered = None
        rig.sched.baselines.update_run("claunch", "linux-wsl-py3.12", state="requested",
                                       job_id=None)
        await rig.sched.run_once()
        lost = rig.sched.baselines.get("claunch", "linux-wsl-py3.12")
        return behind, again, lost

    behind, again, lost = asyncio.run(run())
    assert behind == {"tip": tip, "commits": 0, "seconds": behind["seconds"]}
    assert again["run"]["state"] == "running" and again["run"]["commit"] == tip
    assert lost["run"]["state"] == "failed" and "no checkout of claunch" in lost["run"]["reason"]
    # The ready list stays in use through a failed rerun.
    assert lost["ready"] is not None


# ---- delayed sweep checkouts and targeted demand (claunch-i5bqz.18) ----------- #

def _delayed_checkout(tmp_path, clone):
    """A checkout the way the delayed-sweep runner makes one: a detached
    worktree of the repository outside its registered path, with the local
    ``delayed-sweep/<owner>/<sha>`` ref at HEAD."""
    _git(clone, "switch", "-q", "-c", "s1-work")
    head = _commit(clone, "tests/test_ds.py", "def test_ds():\n    pass\n")
    ref = f"delayed-sweep/s1/{head}"
    _git(clone, "branch", ref, head)
    top = tmp_path / "scratch" / "delayed-sweep-x" / "1" / "checkout"
    _git(clone, "worktree", "add", "-q", "--detach", str(top), head)
    return top.resolve(), head, ref


def test_a_delayed_sweep_of_a_landed_commit_goes_to_the_pool_under_the_remote_branch(
        tmp_path, repo):
    """The commit is on the remote already (a landed master tip) but this
    clone's remote-tracking ref is stale: one fetch finds it, nothing is pushed."""
    clone, bare = repo
    top, head, ref = _delayed_checkout(tmp_path, clone)
    other = tmp_path / "lander"
    subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True, capture_output=True)
    _git(other, "fetch", "-q", str(clone), "s1-work")
    _git(other, "push", "-q", "origin", "FETCH_HEAD:refs/heads/landed")
    assert _git(clone, "branch", "-r", "--contains", head) == ""

    async def run():
        rig = Rig(tmp_path, clone)
        rig.tops = (str(top),)
        rec = rig.worker()
        info = test_window.borrow_info(["tests", "-q"], cwd=str(top))
        assert info["branch"] is None and info["toplevel"] == str(top)
        answer = await _sweep(rig, info)
        assert answer["borrowed"]
        await rig.sched.run_once()
        return (await _claim(rig, rec))["job"]

    job = asyncio.run(run())
    assert job["ref"] == "landed" and job["commit"] == head
    assert subprocess.run(["git", "-C", str(bare), "for-each-ref", "refs/heads/delayed-sweep"],
                          capture_output=True, text=True).stdout == ""


def test_a_stuck_attribution_git_call_is_a_short_cached_miss(tmp_path, monkeypatch):
    calls = []

    def hung(top, *args, timeout=None, env=None):
        calls.append(timeout)
        raise subprocess.TimeoutExpired("git", timeout)

    monkeypatch.setattr(workspaces, "owning", lambda path, doc=None: None)
    monkeypatch.setattr(pool_scheduler, "_OWNER_CACHE", {})
    monkeypatch.setattr(pool_scheduler, "_git", hung)
    assert pool_scheduler._workspace_of(str(tmp_path)) is None
    assert pool_scheduler._workspace_of(str(tmp_path)) is None
    assert calls == [pool_scheduler._OWNER_GIT_TIMEOUT]  # asked once; the miss is cached
    assert pool_scheduler._OWNER_GIT_TIMEOUT <= 10


def test_a_detached_request_runs_under_the_default_branch_not_an_arbitrary_work_branch(
        tmp_path, repo):
    """Every remote branch that went on from the commit contains it; the first
    by name is a work branch that can be deleted, so master stands first."""
    clone, bare = repo
    top, head, _ = _delayed_checkout(tmp_path, clone)
    for name in ("aaa-work", "master"):
        _git(clone, "push", "-q", "origin", f"{head}:refs/heads/{name}")
    _git(clone, "fetch", "-q", "origin")

    async def run():
        rig = Rig(tmp_path, clone)
        rig.tops = (str(top),)
        rec = rig.worker()
        info = test_window.borrow_info(["tests", "-q"], cwd=str(top))
        await _sweep(rig, info)
        await rig.sched.run_once()
        return (await _claim(rig, rec))["job"]

    assert asyncio.run(run())["ref"] == "master"


def test_the_real_delayed_sweep_arguments_pass_every_eligibility_condition(tmp_path, repo):
    """The borrow_info a delayed sweep sends is built from tools/sweep.py's own
    command (``--basetemp``, ``--deselect``, ``-n``), as a whole run and as a
    shard's ``@file`` word: both reach a worker from the scratch checkout."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "sweep_for_pool", Path(__file__).resolve().parent.parent / "tools" / "sweep.py")
    sweep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sweep)
    clone, _ = repo
    top, head, _ = _delayed_checkout(tmp_path, clone)
    _git(clone, "push", "-q", "origin", f"{head}:refs/heads/master")
    _git(clone, "fetch", "-q", "origin")
    words = sweep.borrow_args(sweep.default_command("s1"), test_window.pytest_args_of)

    async def run(args, files):
        rig = Rig(tmp_path, clone)
        rig.tops = (str(top),)
        rec = rig.worker()
        info = test_window.borrow_info(args, cwd=str(top))
        if files is not None:
            info["files"] = list(files)
        assert rig.sched.ineligible({"borrow_info": info, "instance": "", "grant_id": "g"}) is None
        await _sweep(rig, info)
        await rig.sched.run_once()
        return (await _claim(rig, rec))["job"]

    whole = asyncio.run(run(words, None))
    shard = asyncio.run(run([sweep.SHARD_FILES_WORD if w == "tests" else w for w in words],
                            ["tests/test_ds.py"]))
    assert whole["commit"] == head and shard["commit"] == head


def test_a_delayed_sweep_commit_on_no_remote_branch_runs_here_and_pushes_nothing(tmp_path, repo):
    clone, bare = repo
    top, head, ref = _delayed_checkout(tmp_path, clone)
    seen = {}
    real_note = WindowManager.pool_note
    WindowManager.pool_note = lambda self, gid, value: seen.setdefault(gid, value) and \
        real_note(self, gid, value)
    try:
        async def run():
            rig = Rig(tmp_path, clone)
            rig.tops = (str(top),)
            rig.worker()
            info = test_window.borrow_info(["tests", "-q"], cwd=str(top))
            answer = await _sweep(rig, info)
            gid = answer["grant_id"]
            await rig.sched.run_once()
            back = await rig.window.await_entry(gid, wait=1)
            assert back["granted"] is True
            return gid

        gid = asyncio.run(run())
    finally:
        WindowManager.pool_note = real_note
    assert "detached" in seen[gid]["refused"]
    heads = subprocess.run(["git", "-C", str(bare), "for-each-ref", "refs/heads/"],
                           capture_output=True, text=True).stdout
    assert heads.count("\n") == 1  # master only


def test_a_checkout_outside_the_workspace_path_is_attributed_by_its_git_common_dir(
        tmp_path, repo, monkeypatch):
    clone, _ = repo
    top, _, _ = _delayed_checkout(tmp_path, clone)
    registered = {str(clone.resolve()): workspaces.Workspace(name="claunch", path=str(clone))}
    monkeypatch.setattr(workspaces, "owning", lambda path, doc=None: registered.get(str(path)))
    monkeypatch.setattr(pool_scheduler, "_OWNER_CACHE", {})
    assert pool_scheduler._workspace_of(str(clone.resolve())) == "claunch"
    assert pool_scheduler._workspace_of(str(top)) == "claunch"
    stranger = tmp_path / "stranger"
    stranger.mkdir()
    subprocess.run(["git", "init", "-q", str(stranger)], check=True)
    assert pool_scheduler._workspace_of(str(stranger.resolve())) is None


def test_a_targeted_run_that_waited_asks_for_the_whole_suite_baseline(tmp_path, repo):
    clone, _ = repo
    tip = _git(clone, "rev-parse", "refs/remotes/origin/master")

    async def run():
        rig = Rig(tmp_path, clone, targeted_after=120.0)
        rec = rig.worker(platform=LINUX, baseline=False)
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # held, no info
        waiter, gid = await _queued_targeted(rig)
        await rig.sched.run_once()
        # Not yet waited long enough: no demand.
        assert rig.sched.baselines.get("claunch", "linux-wsl-py3.12") is None
        rig.clock.offset = 121.0
        await rig.sched.run_once()
        doc = rig.sched.baselines.get("claunch", "linux-wsl-py3.12")
        lease = await _claim(rig, rec)
        waiter.cancel()
        return doc, lease["job"]

    doc, job = asyncio.run(run())
    assert doc["run"]["state"] == "running" and doc["run"]["commit"] == tip
    # The targeted run selects tests/test_ok.py; the baseline is the suite.
    assert job["args"] == ["-q", "-m", "not browser"]
    assert job["origin"]["by"] == pool_baseline.ORIGIN_BY


def test_a_waiting_request_carries_the_pools_reason_for_staying_here(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, targeted_after=120.0)
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # held, no info
        waiter, gid = await _queued_targeted(rig)
        await rig.sched.run_once()
        reasons = [(_entry(rig, gid).get("pool") or {}).get("why")]
        rig.worker(platform=LINUX, baseline=False)
        rig.clock.offset = 121.0
        await rig.sched.run_once()
        reasons.append((_entry(rig, gid).get("pool") or {}).get("why"))
        waiter.cancel()
        return reasons

    reasons = asyncio.run(run())
    assert "runs here first" in reasons[0]
    assert reasons[1] == "waiting for the baseline of linux-wsl-py3.12"
