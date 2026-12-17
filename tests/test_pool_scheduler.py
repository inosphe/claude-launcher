"""The test worker pool's scheduler (claunch-i5bqz.4, daemon/pool_scheduler.py,
docs/test-worker-pool.md section 10).

A window (``WindowManager``) and a registry (``WorkerPool``) in this test's
temporary directory, a fake worker client driving the registry's own
methods, and a local bare repository as the remote: nothing reaches a real
daemon, a real worker process (claunch-i5bqz.2) or a real remote.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Optional

import pytest

from claude_launcher import pool_ref, test_window, workspaces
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
        #: the dispatch order puts each worker this rig registers before local,
        #: so a request goes to a worker whenever one has room (the order
        #: before claunch-i5bqz.24 for a sweep); False leaves the order empty:
        #: local first, then the workers in registration order
        self.workers_first = True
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
        self.pool.on_stop = sched.on_stop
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

    def worker(self, name="w1", platform=LINUX, *, total=1, eligible=True, baseline=True,
               widths=None):
        wid = self.pool.register({"protocol": 1, "name": name, "platform": dict(platform),
                                  "version": "0.1", "workspaces": ["claunch"],
                                  "enroll_secret": SECRET})["worker_id"]
        self.pool.approve(wid)
        token = self.pool.register_status({"protocol": 1, "worker_id": wid,
                                           "enroll_secret": SECRET})["token"]
        rec = self.pool.authenticate(f"Bearer {token}")
        if self.workers_first:
            self.cfg["dispatch_order"] = [*self.cfg["dispatch_order"][:-1], wid, "local"] \
                if self.cfg.get("dispatch_order") else [wid, "local"]
        self.beat(rec, total=total, eligible=eligible, widths=widths)
        if baseline and self.sched.baselines.ready("claunch", worker_pool.platform_key(platform)) is None:
            self.seed_baseline(platform)
        return rec

    def beat(self, rec, *, total=1, eligible=True, widths=None):
        self.pool.heartbeat(rec, {"protocol": 1, "budget": {"total": total, **(widths or {})},
                                  "policy_state": {"mode": "dedicated", "eligible": eligible,
                                                   "reasons": []}})

    def info(self, args=("tests", "-q"), **over) -> dict:
        info = test_window.borrow_info(list(args), cwd=self.top)
        # What the client reports with a request (claunch-i5bqz.19).
        info["ref"] = pool_ref.make(self.top, pool_ref.new_token())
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
        if setup != "no-router":  # without a router no scheduler runs at all
            await rig.sched.run_once()
        queue = rig.window.status()["queue"]
        waiter.cancel()
        return first, [q["grant_id"] for q in queue], [q.get("borrow") for q in queue], gid

    first, order, borrows, gid = asyncio.run(run())
    assert first["granted"] is True and first.get("borrowed") is None
    assert order == [gid] and borrows == [None]


# ---- sweep: worker first, the result back to the requester ------------------ #

def test_a_sweep_goes_to_a_free_worker_and_its_result_comes_back(tmp_path, repo):
    clone, bare = repo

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
        assert job["kind"] == "sweep" and job["commit"] == info["ref"]["commit"]
        assert job["tree"] == info["ref"]["tree"]
        # Pushed under the job's own pool ref, no branch of the user's.
        assert job["ref"] == f"refs/claunch/pool/{job['job_id']}"
        assert _git(bare, "rev-parse", job["ref"]) == job["commit"]
        assert _git(bare, "for-each-ref", "--format=%(refname)", "refs/heads/") == "refs/heads/master"
        assert job["args"] == ["tests", "-q"] and job["workspace"] == "claunch"
        assert "require_platform" not in job or job["require_platform"] is None
        await rig.sched.run_once()
        assert _entry(rig, gid)["borrow"]["machine"] == "pool:w1"
        assert _result(rig, rec, lease)["accepted"]
        done = await rig.window.await_entry(gid, wait=1)
        return rig, done["remote"], gid

    rig, remote, gid = asyncio.run(run())
    asyncio.run(rig.sched._collect())
    # The job ended: its pool ref is gone from the remote.
    assert _git(bare, "for-each-ref", "refs/claunch/pool/") == ""
    assert remote["pool"]["ref"]["snapshot"] is False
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


def test_a_failed_only_report_leaves_the_sweep_skips_unknown(tmp_path, repo):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "sweep_tool", Path(__file__).resolve().parents[1] / "tools" / "sweep.py")
    sweep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sweep)
    junit = ('<testsuites><testsuite name="p" tests="2"><testcase classname="tests.test_a" '
             'name="test_x" time="0.1"><skipped type="pytest.skip" message="no"/></testcase>'
             '<testcase classname="tests.test_a" name="test_y" time="0.1"/></testsuite></testsuites>')
    base = {"job_id": "g.1", "kind": "sweep", "args": ["tests"], "tree": "t"}
    body = {"outcome": "passed", "exit_code": 0, "platform": WINDOWS, "worker": "w1",
            "worker_id": "w-1", "output_tail": "ok\n", "duration": 2.0,
            "counts": {"passed": 1}, "junit": junit}
    got = {}
    for mode in ("minimal", "failed-only"):
        remote = PoolScheduler.remote_result(base, dict(body, junit_mode=mode))
        _, _, skips, _, window = sweep._remote_run(remote)
        assert window["borrowed"]["junit_mode"] == mode
        got[mode] = skips
    assert got["failed-only"] is None
    assert got["minimal"] not in (None, [])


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


# ---- targeted: the dispatch order decides, nothing waits (claunch-i5bqz.24) ---- #

def test_a_targeted_run_is_granted_here_when_local_comes_first_and_is_free(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.workers_first = False  # the empty order: local, then the workers
        rig.worker()
        answer = await rig.window.acquire("targeted", session=None, pid=os.getpid(), wait=30,
                                          borrow=rig.info(("tests/test_ok.py",)))
        return answer, [d["slot"] for d in rig.sched.decisions]

    answer, slots = asyncio.run(run())
    assert answer["granted"] is True and slots == ["local"]


def test_a_targeted_run_is_lent_at_once_when_a_worker_comes_first(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker()  # the order: this worker, then local
        answer = await rig.window.acquire("targeted", session=None, pid=os.getpid(), wait=30,
                                          borrow=rig.info(("tests/test_ok.py",)))
        return answer, rec["worker_id"], [d["slot"] for d in rig.sched.decisions]

    answer, wid, slots = asyncio.run(run())
    assert answer["borrowed"]["machine"] == "pool" and slots == [wid]


def test_a_targeted_run_goes_to_the_pool_at_once_when_local_is_full(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.workers_first = False
        rec = rig.worker()
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # held, no info
        waiter, gid = await _queued_targeted(rig)
        # No waiting: it was lent the moment local had no room for it.
        assert _entry(rig, gid)["borrow"]["machine"] == "pool"
        decision = next(d for d in rig.sched.decisions if d["grant_id"] == gid)
        assert [(r["slot"], r["code"]) for r in decision["slots"]] == [
            ("local", "full"), (rec["worker_id"], "free")]
        await rig.sched.run_once()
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
    # The request reports the commit a worker would run (claunch-i5bqz.19).
    ref = sent["borrow"]["ref"]
    assert ref["commit"] == sent["borrow"]["head"] and ref["snapshot"] is False
    assert _git(clone, "rev-parse", ref["name"]) == ref["commit"]
    sent.clear()
    monkeypatch.setenv(test_window.WINDOW_REF_ENV, "0")
    try:
        test_window.acquire("sweep", wait=5, borrow_args=["tests"], borrow_cwd=str(clone))
    except Exception:  # noqa: BLE001
        pass
    assert "ref" not in sent["borrow"]


def test_a_client_with_changes_reports_a_snapshot_and_a_moved_tree_reports_none(
        monkeypatch, repo):
    clone, _ = repo
    sent = {}

    def post(client, body, wait, started):
        sent.update(body)
        return {"granted": True, "grant_id": "g1", "advisory_n": 2}, client

    for name in (test_window.WINDOW_MODE_ENV, test_window.WINDOW_GRANT_ENV,
                 test_window.WINDOW_CLASS_ENV, test_window.WINDOW_WORKERS_ENV,
                 test_window.WINDOW_BORROW_ENV, test_window.WINDOW_POOL_ENV,
                 test_window.WINDOW_REF_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda *a, **k: object())
    monkeypatch.setattr(test_window, "_post_acquire", post)
    (clone / "tests" / "test_ok.py").write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    (clone / "tests" / "test_new.py").write_text("def test_new():\n    pass\n", encoding="utf-8")
    head = _git(clone, "rev-parse", "HEAD")
    measured = pool_ref.snapshot_tree(str(clone))
    try:
        test_window.acquire("sweep", wait=5, borrow_args=["tests"], borrow_cwd=str(clone),
                            borrow_tree=measured)
    except Exception:  # noqa: BLE001
        pass
    ref = sent["borrow"]["ref"]
    assert sent["borrow"]["dirty"] is True and ref["snapshot"] is True
    assert ref["tree"] == measured and ref["untracked"] == ["tests/test_new.py"]
    assert _git(clone, "rev-parse", f"{ref['commit']}^") == head
    # The checkout is as it was: HEAD, branch, index.
    assert _git(clone, "rev-parse", "HEAD") == head
    assert _git(clone, "diff", "--cached", "--name-only") == ""
    sent.clear()
    try:
        test_window.acquire("sweep", wait=5, borrow_args=["tests"], borrow_cwd=str(clone),
                            borrow_tree="0" * 40)
    except Exception:  # noqa: BLE001
        pass
    # What the caller measured is not what is on disk now: no ref, no worker.
    assert "ref" not in sent["borrow"]
    assert _git(clone, "for-each-ref", "--format=%(refname)", "refs/claunch/window/").count("\n") == 0


# ---- what may go, and the push at assignment -------------------------------- #

def test_a_request_without_a_ref_or_an_opted_out_run_is_not_lent(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        no_ref = await _sweep(rig, rig.info(ref=None))
        rig.window.release(no_ref["grant_id"])
        opted = await _sweep(rig, rig.info(pool=False))
        return no_ref, opted

    no_ref, opted = asyncio.run(run())
    assert no_ref["granted"] is True and opted["granted"] is True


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


# ---- giving back: the window queue's own place, and the attempt cap ---------- #

def test_a_silent_lease_returns_the_request_to_its_place_then_it_runs_here(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, max_attempts=2)
        rec = rig.worker(total=1)  # one at a time: each claim is the first request's
        held = await rig.window.acquire("sweep", session=None, pid=os.getpid())  # no info
        waiter, first = await _queued_targeted(rig)
        _, second = await _queued_targeted(rig, rig.info(("tests",)))
        await rig.sched.run_once()
        assert _entry(rig, first)["borrow"]["machine"] == "pool"
        # One free lease: the second request waits, lent in the same pass or not.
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
        # Lent at acquisition, its client got the borrowed answer; the request
        # is granted here now that the pool let go of it.
        assert (await asyncio.wait_for(waiter, 5))["borrowed"]
        assert [h["grant_id"] for h in rig.window.status()["holders"]
                if h["grant_id"] == first and not h.get("borrow")] == [first]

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

        def slow(info, job_id):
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

        def slow(info, job_id):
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


def test_a_claim_timeout_keeps_the_pinned_worker_out_of_the_next_placement(tmp_path, repo):
    """claunch-i5bqz.24.1: the worker that did not claim in time is in
    ``released_by`` and the placement row says why."""
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, claim_timeout=120.0)
        rec = rig.worker()
        answer = await _sweep(rig)
        gid = answer["grant_id"]
        await rig.sched.run_once()
        entry = dict(_entry(rig, gid))
        assert rig.sched.released_by.get(gid) is None
        rig.clock.offset = 121.0
        await rig.sched.run_once()
        assert rig.sched.released_by[gid] == [rec["worker_id"]]
        row = next(r for r in rig.sched.place(entry)["slots"] if r["slot"] == rec["worker_id"])
        assert row["code"] == "released"
        assert "claim timeout" in row["why"]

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
                    platform=LINUX, code=1, outcome=None, output=None, junit=True, counts=None, **extra):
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
            "origin": lease["job"]["origin"], **extra}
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
        rig = Rig(tmp_path, clone)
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
            # The next attempt is offered after pool_baseline_retry_interval.
            rig.clock.offset += rig.cfg["baseline_retry_interval"] + 1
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


def test_http_baseline_delete_is_a_persons_and_refuses_a_running_run(tmp_path, repo):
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
        rig.sched.baselines.request("claunch", "windows-py3.12", platform_info=dict(WINDOWS),
                                    toplevel=rig.top, args=["tests"], by="test")
        app["pool_scheduler"] = rig.sched
        client = TestClient(TestServer(app))
        await client.start_server()
        person = {"Authorization": "Bearer secret"}
        agent = {**person, actors.HEADER: "agent:s1"}
        try:
            ready = "/api/pool/baselines/claunch/linux-wsl-py3.12"
            running = "/api/pool/baselines/claunch/windows-py3.12"
            agent_delete = await client.delete(ready, headers=agent)
            still_there = rig.sched.baselines.get("claunch", "linux-wsl-py3.12") is not None
            running_delete = await client.delete(running, headers=person)
            running_body = await running_delete.json()
            ok = await client.delete(ready, headers=person)
            ok_body = await ok.json()
            gone = await client.delete(ready, headers=person)
            listed = await (await client.get("/api/pool/baselines", headers=person)).json()
            return (agent_delete.status, (await agent_delete.json())["code"], still_there,
                    running_delete.status, running_body["code"],
                    ok.status, ok_body, gone.status, (await gone.json())["code"],
                    listed, rig.sched.baselines.get("claunch", "linux-wsl-py3.12"))
        finally:
            await client.close()
            await manager.shutdown_all()

    (agent, agent_code, still_there, running, running_code, ok, ok_body,
     gone, gone_code, listed, doc) = asyncio.run(run())
    assert agent == 403 and agent_code == "agent_refused" and still_there
    assert running == 409 and running_code == "baseline_running"
    assert ok == 200 and ok_body == {"deleted": True, "workspace": "claunch",
                                    "platform": "linux-wsl-py3.12"}
    assert gone == 404 and gone_code == "unknown_baseline"
    assert doc is None
    assert [b["platform"] for b in listed["baselines"]] == ["windows-py3.12"]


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
        wt_info = test_window.borrow_info(["tests", "-q"], cwd=str(tree))
        wt_info["ref"] = pool_ref.make(str(tree), pool_ref.new_token())
        await _sweep(rig, wt_info)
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
        info["ref"] = pool_ref.make(str(top), pool_ref.new_token())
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


def test_a_targeted_run_that_no_slot_took_asks_for_the_whole_suite_baseline(tmp_path, repo):
    clone, _ = repo
    tip = _git(clone, "rev-parse", "refs/remotes/origin/master")

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker(platform=LINUX, baseline=False)
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # held, no info
        waiter, gid = await _queued_targeted(rig)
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
        rig = Rig(tmp_path, clone)
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # held, no info
        waiter, gid = await _queued_targeted(rig)
        await rig.sched.run_once()
        reasons = [(_entry(rig, gid).get("pool") or {}).get("why")]
        rig.worker(platform=LINUX, baseline=False)
        await rig.sched.run_once()
        reasons.append((_entry(rig, gid).get("pool") or {}).get("why"))
        waiter.cancel()
        return reasons

    reasons = asyncio.run(run())
    assert reasons[0] == "no approved worker allows workspace claunch"
    assert reasons[1] == "waiting for the baseline of linux-wsl-py3.12"


# ---- the measuring ref and what the pool does with it (claunch-i5bqz.19) ------ #

def _pool_refs(bare) -> list:
    out = _git(bare, "for-each-ref", "--format=%(refname)", "refs/claunch/pool/")
    return out.splitlines() if out else []


def _local_refs(clone) -> list:
    out = _git(clone, "for-each-ref", "--format=%(refname)", "refs/claunch/window/")
    return out.splitlines() if out else []


def test_a_snapshot_of_a_dirty_tree_goes_to_a_worker_and_the_branch_stays_as_it_was(
        tmp_path, repo):
    clone, bare = repo
    (clone / "tests" / "test_ok.py").write_text("def test_ok():\n    assert 2 == 2\n", encoding="utf-8")
    (clone / "tests" / "test_new.py").write_text("def test_new():\n    pass\n", encoding="utf-8")
    head = _git(clone, "rev-parse", "HEAD")

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker()
        info = rig.info()
        assert info["dirty"] is True and info["ref"]["snapshot"] is True
        await _sweep(rig, info)
        await rig.sched.run_once()
        return (await _claim(rig, rec))["job"], info

    job, info = asyncio.run(run())
    assert job["commit"] == info["ref"]["commit"] != head
    assert job["tree"] == info["ref"]["tree"]
    assert _git(bare, "rev-parse", job["ref"]) == job["commit"]
    assert _git(bare, "rev-parse", f"{job['commit']}^") == head
    # The user's branch and index are untouched, the remote has no new branch.
    assert _git(clone, "rev-parse", "HEAD") == head
    assert _git(clone, "diff", "--cached", "--name-only") == ""
    assert _git(bare, "for-each-ref", "--format=%(refname)", "refs/heads/") == "refs/heads/master"


def test_a_commit_on_no_remote_branch_goes_under_a_pool_ref_and_pushes_no_branch(
        tmp_path, repo):
    """A detached checkout of a local-only commit (a train's merge commit, a
    delayed sweep of a commit not landed yet): the pool ref carries it."""
    clone, bare = repo
    _git(clone, "switch", "-q", "-c", "s1-work")
    head = _commit(clone, "tests/test_local.py", "def test_l():\n    pass\n")
    _git(clone, "switch", "-q", "--detach", head)

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker()
        await _sweep(rig)
        await rig.sched.run_once()
        return (await _claim(rig, rec))["job"]

    job = asyncio.run(run())
    assert job["commit"] == head and _git(bare, "rev-parse", job["ref"]) == head
    assert _git(bare, "for-each-ref", "--format=%(refname)", "refs/heads/") == "refs/heads/master"


def test_the_pool_ref_is_deleted_when_the_request_is_given_back_or_released(tmp_path, repo):
    clone, bare = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker()
        answer = await _sweep(rig)
        await rig.sched.run_once()
        await _claim(rig, rec)
        assert len(_pool_refs(bare)) == 1
        rig.sched.give_back(answer["grant_id"], "test")
        await rig.sched._collect()
        return rig

    rig = asyncio.run(run())
    assert _pool_refs(bare) == [] and rig.sched.garbage == []


def test_a_deletion_that_fails_is_retried_and_survives_a_restart(tmp_path, repo, monkeypatch):
    clone, bare = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker()
        answer = await _sweep(rig)
        await rig.sched.run_once()
        await _claim(rig, rec)
        real = rig.sched._delete_remote
        rig.sched._delete_remote = lambda *a: False
        rig.sched.give_back(answer["grant_id"], "test")
        await rig.sched._collect()
        assert len(rig.sched.garbage) == 1 and len(_pool_refs(bare)) == 1
        # A new scheduler reads the list back and finishes the deletion.
        again = rig.scheduler()
        assert len(again.garbage) == 1
        again._delete_remote = real
        await again._collect()
        return again

    again = asyncio.run(run())
    assert _pool_refs(bare) == [] and again.garbage == []


def test_an_untracked_file_in_a_snapshot_goes_only_while_the_setting_is_on(tmp_path, repo):
    clone, _ = repo
    (clone / "tests" / "test_new.py").write_text("def test_new():\n    pass\n", encoding="utf-8")
    rig = Rig(tmp_path, clone)
    entry = {"borrow_info": rig.info(), "instance": "", "grant_id": "g"}
    assert rig.sched.ineligible(entry) is None
    rig.cfg["snapshot_untracked"] = False
    assert "untracked" in rig.sched.ineligible(entry)


def test_a_request_without_a_ref_waits_here_with_the_reason_on_its_row(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # held, no info
        task, gid = await _queued_targeted(rig, rig.info(("tests/test_ok.py",), ref=None))
        await rig.sched.run_once()
        row = _entry(rig, gid)
        task.cancel()
        return row

    why = asyncio.run(run())["pool"]["why"]
    assert "no measuring ref" in why


def test_the_window_status_says_where_each_row_goes_and_why_not(tmp_path, repo):
    """``pool_route`` on every holder and queue entry (claunch-i5bqz.31): the
    reason of a request the pool may not take is what ``ineligible`` says."""
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # held, no info
        task, gid = await _queued_targeted(rig, rig.info(("tests/test_ok.py",), ref=None))
        await rig.sched.run_once()
        status = rig.sched.annotate(rig.window.status())
        plain = rig.window.status()
        task.cancel()
        return status, plain, gid, rig

    status, plain, gid, rig = asyncio.run(run())
    [held] = status["holders"]
    assert held["pool_route"] == {"eligible": False, "reason": "the client sent no commit to run"}
    [row] = status["queue"]
    assert row["grant_id"] == gid
    assert row["pool_route"]["eligible"] is False
    assert row["pool_route"]["reason"] == rig.sched.ineligible(_entry_of(rig, row))
    assert "no measuring ref" in row["pool_route"]["reason"]
    # The window's own state is not written to.
    assert "pool_route" not in plain["holders"][0] and "pool_route" not in plain["queue"][0]


def _entry_of(rig, row):
    return {k: v for k, v in row.items() if k != "pool_route"}


def test_an_eligible_queued_request_names_the_worker_it_goes_to(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker("w1", platform=WINDOWS)
        answer = await _sweep(rig)
        gid = answer["grant_id"]
        await rig.sched.run_once()
        return rig.sched.route(_entry(rig, gid))

    route = asyncio.run(run())
    assert route == {"eligible": True, "where": "worker", "worker": "pool"}
    assert route["eligible"] is True


def test_the_local_ref_of_a_request_that_left_the_queue_is_deleted(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # held, no info
        task, gid = await _queued_targeted(rig)
        await rig.sched.run_once()
        assert len(_local_refs(clone)) == 1
        rig.window.cancel(gid)  # the request leaves the queue
        await rig.sched.run_once()
        return rig

    asyncio.run(run())
    assert _local_refs(clone) == []


def test_the_sweep_deletes_orphan_refs_after_the_grace_and_keeps_live_ones(tmp_path, repo):
    clone, bare = repo
    head = _git(clone, "rev-parse", "HEAD")
    _git(clone, "update-ref", "refs/claunch/window/orphan1", head)
    _git(clone, "push", "-q", "origin", f"{head}:refs/claunch/pool/orphan1.1")
    _git(clone, "push", "-q", "origin", f"{head}:refs/claunch/preview/not-ours")

    async def run():
        rig = Rig(tmp_path, clone)
        rig.registered = str(clone)
        rig.sched._candidate_tops = lambda: [(str(clone), "claunch")]
        rec = rig.worker()
        answer = await _sweep(rig)
        await rig.sched.run_once()
        await _claim(rig, rec)
        live = _pool_refs(bare)
        assert len(live) == 2
        assert await rig.sched.sweep_refs() == []            # first sight: the grace starts
        rig.clock.offset += rig.cfg["ref_grace"] + 1
        deleted = await rig.sched.sweep_refs()
        return rig, answer, live, deleted

    rig, answer, live, deleted = asyncio.run(run())
    assert sorted(r["ref"] for r in deleted) == ["refs/claunch/pool/orphan1.1",
                                                  "refs/claunch/window/orphan1"]
    left = _pool_refs(bare)
    assert left == [r for r in live if r != "refs/claunch/pool/orphan1.1"]
    # What is none of the pool's is never touched.
    assert _git(bare, "rev-parse", "refs/claunch/preview/not-ours") == head


def test_a_person_cleans_up_orphans_in_a_dry_run_first_and_a_live_ref_is_refused(
        tmp_path, repo):
    clone, bare = repo
    head = _git(clone, "rev-parse", "HEAD")
    _git(clone, "push", "-q", "origin", f"{head}:refs/claunch/pool/orphan2.1")

    async def run():
        rig = Rig(tmp_path, clone)
        rig.sched._candidate_tops = lambda: [(str(clone), "claunch")]
        rec = rig.worker()
        await _sweep(rig)
        await rig.sched.run_once()
        await _claim(rig, rec)
        live_ref = next(r for r in _pool_refs(bare) if "orphan2" not in r)
        dry = await rig.sched.cleanup_refs(None, apply=False)
        assert [r["ref"] for r in dry["would_delete"]] == ["refs/claunch/pool/orphan2.1"]
        assert "refs/claunch/pool/orphan2.1" in _pool_refs(bare)
        asked = [{"where": "remote", "top": str(clone), "ref": live_ref},
                 {"where": "remote", "top": str(clone), "ref": "refs/heads/master"}]
        refused = await rig.sched.cleanup_refs(asked, apply=True)
        assert [r["why"] for r in refused["refused"]] == [
            "a request or job still accounts for it", "no such pool ref"]
        return await rig.sched.cleanup_refs(None, apply=True)

    out = asyncio.run(run())
    assert [r["ref"] for r in out["deleted"]] == ["refs/claunch/pool/orphan2.1"]
    assert "refs/claunch/pool/orphan2.1" not in _pool_refs(bare)
    assert _git(bare, "rev-parse", "refs/heads/master")


def test_http_refs_list_and_cleanup_is_the_persons(tmp_path, repo):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import actors
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    clone, bare = repo
    head = _git(clone, "rev-parse", "HEAD")
    _git(clone, "update-ref", "refs/claunch/window/orphan-http", head)

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        rig = Rig(tmp_path, clone)
        rig.sched._candidate_tops = lambda: [(str(clone), "claunch")]
        app["pool_scheduler"] = rig.sched
        client = TestClient(TestServer(app))
        await client.start_server()
        person = {"Authorization": "Bearer secret"}
        agent = {**person, actors.HEADER: "agent:s1"}
        try:
            listed = await (await client.get("/api/pool/refs", headers=person)).json()
            refused = await client.post("/api/pool/refs/cleanup", headers=agent,
                                        json={"apply": True})
            applied = await client.post("/api/pool/refs/cleanup", headers=person,
                                        json={"apply": True, "refs": None})
            return listed, refused.status, applied.status
        finally:
            await client.close()
            await manager.shutdown_all()

    listed, refused, applied = asyncio.run(run())
    row = next(r for r in listed["refs"] if r["ref"] == "refs/claunch/window/orphan-http")
    assert row["where"] == "local" and row["state"] == "orphan"
    assert refused == 403 and applied == 200
    assert "refs/claunch/window/orphan-http" not in _local_refs(clone)


def test_a_pass_does_not_wait_for_the_ref_cleanup(tmp_path, repo):
    """A remote that does not answer holds up the cleanup, never the pass that
    keeps the loans alive and delivers results (claunch-i5bqz.19, review F2)."""
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)

        async def stuck():
            await asyncio.Event().wait()

        rig.sched._collect = stuck
        await asyncio.wait_for(rig.sched._pass(), 5)

    asyncio.run(run())


def test_the_ref_scan_reads_only_its_plan(tmp_path, repo):
    """The scan runs on a thread: it is given a copy of what it reads
    (review F3) and answers rows; the orphan clock is set on the loop."""
    clone, _ = repo
    head = _git(clone, "rev-parse", "HEAD")
    _git(clone, "update-ref", "refs/claunch/window/a", head)
    _git(clone, "update-ref", "refs/claunch/window/b", head)
    _git(clone, "push", "-q", "origin", f"{head}:refs/claunch/pool/j.1")
    plan = {"remote": "origin", "timeout": 30.0, "grace": 900, "now": 1000.0,
            "live_local": {"refs/claunch/window/a"}, "live_remote": set(),
            "tops": [(str(clone), "claunch"), (str(clone), "claunch")]}
    rows = PoolScheduler._scan(plan)
    state = {(r["where"], r["ref"]): r["state"] for r in rows}
    assert state == {("local", "refs/claunch/window/a"): "live",
                     ("local", "refs/claunch/window/b"): "orphan",
                     ("remote", "refs/claunch/pool/j.1"): "orphan"}
    assert "orphan_for" not in rows[0] and len(rows) == 3     # one repository once


def test_garbage_added_while_the_collection_runs_is_kept(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.sched.garbage = [{"ref": "refs/claunch/pool/x.1", "top": str(clone),
                              "remote": "origin", "since": 0, "tries": 0}]
        real = rig.sched._delete_remote

        def slow(*args):
            rig.sched._discard("refs/claunch/pool/y.1", str(clone))   # a job ended meanwhile
            return real(*args)

        rig.sched._delete_remote = slow
        await rig.sched._collect()
        return rig.sched.garbage

    kept = asyncio.run(run())
    assert "refs/claunch/pool/y.1" in [g["ref"] for g in kept]


def test_the_queue_row_and_the_loan_name_the_snapshot_and_its_untracked_files(tmp_path, repo):
    """claunch-i5bqz.19 (review F4): what a worker measures beyond HEAD is
    visible on the waiting request's row and kept for the receipt."""
    clone, _ = repo
    (clone / "tests" / "test_new.py").write_text("def test_new():\n    pass\n", encoding="utf-8")

    async def run():
        rig = Rig(tmp_path, clone)
        rig.worker()
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # held, no info
        task, gid = await _queued_targeted(rig, rig.info(("tests/test_ok.py",)))
        await rig.sched.run_once()
        row = _entry(rig, gid)
        task.cancel()
        return row

    row = asyncio.run(run())
    assert row["pool"]["ref"] == {"snapshot": True, "untracked_total": 1,
                                  "untracked": ["tests/test_new.py"]}


def test_the_receipt_of_a_worker_run_carries_the_snapshot_and_its_untracked_files(tmp_path, repo):
    clone, _ = repo
    (clone / "tests" / "test_new.py").write_text("def test_new():\n    pass\n", encoding="utf-8")
    rig = Rig(tmp_path, clone)
    info = rig.info()
    measured = PoolScheduler._measured(info["ref"])
    assert measured["snapshot"] is True and measured["untracked"] == ["tests/test_new.py"]
    assert measured["tree"] == info["ref"]["tree"]


def test_a_ref_that_became_live_during_the_scan_is_not_deleted(tmp_path, repo):
    """claunch-i5bqz.19 (review G1): the answer of the scan is a few seconds
    old when the deletion comes; the ref is looked at again first."""
    clone, bare = repo
    head = _git(clone, "rev-parse", "HEAD")
    _git(clone, "push", "-q", "origin", f"{head}:refs/claunch/pool/late.1")

    async def run():
        rig = Rig(tmp_path, clone)
        rig.sched._candidate_tops = lambda: [(str(clone), "claunch")]
        real_scan = rig.sched._scan

        def scan_then_a_loan_pushes(plan):
            rows = real_scan(plan)
            rig.sched.loans["g"] = {"pushed": "refs/claunch/pool/late.1", "top": str(clone)}
            return rows

        rig.sched._scan = scan_then_a_loan_pushes
        return await rig.sched.cleanup_refs(None, apply=True)

    answer = asyncio.run(run())
    assert answer["deleted"] == [] and (
        answer["refused"][0]["why"] == "a request or job accounts for it now")
    assert "refs/claunch/pool/late.1" in _git(bare, "for-each-ref", "--format=%(refname)")


def test_a_train_prefix_request_pushes_its_merge_commit_under_a_pool_ref_and_deletes_it(
        tmp_path, repo):
    """claunch-i5bqz.19.1: a train prefix is a targeted window request at
    priority -1 whose measuring ref is the leader's local merge commit. With no
    room here it is lent at once: the commit (on no remote branch) is pushed
    under ``refs/claunch/pool/<job id>``, and the ref is gone once the job ends."""
    clone, bare = repo
    base = _git(clone, "rev-parse", "HEAD")
    _git(clone, "switch", "-q", "-c", "s1-work")
    tip = _commit(clone, "tests/test_member.py", "def test_m():\n    pass\n")
    _git(clone, "switch", "-q", "--detach", base)
    # What preview_land builds for a prefix: a merge commit nobody pushed.
    tree = _git(clone, "merge-tree", "--write-tree", base, tip).split()[0]
    merge = _git(clone, "-c", "user.name=t", "-c", "user.email=t@x", "commit-tree", tree,
                 "-p", base, "-p", tip, "-m", "train 1")
    _git(clone, "checkout", "-q", "--detach", merge)
    assert subprocess.run(["git", "-C", str(bare), "cat-file", "-e", merge]).returncode != 0

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker(platform=LINUX)
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # held
        info = rig.info(("tests/test_ok.py",))
        assert info["ref"]["commit"] == merge and info["ref"]["snapshot"] is False
        task = asyncio.create_task(rig.window.acquire(
            "targeted", session=None, pid=os.getpid(), label="merge-train t", wait=30.0,
            priority=-1, borrow=info))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if rig.window.status()["queue"]:
                break
        gid = rig.window.status()["queue"][-1]["grant_id"]
        await rig.sched.run_once()
        lease = await _claim(rig, rec)
        job = lease["job"]
        assert job["kind"] == "targeted" and job["commit"] == merge
        assert job["ref"] == f"refs/claunch/pool/{job['job_id']}"
        assert _git(bare, "rev-parse", job["ref"]) == merge
        assert _result(rig, rec, lease)["accepted"]
        await rig.sched.run_once()
        done = await rig.window.await_entry(gid, wait=1)
        task.cancel()
        await rig.sched._collect()
        return done["remote"]

    remote = asyncio.run(run())
    assert _pool_refs(bare) == []
    assert remote["pool"]["ref"]["commit"] == merge and remote["worker"] == "w1"


# ---- a person stopping a lease or a waiting job (claunch-i5bqz.22, 4.5a) ---- #

def test_a_persons_return_keeps_the_worker_off_the_next_attempt(tmp_path, repo):
    """D1: return is a release (exclude_workers), goes back through
    on_requeue -> give_back, and the request is lent again to another worker."""
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, max_attempts=5)
        one = rig.worker("w1")
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # keeps it queued
        gid = (await _sweep(rig))["grant_id"]
        await rig.sched.run_once()
        lease = await _claim(rig, one)
        out = rig.pool.intervene(lease["lease_id"], "return", by="user:cli", reason="stalled")
        assert out["lease"]["state"] == "released"
        # on_requeue -> give_back: the job it held is withdrawn and the request
        # is handed back; the next attempt is a new job id.
        assert out["job"]["job_id"] == f"{gid}.1" and out["job"]["state"] == "withdrawn"
        assert one["worker_id"] in rig.sched.released_by[gid]
        two = rig.worker("w2")
        rig.clock.offset = 10.0
        await rig.sched.run_once()
        [job] = rig.pool.list_leases()["jobs"]
        assert job["job_id"] == f"{gid}.2" and job["exclude_workers"] == [one["worker_id"]]
        assert await _claim(rig, one) is None
        lease = await _claim(rig, two)
        assert lease["job"]["job_id"] == f"{gid}.2"

    asyncio.run(run())


def test_a_persons_skip_gives_the_request_back_with_an_attempt(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, max_attempts=5)
        rec = rig.worker()
        gid = (await _sweep(rig))["grant_id"]
        await rig.sched.run_once()
        lease = await _claim(rig, rec)
        out = rig.pool.intervene(lease["lease_id"], "skip", by="user:cli", reason="wrong machine")
        assert out["job"]["state"] == "withdrawn"
        # give_back withdraws the job it held and hands the request back; the
        # sweep was granted locally when it was queued, so what proves the
        # hand-back is the attempt count the scheduler kept.
        assert rig.sched.attempts[gid] == 1

    asyncio.run(run())


def test_a_persons_reject_runs_the_request_here(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, max_attempts=5)
        rec = rig.worker()
        gid = (await _sweep(rig))["grant_id"]
        await rig.sched.run_once()
        lease = await _claim(rig, rec)
        rig.pool.intervene(lease["lease_id"], "reject", by="user:cli", reason="not this run")
        assert gid not in rig.sched.attempts           # refuse does not count an attempt
        await rig.sched.run_once()
        assert gid not in rig.sched.loans               # runs here from now on

    asyncio.run(run())


def test_skipping_a_waiting_job_gives_its_request_back(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, max_attempts=5)
        rec = rig.worker()
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # keeps it queued
        gid = (await _sweep(rig))["grant_id"]
        await rig.sched.run_once()
        [job] = rig.pool.list_leases()["jobs"]
        rig.pool.skip_waiting(job["job_id"], by="user:cli", reason="not now")
        assert rig.sched.attempts[gid] == 1
        assert await _claim(rig, rec) is None

    asyncio.run(run())


def test_a_persons_skip_fails_the_platforms_baseline(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker(baseline=False)
        key = worker_pool.platform_key(LINUX)
        rig.sched._note_demand({"grant_id": "g1", "cls": "sweep",
                                "borrow_info": rig.info(("tests",))})
        await rig.sched.run_once()
        lease = await _claim(rig, rec)
        assert rig.pool.jobs[lease["job"]["job_id"]]["origin"]["by"] == "pool-baseline"
        rig.pool.intervene(lease["lease_id"], "skip", by="user:cli", reason="stalled")
        run_state = rig.sched.baselines.get("claunch", key)["run"]
        assert run_state["state"] == "failed"
        assert "stopped by a person (skip)" in run_state["reason"]

    asyncio.run(run())


def test_a_stopped_baseline_job_whose_run_moved_is_left_alone(tmp_path, repo, caplog):
    """G1 (review 1): a baseline job whose run names another job_id — the
    baseline was asked for again, or it already ended — must not fail the run
    holding the baseline now. It logs and returns, and the lease still ends."""
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker(baseline=False)
        key = worker_pool.platform_key(LINUX)
        rig.sched._note_demand({"grant_id": "g1", "cls": "sweep",
                                "borrow_info": rig.info(("tests",))})
        await rig.sched.run_once()
        lease = await _claim(rig, rec)
        assert rig.pool.jobs[lease["job"]["job_id"]]["origin"]["by"] == "pool-baseline"
        # A newer run holds the baseline: the person stopped the old job.
        rig.sched.baselines.update_run("claunch", key, state="running", job_id="b-other.2")
        with caplog.at_level(logging.WARNING, logger="claunch.daemon.pool_scheduler"):
            rig.pool.intervene(lease["lease_id"], "reject", by="user:cli", reason="stale")
        run_state = rig.sched.baselines.get("claunch", key)["run"]
        assert run_state["state"] == "running"          # the newer run is untouched
        assert run_state["job_id"] == "b-other.2"
        assert any("has no run of its own" in r.getMessage() for r in caplog.records)
        # The lease still ended: the person's stop is recorded on the lease.
        assert rig.pool.leases[lease["lease_id"]]["state"] == "cancelled"

    asyncio.run(run())


def test_a_stopped_job_whose_loan_is_gone_queues_its_ref_for_deletion(tmp_path, repo, monkeypatch):
    """D2: no loan to forget with, but the checkout is known, so the push is
    queued for deletion now (the ref sweep is the safety net)."""
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.registered = rig.top
        rec = rig.worker()
        await rig.window.acquire("sweep", session=None, pid=os.getpid())
        gid = (await _sweep(rig))["grant_id"]
        await rig.sched.run_once()
        [job] = rig.pool.list_leases()["jobs"]
        ref = job["ref"]
        rig.sched.loans.clear()          # the waiter left; nothing remembers the loan
        rig.pool.skip_waiting(job["job_id"], by="user:cli", reason="gone")
        assert [g["ref"] for g in rig.sched.garbage] == [ref]
        assert rig.sched.garbage[0]["top"] == rig.top
        # An unknown checkout is left to the sweep: nothing is queued.
        rig2 = Rig(tmp_path / "b", clone)
        rec2 = rig2.worker()
        await rig2.window.acquire("sweep", session=None, pid=os.getpid())
        (await _sweep(rig2))["grant_id"]
        await rig2.sched.run_once()
        [job2] = rig2.pool.list_leases()["jobs"]
        rig2.sched.loans.clear()
        rig2.pool.skip_waiting(job2["job_id"], by="user:cli")
        assert rig2.sched.garbage == []

    asyncio.run(run())


def test_the_lease_intervention_routes_are_a_persons(tmp_path, repo, monkeypatch):
    """claunch-i5bqz.22: return/skip/reject a lease and skip a waiting job are
    the person's; a session (agent/cflow) is refused. Nothing else changes:
    a reason is kept as the audit, an unknown lease is 404, a finished one 410."""
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import actors
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    clone, _bare = repo

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        # The pool the routes close over is built inside build_app: point its
        # file at the rig's so the rig's leases are the ones the routes see.
        rig = Rig(tmp_path, clone, max_attempts=5)
        monkeypatch.setattr(worker_pool, "pool_path", lambda: rig.pool.path)
        app = build_app(manager, "secret", started_at=time.monotonic())
        pool = app["worker_pool"]
        pool.config = lambda: dict(rig.pool_cfg)
        pool.on_stop = rig.sched.on_stop
        rig.pool = pool
        rig.sched.pool = pool
        app["pool_scheduler"] = rig.sched
        rec = rig.worker("w1")
        client = TestClient(TestServer(app))
        await client.start_server()
        person = {"Authorization": "Bearer secret"}
        agent = {**person, actors.HEADER: "agent:s1"}
        base = "/api/pool/leases/"
        try:
            gid = (await _sweep(rig))["grant_id"]
            await rig.sched.run_once()
            lease_id = (await _claim(rig, rec))["lease_id"]

            refused = [await client.post(f"{base}{lease_id}/{a}", headers=agent, json={})
                       for a in ("return", "skip", "reject")]
            unknown = await client.post(f"{base}l-nope/skip", headers=person, json={})
            done = await client.post(f"{base}{lease_id}/skip", headers=person,
                                     json={"reason": "it stopped making progress"})
            gone = await client.post(f"{base}{lease_id}/return", headers=person, json={})
            # A waiting job is skipped at its own route; a leased one is 409.
            other = rig.pool.offer({"kind": "sweep", "workspace": "claunch",
                                    "commit": "c" * 40, "tree": "t" * 40, "args": ["-q"],
                                    "job_id": "j-wait"})
            job_agent = await client.post(f"/api/pool/jobs/{other}/skip", headers=agent, json={})
            job_ok = await client.post(f"/api/pool/jobs/{other}/skip", headers=person,
                                       json={"reason": "not needed"})
            job_gone = await client.post(f"/api/pool/jobs/{other}/skip", headers=person, json={})
            body = await done.json()
            return refused, unknown, done, gone, body, job_agent, job_ok, job_gone
        finally:
            await client.close()
            await manager.shutdown_all()

    (refused, unknown, done, gone, body,
     job_agent, job_ok, job_gone) = asyncio.run(run())
    for resp in refused:
        assert resp.status == 403
    assert unknown.status == 404
    assert done.status == 200
    assert body["lease"]["state"] == "cancelled" and body["job"]["state"] == "withdrawn"
    assert body["lease"]["audit"]["by"].startswith("user:")
    assert body["lease"]["audit"]["reason"] == "it stopped making progress"
    assert gone.status == 410
    assert job_agent.status == 403 and job_ok.status == 200 and job_gone.status == 410


# ---- stalled leases, retry interval, and why a worker takes nothing (claunch-i5bqz.23) ---- #

def _codes(rows):
    return [row["code"] for row in rows]


def test_a_worker_says_why_it_takes_no_work(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker(platform=LINUX, baseline=False)
        key = worker_pool.platform_key(LINUX)
        out = {"no_demand": rig.sched.unassignable(rec)}
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # held, no info
        waiter, _ = await _queued_targeted(rig)
        out["no_baseline"] = rig.sched.unassignable(rec)
        waiter.cancel()
        rig.sched.baselines.request("claunch", key, platform_info=dict(LINUX), toplevel=rig.top,
                                    args=["tests"], by="test")
        rig.sched.baselines.update_run("claunch", key, state="running", job_id="b-x.1", attempts=1)
        out["running"] = rig.sched.unassignable(rec)
        rig.sched.baselines.fail("claunch", key, "worker w1 ended it: invalid peer certificate: UnknownIssuer")
        out["failed"] = rig.sched.unassignable(rec)
        rig.seed_baseline(LINUX)
        out["ready"] = rig.sched.unassignable(rec)
        rig.beat(rec, total=1, eligible=False)
        rec["policy_state"]["reasons"] = ["the machine is in use"]
        out["policy"] = rig.sched.unassignable(rec)
        rig.beat(rec, total=1, eligible=True)
        rig.pool.offer(dict(JOB_FOR_BUDGET))
        await _claim(rig, rec)
        out["budget"] = rig.sched.unassignable(rec)
        rig.pool.revoke(rec["worker_id"])
        out["revoked"] = rig.sched.unassignable(rig.pool.workers[rec["worker_id"]])
        return out

    out = asyncio.run(run())
    assert out["no_demand"] == []
    assert _codes(out["no_baseline"]) == ["baseline"] and "no baseline" in out["no_baseline"][0]["text"]
    assert out["no_baseline"][0]["workspace"] == "claunch"
    assert "is running (attempt 1)" in out["running"][0]["text"]
    assert _codes(out["failed"]) == ["baseline"]
    assert "UnknownIssuer" in out["failed"][0]["text"]
    assert "pool page" not in out["failed"][0]["text"]  # the page puts the button on the worker's row
    assert out["ready"] == []
    assert _codes(out["policy"]) == ["policy"] and "the machine is in use" in out["policy"][0]["text"]
    assert _codes(out["budget"]) == ["budget"] and "1/1" in out["budget"][0]["text"]
    assert _codes(out["revoked"]) == ["not_approved"]


JOB_FOR_BUDGET = {"kind": "sweep", "workspace": "claunch", "commit": "c" * 40, "tree": "t" * 40,
                  "args": ["-q"], "origin": {"by": "test"}}


def test_the_workers_page_lists_the_reason_per_worker(tmp_path, repo):
    clone, _ = repo
    rig = Rig(tmp_path, clone)
    rec = rig.worker(platform=LINUX, baseline=False)
    key = worker_pool.platform_key(LINUX)
    rig.sched.baselines.request("claunch", key, platform_info=dict(LINUX), toplevel=rig.top,
                                args=["tests"], by="test")
    rig.sched.baselines.fail("claunch", key, "worker went away")
    rows = rig.sched.unassignable(rec)
    assert rows and set(rows[0]) == {"code", "text", "workspace"}


def _stall_the_baseline_lease(rig, lease):
    """The worker beats on but its lease reported nothing for hours."""
    stuck = rig.pool.leases[lease["lease_id"]]
    stuck["issued"] -= 10_000
    stuck["last_progress"] = stuck["issued"]
    stuck["phase"] = "fetching"
    return rig.pool.reap()


def test_a_baseline_stalled_in_fetching_is_retried_after_the_interval_then_fails_with_the_reason(
        tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, baseline_retry_interval=300.0, max_attempts=2)
        rec = rig.worker(platform=LINUX, baseline=False)
        key = worker_pool.platform_key(LINUX)
        await _sweep(rig)
        await rig.sched.run_once()
        first = await _claim(rig, rec)
        rig.pool.heartbeat(rec, {"protocol": 1, "leases": [{"lease_id": first["lease_id"]}]})
        assert _stall_the_baseline_lease(rig, first) == [first["lease_id"]]
        doc1 = rig.sched.baselines.get("claunch", key)
        # Inside the interval nothing is offered again.
        await rig.sched.run_once()
        waiting = rig.sched.baselines.get("claunch", key)["run"]["state"], await _claim(rig, rec)
        rig.clock.offset += 301
        await rig.sched.run_once()
        second = await _claim(rig, rec)
        assert _stall_the_baseline_lease(rig, second) == [second["lease_id"]]
        doc2 = rig.sched.baselines.get("claunch", key)
        return doc1, waiting, second, doc2

    doc1, waiting, second, doc2 = asyncio.run(run())
    run1 = doc1["run"]
    assert run1["state"] == "requested" and run1["attempts"] == 1
    assert run1["reason"].startswith("stalled in fetching: no phase report or output for")
    assert run1["retry_after"] > time.time() + 200
    assert waiting == ("requested", None)
    assert second is not None and second["job"]["origin"]["attempt"] == 2
    # Out of attempts: failed, with the stall in the reason.
    assert doc2["run"]["state"] == "failed" and "stalled in fetching" in doc2["run"]["reason"]
    assert "(2 attempt(s))" in doc2["run"]["reason"]


# ---- the dispatch order (claunch-i5bqz.24) ------------------------------------- #

async def _targeted(rig: Rig, info=None, **kw):
    return await rig.window.acquire("targeted", session=None, pid=os.getpid(), label="pytest t",
                                    wait=30.0,
                                    borrow=info if info is not None else rig.info(("tests/test_ok.py",)),
                                    **kw)


def test_requests_take_the_first_slot_with_room_in_the_configured_order(tmp_path, repo):
    """Local and two workers, the order w2, local, w1. With room everywhere the
    first slot takes a request until it is full; with local full each request
    skips it, and one that finds no slot waits and goes to the slot that frees
    first, without any wait for it."""
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.workers_first = False
        w1 = rig.worker("w1")
        w2 = rig.worker("w2")
        rig.cfg["dispatch_order"] = [w2["worker_id"], "local", w1["worker_id"]]
        roomy = [await _targeted(rig) for _ in range(3)]
        roomy_slots = [d["slot"] for d in rig.sched.decisions]
        for answer in roomy:  # local grants stay held; the lent ones end below
            if answer.get("granted"):
                rig.window.release(answer["grant_id"])
        # A sweep holds local now: it is full for every request.
        rig.sched.decisions.clear()
        await rig.window.acquire("sweep", session=None, pid=os.getpid())
        first = await _targeted(rig)    # w2 still has its lent job: w1 is next
        third = asyncio.create_task(_targeted(rig))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if len(rig.sched.decisions) == 2:
                break
        slots = [d["slot"] for d in rig.sched.decisions]
        waiting_gid = rig.sched.decisions[-1]["grant_id"]
        assert _entry(rig, waiting_gid).get("borrow") is None  # no slot had room: it waits
        # w1 finishes its job: the waiting request is lent to it at the next pass.
        await rig.sched.run_once()
        lease = await _claim(rig, w1)
        _result(rig, w1, lease)
        await rig.sched.run_once()
        assert _entry(rig, waiting_gid)["borrow"]["machine"] == "pool"
        lent_to = rig.sched.decisions[-1]["slot"]
        third.cancel()
        return roomy_slots, first, slots, lent_to, (w1["worker_id"], w2["worker_id"])

    roomy_slots, first, slots, lent_to, (w1, w2) = asyncio.run(run())
    assert roomy_slots == [w2, "local", "local"]
    assert first["borrowed"]
    assert slots == [w1, None] and lent_to == w1


def test_a_worker_counts_its_room_in_widths_so_a_sweep_goes_to_one_it_can_start_on(tmp_path, repo):
    """A worker of total 4 with sweep width 4 and targeted width 2 that runs one
    targeted lease has 2 left: it claims no sweep. The request is not pinned to
    it (a lease counted as 1 left 3 and the sweep waited for a claim that never
    came, with the free worker barred by the pin)."""
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.workers_first = False
        wide = {"sweep_width": 4, "targeted_width": 2}
        a = rig.worker("a", total=4, widths=wide)
        b = rig.worker("b", total=4, widths=wide)
        rig.cfg["dispatch_order"] = [a["worker_id"], b["worker_id"], "local"]
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # local is held
        await _targeted(rig)                                  # lent to a
        await rig.sched.run_once()
        lease = await _claim(rig, a)
        assert lease["job"]["kind"] == "targeted"
        free_a = rig.sched.worker_free(rig.pool.workers[a["worker_id"]])
        rig.sched.decisions.clear()
        waiting = asyncio.create_task(_sweep(rig))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if rig.sched.decisions:
                break
        decision = rig.sched.decisions[-1]
        waiting.cancel()
        return free_a, decision, a["worker_id"], b["worker_id"]

    free_a, decision, a, b = asyncio.run(run())
    assert free_a == 2
    assert decision["slot"] == b
    assert next(r for r in decision["slots"] if r["slot"] == a)["code"] == "budget"


def test_the_placement_keeps_why_each_slot_was_taken_or_skipped(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.workers_first = False
        ok = rig.worker("ok")
        off = rig.worker("off", eligible=False)
        rig.cfg["dispatch_order"] = ["local", off["worker_id"], "w-gone", ok["worker_id"]]
        await rig.window.acquire("sweep", session=None, pid=os.getpid())  # local is held
        answer = await _targeted(rig)
        return answer, rig.sched.decisions[-1], ok["worker_id"], off["worker_id"]

    answer, decision, ok, off = asyncio.run(run())
    assert answer["borrowed"]
    rows = {r["slot"]: r for r in decision["slots"]}
    assert [r["slot"] for r in decision["slots"]] == ["local", off, "w-gone", ok]
    assert (rows["local"]["code"], rows["local"]["taken"]) == ("full", False)
    assert rows[off]["code"] == "policy" and not rows[off]["taken"]
    assert rows["w-gone"]["code"] == "unregistered"
    assert rows[ok]["code"] == "free" and rows[ok]["taken"] and decision["slot"] == ok


def test_workers_the_list_leaves_out_follow_it_and_local_is_last_when_left_out(tmp_path, repo):
    clone, _ = repo
    rig = Rig(tmp_path, clone)
    rig.workers_first = False
    w1 = rig.worker("w1")["worker_id"]
    assert rig.sched.slot_order() == ["local", w1]  # empty list: local, then the workers
    rig.cfg["dispatch_order"] = [w1]
    assert rig.sched.slot_order() == [w1, "local"]  # local left out: last
    w2 = rig.worker("w2")["worker_id"]  # approved after the list was edited
    assert rig.sched.slot_order() == [w1, w2, "local"]
    rig.cfg["dispatch_order"] = ["local", "w-gone", w1]
    assert rig.sched.slot_order() == ["local", "w-gone", w1, w2]


def test_a_request_the_pool_may_not_take_runs_here_whatever_the_order_says(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        w1 = rig.worker()
        rig.cfg["dispatch_order"] = [w1["worker_id"]]  # local left out of the list
        info = rig.info(("tests/test_ok.py",))
        info["ref"] = None  # the client reported no measuring ref
        answer = await _targeted(rig, info)
        return answer, rig.sched.decisions[-1]

    answer, decision = asyncio.run(run())
    assert answer["granted"] is True and not answer.get("borrowed")
    assert decision["slot"] == "local" and decision["slots"][0]["code"] == "ineligible"
    assert "no measuring ref" in decision["slots"][0]["why"]


def test_a_sweep_follows_the_same_order_as_a_targeted_run(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rig.workers_first = False
        rig.worker()
        local_first = await _sweep(rig)  # the empty order: local first
        return local_first, rig.sched.decisions[-1]["slot"]

    answer, slot = asyncio.run(run())
    assert answer["granted"] is True and slot == "local"


def test_the_dispatch_endpoint_lists_the_order_the_slots_and_the_placements(tmp_path, repo):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    clone, _ = repo

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        rig = Rig(tmp_path, clone)
        rig.workers_first = False
        w1 = rig.worker("w1", eligible=False)
        rig.cfg["dispatch_order"] = [w1["worker_id"], "local"]
        await _targeted(rig)
        app["pool_scheduler"] = rig.sched
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            return await (await client.get("/api/pool/dispatch",
                                           headers={"Authorization": "Bearer secret"})).json(), \
                w1["worker_id"]
        finally:
            await client.close()
            await manager.shutdown_all()

    body, wid = asyncio.run(run())
    assert body["order"] == [wid, "local"]
    assert [s["slot"] for s in body["slots"]] == [wid, "local"]
    assert body["slots"][0]["name"] == "w1" and body["slots"][0]["unassignable"][0]["code"] == "policy"
    assert body["decisions"][0]["slot"] == "local"


# ---- a command that is not pytest (claunch-i5bqz.32) ------------------------ #

def _command_info(rig: Rig, command=("npm", "test")) -> dict:
    """What ``claunch window run`` reports with a request: the portable
    command under ``command``, no pytest arguments, and a measuring ref."""
    info = test_window.command_borrow_info(list(command), cwd=rig.top)
    info["ref"] = pool_ref.make(rig.top, pool_ref.new_token())
    return info


def _allow_commands(rig: Rig, rec, allow=True) -> None:
    """The operator's policy field, as the worker's heartbeat reports it."""
    rig.pool.heartbeat(rec, {"protocol": 1, "config": {"allow_commands": allow}})


def test_a_command_goes_only_to_a_worker_that_allows_commands(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker(platform=WINDOWS, baseline=False)
        entry = {"grant_id": "g-cmd", "cls": "targeted", "instance": rig.sched.instance,
                 "borrow_info": _command_info(rig)}
        assert rig.sched.ineligible(entry) is None
        placed = rig.sched.place(entry)
        row = next(r for r in placed["slots"] if r["slot"] == rec["worker_id"])
        assert placed["slot"] is None and row["code"] == "command"
        assert rig.sched.waiting_reason(entry, 0.0) == (
            "it is a command, not pytest, and no worker allows commands for workspace claunch")
        # No pytest baseline is asked of a command.
        rig.sched._note_demand(entry)
        assert rig.sched._demand == {}
        _allow_commands(rig, rec)
        # Allowed: it goes there without a baseline of the platform.
        assert rig.sched.place(entry)["slot"] == rec["worker_id"]
        assert rig.sched.waiting_reason(entry, 0.0) is None

    asyncio.run(run())


def test_a_command_runs_on_the_worker_and_its_exit_comes_back(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        other = rig.worker("w0", platform=WINDOWS, baseline=False)
        rec = rig.worker(platform=WINDOWS, baseline=False)
        _allow_commands(rig, rec)
        answer = await rig.window.acquire("targeted", session=None, pid=os.getpid(), wait=30,
                                          borrow=_command_info(rig, ("node", "--test")))
        assert answer["borrowed"]["machine"] == "pool"
        await rig.sched.run_once()
        # The worker that does not allow commands is never handed the job.
        assert await _claim(rig, other) is None
        lease = await _claim(rig, rec)
        job = lease["job"]
        assert job["command"] == ["node", "--test"] and job["args"] == []
        assert _result(rig, rec, lease, outcome="failed", code=3, junit=None)["accepted"]
        done = await rig.window.await_entry(answer["grant_id"], wait=1)
        return done["remote"]

    remote = asyncio.run(run())
    assert remote["exit_code"] == 3 and remote["argv"] == ["node", "--test"]
    assert remote["machine"] == "pool:w1"


def test_a_pytest_window_run_is_a_pytest_job_that_needs_the_baseline(tmp_path, repo):
    """``claunch window run -- uv run --no-sync pytest ...`` (claunch-i5bqz.38):
    the request is a pytest job, not a command. A worker of a platform whose
    baseline is not ready takes none of it, whether or not the worker allows
    commands; a worker whose baseline is ready takes it with the pytest
    arguments and no ``command``."""
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone)
        rec = rig.worker(platform=WINDOWS, baseline=False)
        info = test_window.command_borrow_info(
            ["uv", "run", "--no-sync", "pytest", "tests/test_ok.py", "-q"], cwd=rig.top)
        info["ref"] = pool_ref.make(rig.top, pool_ref.new_token())
        assert "command" not in info and info["pytest_args"] == ["tests/test_ok.py", "-q"]
        entry = {"grant_id": "g-pytest", "cls": "targeted", "instance": rig.sched.instance,
                 "borrow_info": info}
        assert not rig.sched.is_command(entry)
        assert rig.sched.ineligible(entry) is None
        placed = rig.sched.place(entry)
        row = next(r for r in placed["slots"] if r["slot"] == rec["worker_id"])
        assert placed["slot"] is None and row["code"] == "baseline"
        # Allowing commands changes nothing for it (as a command it would
        # have gone there without a baseline); once the baseline is ready a
        # worker that does not allow commands takes it too.
        _allow_commands(rig, rec)
        assert rig.sched.place(entry)["slot"] is None
        _allow_commands(rig, rec, allow=False)
        rig.seed_baseline(WINDOWS)
        assert rig.sched.place(entry)["slot"] == rec["worker_id"]
        job = rig.sched.job_for(entry, 1, "refs/pool/x", slot=rec["worker_id"])
        assert "command" not in job and job["args"] == ["tests/test_ok.py", "-q"]
        assert not (job.get("origin") or {}).get("judge")  # d-targeted-gate

    asyncio.run(run())


def test_a_pytest_window_run_under_an_environment_uv_option_stays_here(tmp_path, repo):
    clone, _ = repo
    rig = Rig(tmp_path, clone)
    info = _command_info(rig, ("uv", "run", "--extra", "test", "pytest", "-q"))
    entry = {"grant_id": "g-env", "cls": "targeted", "instance": rig.sched.instance,
             "borrow_info": info}
    why = rig.sched.ineligible(entry)
    assert why.startswith("its command cannot run on another machine: pytest with uv option --extra")
    assert "runs locally" in why


def test_the_daemon_takes_an_empty_argument_and_refuses_an_empty_program(tmp_path, repo):
    # The same shape the worker checks (claunch-i5bqz.37): ``pytest -m ''``
    # is an ordinary command, and a command with no program name is not.
    clone, _ = repo
    rig = Rig(tmp_path, clone)
    base = {"kind": "targeted", "workspace": "claunch", "commit": "c" * 40,
            "tree": "t" * 40, "origin": {"grant_id": "g-empty"}}
    job_id = rig.pool.offer({**base, "job_id": "j-empty-arg",
                             "command": ["uv", "run", "pytest", "-q", "-m", ""]})
    assert rig.pool.jobs[job_id]["command"] == ["uv", "run", "pytest", "-q", "-m", ""]
    with pytest.raises(ValueError, match="non-empty list of strings"):
        rig.pool.offer({**base, "job_id": "j-no-program", "command": ["", "-m", "x"]})


def test_a_command_that_names_this_machine_stays_here(tmp_path, repo):
    clone, _ = repo
    rig = Rig(tmp_path, clone)
    info = _command_info(rig, ("node", str(tmp_path / "elsewhere.js")))
    entry = {"grant_id": "g-x", "cls": "targeted", "instance": rig.sched.instance,
             "borrow_info": info}
    why = rig.sched.ineligible(entry)
    assert why.startswith("its command cannot run on another machine: ")
    assert "outside the repository" in why


@pytest.mark.parametrize("extra, junit, words", [
    ({"junit_mode": "dropped", "junit_bytes": 5_000_000}, False,
     ["could not send its junit report", "5000000 bytes", "lease log"]),
    ({}, False, ["sent no junit report", "predates junit_mode"]),
    ({"junit_mode": "minimal", "junit_bytes": 5_000_000}, False,
     ["junit report (minimal) that does not parse"]),
])
def test_a_baseline_without_a_junit_says_why_by_what_the_worker_reported(
        tmp_path, repo, extra, junit, words):
    """claunch-i5bqz.44: the retry reason tells a report the worker could not
    send (with its size) from one that does not parse, and a worker from
    before the ``junit_mode`` field is named as such."""
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, max_attempts=1)
        rec = rig.worker(platform=LINUX, baseline=False)
        await _sweep(rig)
        await rig.sched.run_once()
        lease = await _claim(rig, rec)
        _failing_result(rig, rec, lease, failed=["tests/test_ok.py::test_x"], junit=junit, **extra)
        await rig.sched.run_once()
        return rig

    rig = asyncio.run(run())
    reason = rig.sched.baselines.get("claunch", "linux-wsl-py3.12")["run"]["reason"]
    for word in words:
        assert word in reason


def test_a_failed_only_sweep_result_leaves_now_passing_as_it_was(tmp_path, repo, caplog):
    """The passed testcases are not in a ``failed-only`` report, so no listed
    test can be marked passing from it; what was marked stays marked."""
    clone, _ = repo
    known, other = "tests/test_ok.py::test_ok", "tests/test_ok.py::test_unix"

    async def run():
        rig = Rig(tmp_path, clone)
        rig.seed_baseline(LINUX, {known: "failure", other: "failure"})
        rig.sched.baselines.mark_passing("claunch", "linux-wsl-py3.12", [known],
                                         commit="c" * 40, worker="w0")
        rec = rig.worker(platform=LINUX)
        gid, lease = await _lent_sweep(rig, rec)
        _failing_result(rig, rec, lease, failed=[other], passed=[], junit_mode="failed-only",
                        junit_bytes=5_000_000)
        await rig.sched.run_once()
        return rig

    with caplog.at_level("INFO", logger="claunch.daemon.pool_scheduler"):
        rig = asyncio.run(run())
    ready = rig.sched.baselines.ready("claunch", "linux-wsl-py3.12")
    assert list(ready["now_passing"]) == [known] and ready["now_passing"][known]["worker"] == "w0"
    assert "failed testcases only: now_passing not updated" in caplog.text
    # A person reading GET /api/pool/baselines sees that the list stands still.
    stalled = pool_baseline.view(rig.sched.baselines.get("claunch", "linux-wsl-py3.12"))[
        "now_passing_stalled"]
    assert stalled is not None and stalled["at"] and "worker" in stalled


# ---- a checkout that fails the same way (claunch-efwmg) ------------------------ #

LFS_ERROR = ("git worktree add --detach C:\\slots\\claunch\\2\\checkout abc: fatal: "
             "x.uasset: smudge filter lfs failed")


def _checkout_failed(rig, rec, lease):
    rig.pool.release(rec, lease["lease_id"], {
        "protocol": 1, "reason": "checkout failed 2 time(s) with the same error",
        "checkout_failed": {"error": LFS_ERROR, "attempts": 2}})


def test_a_checkout_failed_lease_has_the_request_run_here_at_once(tmp_path, repo):
    """Not given back to the queue for another worker or another attempt: the
    request runs here, with the error as the reason."""
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, max_attempts=5)
        one = rig.worker("w1")
        held = await rig.window.acquire("sweep", session=None, pid=os.getpid())  # keeps it queued
        gid = (await _sweep(rig))["grant_id"]
        await rig.sched.run_once()
        lease = await _claim(rig, one)
        rig.worker("w2")  # free, and still not offered the request
        _checkout_failed(rig, one, lease)
        await rig.sched.run_once()
        assert rig.pool.leases[lease["lease_id"]]["state"] == "checkout-failed"
        assert rig.pool.list_leases()["jobs"] == []
        assert rig.sched.attempts.get(gid, 0) == 0
        entry = _entry(rig, gid)
        assert entry["pool"]["refused"] == f"the checkout failed on worker w1: {LFS_ERROR}"
        assert entry.get("borrow") is None  # waits to run here
        rig.window.release(held["grant_id"])
        [cool] = rig.sched.cooldowns
        assert cool["worker_id"] == one["worker_id"] and cool["workspace"] == "claunch"
        assert cool["commit"] == lease["job"]["commit"] and cool["error"] == LFS_ERROR

    asyncio.run(run())


def test_the_worker_takes_no_request_of_that_commit_until_the_cooldown_ends(tmp_path, repo):
    clone, _ = repo

    async def run():
        rig = Rig(tmp_path, clone, max_attempts=5, checkout_fail_cooldown=600.0)
        one = rig.worker("w1")
        first = (await _sweep(rig))["grant_id"]
        await rig.sched.run_once()
        lease = await _claim(rig, one)
        _checkout_failed(rig, one, lease)
        await rig.sched.run_once()
        rig.window.release(first)
        # A later request of the same commit, with the window busy so the pool
        # would take it: it waits, and says why.
        await rig.window.acquire("sweep", session=None, pid=os.getpid())
        entry = {"grant_id": "g-later", "borrow_info": rig.info()}
        placed = rig.sched.place(entry)
        assert placed["slot"] is None
        row = next(r for r in placed["slots"] if r["slot"] == one["worker_id"])
        assert row["code"] == "checkout-failed" and LFS_ERROR in row["why"]
        why = rig.sched.waiting_reason(entry, rig.clock())
        assert why.startswith("the checkout of this commit failed on worker w1") and LFS_ERROR in why
        assert one["worker_id"] in rig.sched.job_for(entry, 1, "r")["exclude_workers"]
        # The cooldown ends: the worker takes it again.
        rig.clock.offset += 601
        assert rig.sched.place(entry)["slot"] == one["worker_id"]
        assert rig.sched.cooldowns == []

    asyncio.run(run())


def test_the_cooldown_is_per_commit(tmp_path, repo):
    clone, _ = repo
    rig = Rig(tmp_path, clone)
    rig.sched.cool("w-1", "claunch", "a" * 40, "fatal: x")
    assert set(rig.sched.cooled("claunch", "a" * 40)) == {"w-1"}
    assert rig.sched.cooled("claunch", "b" * 40) == {}
    assert rig.sched.cooled("other", "a" * 40) == {}


def test_the_cooldown_survives_a_scheduler_restart(tmp_path, repo):
    clone, _ = repo
    rig = Rig(tmp_path, clone)
    rig.sched.cool("w-1", "claunch", "a" * 40, "fatal: x")
    again = rig.scheduler()
    assert set(again.cooled("claunch", "a" * 40)) == {"w-1"}


def test_the_cooldown_setting_is_read_with_its_default():
    assert pool_scheduler.settings({})["checkout_fail_cooldown"] == 3600.0
    assert pool_scheduler.settings({"daemon": {"pool_checkout_fail_cooldown": 30}})["checkout_fail_cooldown"] == 30


# ---- the remote per workspace and the pushed URL (claunch-r1u0c) ----------- #

def _second_remote(tmp_path, clone, name="ncsoft") -> Path:
    """Another bare repository, a remote ``name`` of the clone."""
    other = tmp_path / f"{name}.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(other)], check=True)
    _git(clone, "remote", "add", name, str(other))
    return other


def test_pool_remotes_sends_a_workspace_to_its_own_remote(tmp_path, repo):
    clone, bare = repo
    other = _second_remote(tmp_path, clone)

    async def run():
        rig = Rig(tmp_path, clone, remotes={"claunch": "ncsoft"})
        rec = rig.worker()
        answer = await _sweep(rig)
        await rig.sched.run_once()
        job = (await _claim(rig, rec))["job"]
        assert _pool_refs(other) == [job["ref"]] and _pool_refs(bare) == []
        rig.sched.give_back(answer["grant_id"], "test")
        await rig.sched._collect()
        return job

    job = asyncio.run(run())
    assert job["push"] == {"remote": "ncsoft", "url": str(other)}
    assert _pool_refs(other) == []  # deleted from where it was pushed


def test_a_workspace_without_an_entry_takes_origin(tmp_path, repo):
    clone, bare = repo
    other = _second_remote(tmp_path, clone)

    async def run():
        rig = Rig(tmp_path, clone, remotes={"elsewhere": "ncsoft"})
        rec = rig.worker()
        await _sweep(rig)
        await rig.sched.run_once()
        return (await _claim(rig, rec))["job"]

    job = asyncio.run(run())
    assert _pool_refs(bare) == [job["ref"]] and _pool_refs(other) == []
    assert job["push"] == {"remote": "origin", "url": str(bare)}


def test_the_orphan_sweep_reads_each_workspace_at_its_remote(tmp_path, repo):
    clone, bare = repo
    other = _second_remote(tmp_path, clone)
    head = _git(clone, "rev-parse", "HEAD")
    _git(clone, "push", "-q", "ncsoft", f"{head}:refs/claunch/pool/stray.1")
    rig = Rig(tmp_path, clone, remotes={"claunch": "ncsoft"})
    rig.sched._candidate_tops = lambda: [(str(clone), "claunch")]
    rows = asyncio.run(rig.sched.refs_state())["refs"]
    remote_rows = [r for r in rows if r["where"] == "remote" and r["ref"]]
    assert [(r["ref"], r["remote"]) for r in remote_rows] == [("refs/claunch/pool/stray.1", "ncsoft")]
    out = asyncio.run(rig.sched.cleanup_refs(None, apply=True))
    assert [r["ref"] for r in out["deleted"]] == ["refs/claunch/pool/stray.1"]
    assert _pool_refs(other) == []


def test_the_lease_carries_no_credential_of_the_push_url(tmp_path, repo):
    clone, _ = repo
    rig = Rig(tmp_path, clone)
    entry = {"grant_id": "g1", "label": "t", "cls": "targeted",
             "borrow_info": rig.info(("tests/test_ok.py",))}
    job = rig.sched.job_for(entry, 1, "refs/claunch/pool/g1.1", None,
                            {"remote": "origin", "url": "https://u:ghp_tok@h.example/o/r.git"})
    assert job["push"] == {"remote": "origin", "url": "https://h.example/o/r.git"}
    job_id = rig.pool.offer(dict(job, push={"remote": "origin",
                                            "url": "https://ghp_tok@h.example/o/r.git"}))
    assert rig.pool.jobs[job_id]["push"]["url"] == "https://h.example/o/r.git"


def test_the_push_log_line_says_no_credential(tmp_path, repo, caplog):
    clone, bare = repo
    _git(clone, "config", "remote.origin.url", "https://u:ghp_tok@h.example/o/r.git")
    _git(clone, "config", "remote.origin.pushurl", str(bare))
    rig = Rig(tmp_path, clone)
    info = rig.info()
    with caplog.at_level(logging.INFO, logger=pool_scheduler.log.name):
        placed = rig.sched.prepare(info, "g9.1")
    assert placed["url"] == str(bare) and placed["remote"] == "origin"
    assert "ghp_tok" not in caplog.text


def test_an_unknown_pool_remotes_key_is_warned_about_once(tmp_path, repo, caplog):
    clone, _ = repo
    rig = Rig(tmp_path, clone, remotes={"claunch": "ncsoft", "claude_launcher": "ncsoft",
                                        "*": "origin"})
    with caplog.at_level(logging.WARNING, logger=pool_scheduler.log.name):
        assert rig.sched.warn_unknown_remote_keys({"claunch", "shelter"}) == ["claude_launcher"]
        assert rig.sched.warn_unknown_remote_keys({"claunch", "shelter"}) == []
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 1 and "'claude_launcher'" in warned[0] and "claunch, shelter" in warned[0]


def test_pool_remotes_reads_only_text_pairs():
    assert pool_scheduler._remotes({"a": "r", "b": "", "": "r", "c": 3, " d ": " s "}) \
        == {"a": "r", "d": "s"}
    assert pool_scheduler._remotes(["a"]) == {} and pool_scheduler._remotes(None) == {}


def test_a_workspace_entry_wins_over_star_and_star_over_origin(tmp_path, repo):
    clone, _ = repo
    rig = Rig(tmp_path, clone, remotes={"claunch": "ncsoft", "*": "upstream"})
    assert rig.sched.remote_for("claunch") == "ncsoft"
    assert rig.sched.remote_for("shelter") == "upstream"
    rig.cfg["remotes"] = {"claunch": "ncsoft"}
    assert rig.sched.remote_for("shelter") == "origin"
    rig.cfg["remotes"] = {}
    assert rig.sched.remote_for("claunch") == "origin"


def test_a_star_entry_sends_an_unnamed_workspace_there(tmp_path, repo):
    clone, bare = repo
    other = _second_remote(tmp_path, clone)

    async def run():
        rig = Rig(tmp_path, clone, remotes={"elsewhere": "origin", "*": "ncsoft"})
        rec = rig.worker()
        await _sweep(rig)
        await rig.sched.run_once()
        return (await _claim(rig, rec))["job"]

    job = asyncio.run(run())
    assert _pool_refs(other) == [job["ref"]] and _pool_refs(bare) == []
    assert job["push"] == {"remote": "ncsoft", "url": str(other)}


def test_a_star_that_is_not_origin_answers_a_workspace_with_no_name(tmp_path, repo):
    """Review (s1433-bl): the plan and the default-remote fallbacks ask with
    no workspace name; a ``*`` other than origin is what they get."""
    clone, _ = repo
    assert pool_scheduler.remote_of({"*": "upstream"}, None) == "upstream"
    assert pool_scheduler.remote_of({"*": "upstream"}, "") == "upstream"
    assert pool_scheduler.remote_of({"claunch": "ncsoft"}, None) == "origin"
    rig = Rig(tmp_path, clone, remotes={"claunch": "ncsoft", "*": "upstream"})
    assert rig.sched.remote_for(None) == "upstream"


def test_the_default_branch_is_read_at_the_workspace_remote(tmp_path, repo):
    """Review (s1433-bl): a baseline's commit is the tip of the workspace's
    own remote, not of origin."""
    clone, _ = repo
    _second_remote(tmp_path, clone)
    origin_tip = _git(clone, "rev-parse", "refs/remotes/origin/master")
    _git(clone, "switch", "-q", "-c", "elsewhere")
    other_tip = _commit(clone, "tests/test_other.py", "def test_o():\n    pass\n")
    _git(clone, "push", "-q", "ncsoft", "HEAD:refs/heads/master")
    _git(clone, "fetch", "-q", "ncsoft")
    assert other_tip != origin_tip
    rig = Rig(tmp_path, clone, remotes={"claunch": "ncsoft", "*": "origin"})
    assert rig.sched.default_branch(rig.top, "claunch") == ("master", other_tip)
    assert rig.sched.default_branch(rig.top, "shelter") == ("master", origin_tip)
