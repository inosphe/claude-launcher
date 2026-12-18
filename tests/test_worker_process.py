"""The ``claunch worker`` process against real pool daemons (claunch-i5bqz.2).

The daemons are ``worker_pool.install`` on an aiohttp app bound to a local
TCP port (``tests/_pool_daemon.py``); the worker talks to them over HTTP as it
would on a LAN. Every launcher home involved is the test's own (the autouse
``home`` fixture, plus a second home for the separate-process worker)."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from claude_launcher import worker_config as wc
from claude_launcher import worker_lease as wl
from claude_launcher import worker_policy as wp
from claude_launcher import worker_process as wproc
from claude_launcher import worker_status as ws
from claude_launcher import worker_transport as wt

from _pool_daemon import PoolDaemon, make_repo, until

PLATFORM = {"os": "linux", "wsl": False, "arch": "x86_64", "python": "3.12.1"}
IDLE = wp.Reading(cpu_pct=1.0, mem_available_mb=64000.0, idle_seconds=None, cpus=8)


@pytest.fixture(autouse=True)
def fast_enrollment(monkeypatch):
    """Ask for the approval verdict every 0.2 s instead of every 15 s.

    Before approval a daemon names no interval, so a worker asks
    ``/pool/register/status`` every ``DEFAULT_INTERVAL`` (15 s); each test
    then waited up to 15 s after ``approve_all`` (claunch-g0c9c MEASURED:
    15.0-16.9 s in 11 of 14 tests). The product default is unchanged; the
    separate-process test below still runs with it."""
    monkeypatch.setattr(wproc, "DEFAULT_INTERVAL", 0.2)


def write_config(file: Path, daemons: dict, *, repo: Path = None, **fields) -> dict:
    cfg = wc.defaults()
    cfg.update({"mode": "dedicated", "budget": {"total": 2, "sweep_width": 2, "targeted_width": 1}})
    cfg.pop("workspaces", None)
    cfg.update(fields)
    cfg["daemons"] = daemons
    if repo is None:
        # The daemon offers a "ws" job only to a worker that names the workspace.
        cfg.setdefault("workspaces", {"ws": {"path": str(file.parent)}})
    else:
        cfg["workspaces"] = {"ws": {"path": str(repo), "python": sys.executable,
                                    "setup": [sys.executable, "-c", "pass"]}}
    wc.save(wc.normalize(cfg), file)
    return cfg


class Recorder:
    """Wraps a transport and records every call path, per daemon."""

    def __init__(self) -> None:
        self.calls = []

    def factory(self, key, entry):
        inner = wt.LanTransport(entry["url"])
        calls = self.calls

        class T:
            kind = "lan"

            async def call(self, path, body, *, token=None, timeout=wt.CALL_TIMEOUT):
                calls.append((key, path))
                return await inner.call(path, body, token=token, timeout=timeout)

            async def close(self):
                await inner.close()

        return T()

    def paths(self, key=None):
        return [p for k, p in self.calls if key is None or k == key]


#: Free disk the tests report unless they say otherwise: far above the
#: default min_free_disk_mb, so the machine's own disk decides nothing.
PLENTY_DISK = (10 ** 7, "X:\\")


def make_worker(tmp_path, *, recorder=None, lease_factory=wl.LeaseRun, **kw):
    kw.setdefault("disk", lambda: PLENTY_DISK)
    return wproc.WorkerProcess(
        "w1", config_file=tmp_path / "wcfg" / "config.json",
        status_file=tmp_path / "wcfg" / "status.json",
        measure=lambda: IDLE, platform=PLATFORM,
        transport_for=recorder.factory if recorder else None,
        lease_factory=lease_factory, lease_wait=1, short_wait=1, idle_pause=0.1, **kw)


def job(sha, tree, **extra):
    return {"kind": "targeted", "workspace": "ws", "commit": sha, "tree": tree,
            "files": ["tests/test_ok.py", "tests/test_bad.py"], **extra}


async def run_worker(worker):
    task = asyncio.ensure_future(worker.run())
    return task


async def finish(worker, task, *daemons):
    worker.stop()
    await asyncio.wait_for(task, 30)
    for d in daemons:
        await d.stop()


# --------------------------------------------------------------------------- #
# the whole path over LAN
# --------------------------------------------------------------------------- #

def test_register_approve_lease_result_in_process(tmp_path):
    """register -> approve -> lease -> pytest in a detached checkout -> result,
    and the checkout is gone afterwards."""
    repo, sha, tree = make_repo(tmp_path)

    async def scenario():
        d = await PoolDaemon(tmp_path / "d1").start()
        write_config(tmp_path / "wcfg" / "config.json", {"d1": {"url": d.url}}, repo=repo)
        rec = Recorder()
        worker = make_worker(tmp_path, recorder=rec)
        task = await run_worker(worker)
        await until(lambda: d.workers(), "registration")
        assert d.workers()[0]["status"] == "pending"
        # Nothing is asked for before approval.
        assert "/pool/lease" not in rec.paths()
        d.approve_all()
        job_id = d.pool.offer(job(sha, tree))
        await until(lambda: d.pool.pending_results(), "a result", timeout=60)
        result = d.pool.result_body(job_id)
        heartbeat = d.workers()[0]
        await finish(worker, task, d)
        return result, heartbeat, rec

    result, heartbeat, rec = asyncio.run(scenario())
    assert result["outcome"] == "failed" and result["exit_code"] == 1
    assert result["counts"] == {"passed": 2, "failed": 1, "skipped": 0, "errors": 0}
    assert result["commit"] == sha and result["tree"] == tree
    assert result["platform"] == PLATFORM
    assert "test_bad" in result["output_tail"]
    # The lease's own work directory is gone; its checkout stays as the
    # workspace's slot (claunch-i5bqz.41) and is the only worktree left.
    listing = subprocess.run(["git", "-C", str(repo), "worktree", "list"],
                             capture_output=True, text=True).stdout
    assert "runs" not in listing and "slots/ws/1/checkout" in listing
    # The worker's token and state went into its own settings file.
    saved = wc.load(tmp_path / "wcfg" / "config.json")["daemons"]["d1"]
    assert saved["status"] == "approved" and saved["token"] and saved["worker_id"]
    # Heartbeat fields (and the .6 contract fields).
    assert heartbeat["policy_state"]["input_idle_signal"] is False
    assert heartbeat["policy_state"]["eligible"] is True
    assert {"/pool/register", "/pool/register/status", "/pool/heartbeat",
            "/pool/lease", "/pool/config/result"} - set(rec.paths()) == {"/pool/config/result"}


def test_a_separate_worker_process_serves_the_daemon_over_lan(tmp_path):
    """``claunch worker run`` as its own process, with its own launcher home."""
    repo, sha, tree = make_repo(tmp_path)
    worker_home = tmp_path / "worker-home"
    worker_home.mkdir()

    async def scenario():
        d = await PoolDaemon(tmp_path / "d1").start()
        cfg_file = worker_home / "worker" / "config.json"
        write_config(cfg_file, {"d1": {"url": d.url}}, repo=repo, name="sep")
        env = dict(os.environ)
        env["CLAUDE_LAUNCHER_HOME"] = str(worker_home)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(Path(wc.__file__).resolve().parents[1])] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c",
            "import sys; from claude_launcher.cli import main; sys.exit(main(['worker', 'run']))",
            env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            await until(lambda: d.workers(), "registration", timeout=30)
            assert d.workers()[0]["name"] == "sep"
            d.approve_all()
            job_id = d.pool.offer(job(sha, tree, files=["tests/test_ok.py"]))
            await until(lambda: d.pool.pending_results(), "a result", timeout=90)
            status = ws.read(worker_home / "worker" / "status.json")
            result = d.pool.result_body(job_id)
        finally:
            proc.terminate()
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), 30)
            except asyncio.TimeoutError:
                proc.kill()
                out, _ = await proc.communicate()
            await d.stop()
        return result, status, proc.returncode, out.decode(errors="replace")

    result, status, code, out = asyncio.run(scenario())
    assert result["outcome"] == "passed", out
    assert result["counts"]["passed"] == 2
    assert status["worker"] == "sep" and status["daemons"]["d1"]["status"] == "approved"
    # SIGTERM shuts it down and it takes its status file with it. On Windows
    # ``terminate()`` is TerminateProcess: the worker is ended without running
    # any shutdown, so neither holds there (claunch-jtiaw.1.1.4).
    if os.name != "nt":
        assert not (worker_home / "worker" / "status.json").exists(), out
        assert code == 0, out


# --------------------------------------------------------------------------- #
# two daemons
# --------------------------------------------------------------------------- #

def test_one_worker_serves_two_daemons(tmp_path):
    repo, sha, tree = make_repo(tmp_path)

    async def scenario():
        a = await PoolDaemon(tmp_path / "a", name="a").start()
        b = await PoolDaemon(tmp_path / "b", name="b").start()
        write_config(tmp_path / "wcfg" / "config.json",
                     {"a": {"url": a.url}, "b": {"url": b.url}}, repo=repo)
        rec = Recorder()
        worker = make_worker(tmp_path, recorder=rec)
        task = await run_worker(worker)
        await until(lambda: a.workers() and b.workers(), "both registrations")
        a.approve_all()
        b.approve_all()
        ja = a.pool.offer(job(sha, tree, files=["tests/test_ok.py"]))
        jb = b.pool.offer(job(sha, tree, files=["tests/test_ok.py"]))
        await until(lambda: a.pool.pending_results() and b.pool.pending_results(),
                    "a result from each daemon", timeout=90)
        out = a.pool.result_body(ja), b.pool.result_body(jb)
        await finish(worker, task, a, b)
        return out, rec

    (ra, rb), rec = asyncio.run(scenario())
    assert ra["outcome"] == rb["outcome"] == "passed"
    # Each daemon was asked, and with the short wait (several approved).
    assert rec.paths("a").count("/pool/lease") >= 1 and rec.paths("b").count("/pool/lease") >= 1


# --------------------------------------------------------------------------- #
# budget
# --------------------------------------------------------------------------- #

class HeldLease:
    """A lease run that holds its slot until released by the test."""

    instances = []

    def __init__(self, lease, *, post, workspace, width, platform, **_):
        self.lease = lease
        self.kind = (lease.get("job") or {}).get("kind")
        self.phase = "testing"
        self.post = post
        self.gate = asyncio.Event()
        self.cancelled = False
        HeldLease.instances.append(self)

    def pids(self):
        return []

    async def run(self):
        try:
            await self.gate.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        await self.post(f"/pool/lease/{self.lease['lease_id']}/result",
                        {"protocol": 1, "outcome": "passed", "exit_code": 0, "platform": PLATFORM,
                         "commit": self.lease["job"]["commit"], "tree": self.lease["job"]["tree"],
                         "duration": 0.1, "counts": None, "output_tail": "", "junit": None,
                         "origin": {}})
        return "accepted"


def test_affordable_kinds_follow_the_free_budget():
    b = wp.Budget(total=4, sweep_width=3, targeted_width=1)
    assert wproc.affordable_kinds(b, 0) == ["sweep", "shard", "targeted"]
    assert wproc.affordable_kinds(b, 2) == ["targeted"]
    assert wproc.affordable_kinds(b, 4) == []
    assert wproc.lease_width("shard", b) == 3 and wproc.lease_width("targeted", b) == 1


def test_a_full_budget_asks_for_nothing_and_heartbeats_go_on(tmp_path):
    HeldLease.instances = []

    async def scenario():
        d = await PoolDaemon(tmp_path / "d1").start()
        write_config(tmp_path / "wcfg" / "config.json", {"d1": {"url": d.url}},
                     budget={"total": 1, "sweep_width": 1, "targeted_width": 1})
        rec = Recorder()
        worker = make_worker(tmp_path, recorder=rec, lease_factory=HeldLease)
        task = await run_worker(worker)
        await until(lambda: d.workers(), "registration")
        d.approve_all()
        d.pool.offer({"kind": "targeted", "workspace": "ws", "commit": "a" * 40, "tree": "b" * 40})
        d.pool.offer({"kind": "targeted", "workspace": "ws", "commit": "c" * 40, "tree": "d" * 40})
        await until(lambda: HeldLease.instances, "the first lease")
        leases_before = rec.paths().count("/pool/lease")
        beats_before = rec.paths().count("/pool/heartbeat")
        # The daemon asks for 0.3 s; the worker keeps at least 1 s between beats,
        # so two more beats span at least ~1 s of a full budget (the first may
        # leave right after the count).
        await until(lambda: rec.paths().count("/pool/heartbeat") >= beats_before + 2,
                    "two more heartbeats")
        leases_after = rec.paths().count("/pool/lease")
        beats_after = rec.paths().count("/pool/heartbeat")
        decision = worker.decision
        status = ws.read(tmp_path / "wcfg" / "status.json")
        # Once the slot frees, the second job is taken.
        HeldLease.instances[0].gate.set()
        await until(lambda: len(HeldLease.instances) == 2, "the second lease")
        HeldLease.instances[1].gate.set()
        await until(lambda: len(d.pool.pending_results()) == 2, "both results")
        await finish(worker, task, d)
        return leases_before, leases_after, beats_before, beats_after, decision, status

    lb, la, bb, ba, decision, status = asyncio.run(scenario())
    assert la == lb, "no lease request while the budget is full"
    assert ba >= bb + 2, "heartbeats go on while the budget is full"
    assert decision.code == "budget_full"
    assert status["active_workers"] == 1 and status["decision"]["code"] == "budget_full"
    assert status["leases"][0]["daemon"] == "d1"


# --------------------------------------------------------------------------- #
# release: SHA missing, tree mismatch
# --------------------------------------------------------------------------- #

def _pre_exclusion(pool):
    """Make ``pool`` match jobs the way a daemon from before claunch-i5bqz.8
    did: a released job goes back to the worker that released it."""
    match = pool._match

    def legacy(rec, kinds, workspaces):
        saved = {j: pool.jobs[j].pop("exclude_workers", None) for j in pool._queue}
        try:
            return match(rec, kinds, workspaces)
        finally:
            for j, value in saved.items():
                if value is not None:
                    pool.jobs[j]["exclude_workers"] = value

    pool._match = legacy


def _released_with(tmp_path, make_job, legacy=False):
    repo, sha, tree = make_repo(tmp_path)

    def released():
        return [dict(lease) for lease in d.pool.leases.values() if lease["state"] == "released"]

    async def scenario():
        nonlocal d
        d = await PoolDaemon(tmp_path / "d1").start()
        if legacy:
            _pre_exclusion(d.pool)
        write_config(tmp_path / "wcfg" / "config.json", {"d1": {"url": d.url}}, repo=repo)
        rec = Recorder()
        worker = make_worker(tmp_path, recorder=rec)
        task = await run_worker(worker)
        await until(lambda: d.workers(), "registration")
        d.approve_all()
        job_id = d.pool.offer(make_job(sha, tree))
        if legacy:
            # The old daemon hands the released job straight back to this
            # worker; the worker releases it again without another fetch.
            await until(lambda: len(released()) >= 3,
                        "the job to be released and handed back", timeout=60)
        else:
            await until(lambda: released(), "the job to be released", timeout=60)
            # Several lease rounds pass without the job coming back to the
            # worker that released it: three more lease requests are sent (the
            # Recorder counts at sending, so two of them have been answered).
            asked = rec.paths().count("/pool/lease")
            await until(lambda: rec.paths().count("/pool/lease") >= asked + 3,
                        "three more lease rounds")
        ended = released()
        state = dict(d.pool.jobs[job_id])
        worker_id = d.workers()[0]["worker_id"]
        held = dict(worker.released)
        d.pool.withdraw(job_id)
        await finish(worker, task, d)
        return ended, held, job_id, repo, state, worker_id

    d = None
    return asyncio.run(scenario())


def test_a_missing_commit_is_released_and_not_handed_back(tmp_path):
    ended, _, _, _, state, worker_id = _released_with(
        tmp_path, lambda sha, tree: job("f" * 40, tree))
    assert len(ended) == 1 and ended[0]["reason"].startswith("commit not available")
    assert state["state"] == "queued" and state["exclude_workers"] == [worker_id]


def test_a_tree_mismatch_is_released_and_the_slot_is_kept_for_the_next_lease(tmp_path):
    ended, _, _, repo, state, worker_id = _released_with(
        tmp_path, lambda sha, tree: job(sha, "e" * 40))
    assert len(ended) == 1 and ended[0]["reason"].startswith("tree mismatch")
    assert state["exclude_workers"] == [worker_id]
    listed = subprocess.run(["git", "-C", str(repo), "worktree", "list"],
                            capture_output=True, text=True).stdout
    # The repository and the workspace's slot; no throwaway checkout is left.
    assert len(listed.strip().splitlines()) == 2 and "runs" not in listed


def test_a_daemon_before_the_exclusion_gets_the_job_back_without_a_fetch(tmp_path):
    """RELEASE_COOLDOWN: kept for daemons from before claunch-i5bqz.8."""
    ended, held, job_id, _, _, _ = _released_with(
        tmp_path, lambda sha, tree: job("f" * 40, tree), legacy=True)
    assert ended[0]["reason"].startswith("commit not available")
    assert all("a moment ago" in lease["reason"] for lease in ended[1:])
    assert ("d1", job_id) in held


# --------------------------------------------------------------------------- #
# the daemon goes away during a run
# --------------------------------------------------------------------------- #

def test_a_daemon_gone_during_a_run_stops_the_run(tmp_path):
    HeldLease.instances = []

    async def scenario():
        d = await PoolDaemon(tmp_path / "d1").start()
        write_config(tmp_path / "wcfg" / "config.json", {"d1": {"url": d.url}})
        worker = make_worker(tmp_path, recorder=Recorder(), lease_factory=HeldLease,
                             disconnect_after=0.8)
        task = await run_worker(worker)
        await until(lambda: d.workers(), "registration")
        d.approve_all()
        d.pool.offer({"kind": "targeted", "workspace": "ws", "commit": "a" * 40, "tree": "b" * 40})
        await until(lambda: HeldLease.instances, "the lease")
        await d.stop()
        await until(lambda: HeldLease.instances[0].cancelled, "the run to stop", timeout=10)
        running = dict(worker.running)
        error = worker.conns["d1"].error
        await finish(worker, task)
        return running, error

    running, error = asyncio.run(scenario())
    assert running == {}
    assert error


# --------------------------------------------------------------------------- #
# settings while running
# --------------------------------------------------------------------------- #

def test_switching_to_disabled_keeps_the_running_lease(tmp_path):
    HeldLease.instances = []
    cfg_file = tmp_path / "wcfg" / "config.json"

    async def scenario():
        d = await PoolDaemon(tmp_path / "d1").start()
        write_config(cfg_file, {"d1": {"url": d.url}})
        rec = Recorder()
        worker = make_worker(tmp_path, recorder=rec, lease_factory=HeldLease)
        task = await run_worker(worker)
        await until(lambda: d.workers(), "registration")
        d.approve_all()
        d.pool.offer({"kind": "targeted", "workspace": "ws", "commit": "a" * 40, "tree": "b" * 40})
        await until(lambda: HeldLease.instances, "the lease")
        # Another process (the CLI, the settings page) turns the worker off.
        wc.update(lambda cfg: {**cfg, "mode": "disabled"}, cfg_file)
        await until(lambda: worker.decision and worker.decision.code == "mode_disabled",
                    "the change to be read")
        d.pool.offer({"kind": "targeted", "workspace": "ws", "commit": "c" * 40, "tree": "d" * 40})
        asked = rec.paths().count("/pool/lease")
        await asyncio.sleep(0.8)
        asked_after = rec.paths().count("/pool/lease")
        still = HeldLease.instances[0].cancelled
        HeldLease.instances[0].gate.set()
        await until(lambda: d.pool.pending_results(), "the running lease's result")
        count = len(HeldLease.instances)
        await finish(worker, task, d)
        return asked, asked_after, still, count

    asked, asked_after, cancelled, count = asyncio.run(scenario())
    assert cancelled is False
    assert asked_after == asked
    assert count == 1


def test_a_remote_change_is_applied_with_the_connection_key_and_answered(tmp_path):
    cfg_file = tmp_path / "wcfg" / "config.json"

    async def scenario():
        d = await PoolDaemon(tmp_path / "d1", name="whatever-the-daemon-calls-itself").start()
        write_config(cfg_file, {"home-daemon": {"url": d.url}})
        rec = Recorder()
        worker = make_worker(tmp_path, recorder=rec)
        task = await run_worker(worker)
        await until(lambda: d.workers(), "registration")
        d.approve_all()
        wid = d.workers()[0]["worker_id"]
        await until(lambda: d.workers()[0].get("last_heartbeat"), "a heartbeat")
        d.pool.request_config(wid, {"set": {"min_free_cpu_pct": 55}})
        await until(lambda: d.pool.workers[wid].get("config_change_last"), "the answer")
        answer = d.pool.workers[wid]["config_change_last"]
        saved = wc.load(cfg_file)
        # The worker owner turns remote edits off: a change that still reaches
        # the worker is refused there and nothing is written.
        wc.update(lambda c: (c["daemons"]["home-daemon"].update(remote_edit=False) or c), cfg_file)
        worker.reload(force=True)
        conn = worker.conns["home-daemon"]
        await worker._apply_change(conn, {"change_id": "c-local", "set": {"min_free_cpu_pct": 10}})
        after = wc.load(cfg_file)
        await finish(worker, task, d)
        return answer, saved, after

    answer, saved, after = asyncio.run(scenario())
    assert answer["status"] == "applied" and answer["reasons"] == []
    assert saved["min_free_cpu_pct"] == 55
    # d2: last_change.by is the worker's key for the daemon, not the daemon's own name.
    assert saved["last_change"]["by"] == "home-daemon"
    assert after["min_free_cpu_pct"] == 55 and after["last_change"] == saved["last_change"]


def test_a_removed_daemon_stops_its_connection(tmp_path):
    cfg_file = tmp_path / "wcfg" / "config.json"

    async def scenario():
        d = await PoolDaemon(tmp_path / "d1").start()
        write_config(cfg_file, {"d1": {"url": d.url}})
        worker = make_worker(tmp_path, recorder=Recorder())
        task = await run_worker(worker)
        await until(lambda: "d1" in worker.conns, "the connection")

        def drop(cfg):
            cfg["daemons"].pop("d1")
            return cfg

        wc.update(drop, cfg_file)
        await until(lambda: "d1" not in worker.conns, "the removal")
        await finish(worker, task, d)

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# relay
# --------------------------------------------------------------------------- #

def test_the_worker_reaches_a_daemon_through_the_relay(tmp_path):
    """The relay path: the daemon is a relay backend, the worker registers its
    own backend ``claunch-worker-<name>`` and calls the daemon by name through
    the relay. No LAN address of the daemon is given to the worker."""
    import socket

    from claude_launcher.daemon.relay_uplink import RelayUplink

    from _relay_exe import find_relay_exe, skip_reason

    exe = find_relay_exe()
    if exe is None:
        pytest.skip(skip_reason())
    token = "pool-backend-token"
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        relay_port = s.getsockname()[1]
    cfg_dir = tmp_path / "relay"
    cfg_dir.mkdir()
    relay = subprocess.Popen(
        [str(exe), "--ws-plain", "--ws-addr", f"127.0.0.1:{relay_port}",
         "--config", str(cfg_dir / "relay.toml"), "--password", "pw",
         "--backend-token", token, "--allow-backend-peering",
         "--web-dir", str(cfg_dir / "noweb")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    repo, sha, tree = make_repo(tmp_path)

    async def scenario():
        d = await PoolDaemon(tmp_path / "d1", name="pooldaemon").start()
        up = RelayUplink(url=f"ws://127.0.0.1:{relay_port}/", token=token, name="pooldaemon",
                         local_host="127.0.0.1", local_port=d.port)
        up_task = asyncio.ensure_future(up.run())
        await until(lambda: up.connected, "the daemon's relay registration")
        write_config(tmp_path / "wcfg" / "config.json", {"far": {"relay": {
            "url": f"ws://127.0.0.1:{relay_port}/", "token": token,
            "backend": "pooldaemon", "verify_tls": False}}}, repo=repo)
        worker = make_worker(tmp_path)
        task = await run_worker(worker)
        try:
            await until(lambda: d.workers(), "registration through the relay", timeout=30)
            d.approve_all()
            job_id = d.pool.offer(job(sha, tree, files=["tests/test_ok.py"]))
            await until(lambda: d.pool.pending_results(), "a result", timeout=90)
            result = d.pool.result_body(job_id)
            rec = d.workers()[0]
            backend = worker._hub.backend_name
            kind = worker.conns["far"].view()["transport"]
            # The logs went the same way (claunch-i5bqz.26.1): the lease's
            # phases by /pool/lease/<id>/log, the worker's own log by
            # /pool/worker-log, both through the relay.
            lid = next(iter(d.pool.leases))
            lease_log = d.pool.lease_log(lid)
            logging.getLogger("claunch.worker").warning("relay log probe")
            await until(lambda: "relay log probe" in d.pool.worker_log(rec["worker_id"])["chunk"]["text"],
                        "the worker log through the relay", timeout=30)
            worker_text = d.pool.worker_log(rec["worker_id"])["chunk"]["text"]
        finally:
            await finish(worker, task)
            up.stop()
            up_task.cancel()
            await asyncio.gather(up_task, return_exceptions=True)
            await d.stop()
        return result, rec, backend, kind, lease_log, worker_text

    try:
        result, rec, backend, kind, lease_log, worker_text = asyncio.run(scenario())
    finally:
        relay.terminate()
        relay.wait(10)
    assert result["outcome"] == "passed"
    assert backend == "claunch-worker-w1" and kind == "relay"
    assert rec["status"] == "approved"
    tails = {t["phase"]: t["text"] for t in lease_log["tails"]}
    assert {"fetching", "checkout", "setup", "testing", "reporting"} <= set(tails)
    assert "-m pytest" in tails["testing"] and "[outcome passed" in tails["reporting"]
    assert "relay log probe" in worker_text


def test_bodies_carry_the_transport_and_the_idle_signal(tmp_path):
    """claunch-i5bqz.6 CONTRACT: ``transport`` on register and heartbeat,
    ``policy_state.input_idle_signal`` on heartbeat."""
    write_config(tmp_path / "wcfg" / "config.json", {
        "lan": {"url": "http://127.0.0.1:9"},
        "far": {"relay": {"url": "ws://127.0.0.1:9/", "token": "t", "backend": "b"}}})
    sent = []

    class Fake:
        def __init__(self, kind):
            self.kind = kind

        async def call(self, path, body, *, token=None, timeout=None):
            sent.append((self.kind, path, body))
            return 202, {"worker_id": "w-1"}

        async def close(self):
            pass

    worker = make_worker(tmp_path)
    worker._transport_for = lambda key, entry: Fake("relay" if "relay" in entry else "lan")
    worker.reload(force=True)

    async def scenario():
        await worker.decide()
        for conn in worker.conns.values():
            await worker._enroll(conn)
        return {k: worker._heartbeat_body(c) for k, c in worker.conns.items()}

    beats = asyncio.run(scenario())
    registers = {kind: body for kind, path, body in sent if path == "/pool/register"}
    assert registers["lan"]["transport"] == "lan" and registers["relay"]["transport"] == "relay"
    assert beats["lan"]["transport"] == "lan" and beats["far"]["transport"] == "relay"
    assert beats["lan"]["policy_state"]["input_idle_signal"] is False  # IDLE has no idle signal
    # The process start time (claunch-i5bqz.29): one value for the whole process,
    # in the registration and in every heartbeat, and a new process picks a new one.
    started = worker._started_iso()
    assert started == datetime.fromtimestamp(worker.started_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert {b["process_started_at"] for b in registers.values()} == {started}
    assert {b["process_started_at"] for b in beats.values()} == {started}
    worker.started_at += 3600
    assert worker._started_iso() != started



# --------------------------------------------------------------------------- #
# free disk (claunch-f4ucp)
# --------------------------------------------------------------------------- #

def _disk_worker(tmp_path, monkeypatch, free, frees_to):
    """A worker whose slots volume has ``free["mb"]`` MiB; pruning sets it to
    ``frees_to`` and records its call."""
    calls = []

    def prune_for_disk(need, say, *, root=None, free=None):
        calls.append(need)
        if frees_to is None:
            return []
        state["mb"] = frees_to
        return [tmp_path / "slot"]

    state = free
    monkeypatch.setattr(wproc.worker_slots, "prune_for_disk", prune_for_disk)
    worker = make_worker(tmp_path, disk=lambda: (state["mb"], "C:\\"))
    worker.reload(force=True)
    return worker, calls


def test_low_disk_prunes_slots_then_takes_the_lease(tmp_path, monkeypatch):
    worker, calls = _disk_worker(tmp_path, monkeypatch, {"mb": 9800.0}, frees_to=20000.0)
    d = asyncio.run(worker.decide())
    assert calls == [15360] and d.accept
    assert worker.disk_doc() == {"free_mb": 20000, "min_free_mb": 15360, "path": "C:\\",
                                 "low": False}


def test_low_disk_with_nothing_to_prune_refuses_with_the_reason(tmp_path, monkeypatch):
    worker, calls = _disk_worker(tmp_path, monkeypatch, {"mb": 9800.0}, frees_to=None)
    d = asyncio.run(worker.decide())
    assert calls == [15360]
    assert (d.accept, d.code, d.reason) == (False, "low_disk", "C:\\ 9800 MB free, needs 15360 MB")
    state = worker.policy_state()
    assert state["code"] == "low_disk" and state["reasons"] == [d.reason]
    assert worker.disk_doc()["low"] is True
    assert worker.status_doc()["disk"]["free_mb"] == 9800


def test_the_disk_is_measured_for_every_decision(tmp_path, monkeypatch):
    """The cached reading (READING_TTL) does not cover disk: a lease that has
    just started may already have written gigabytes."""
    free = {"mb": 50000.0}
    worker, calls = _disk_worker(tmp_path, monkeypatch, free, frees_to=None)
    assert asyncio.run(worker.decide()).accept
    free["mb"] = 100.0
    assert asyncio.run(worker.decide()).code == "low_disk"
    assert calls == [15360]


def test_the_heartbeat_carries_the_disk(tmp_path, monkeypatch):
    worker, _ = _disk_worker(tmp_path, monkeypatch, {"mb": 30000.4}, frees_to=None)
    write_config(tmp_path / "wcfg" / "config.json", {"lan": {"url": "http://127.0.0.1:9"}})
    worker.reload(force=True)
    asyncio.run(worker.decide())
    conn = next(iter(worker.conns.values()))
    assert worker._heartbeat_body(conn)["disk"] == {"free_mb": 30000, "min_free_mb": 15360,
                                                    "path": "C:\\", "low": False}


def test_idle_slots_are_pruned_with_the_configured_days(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(wproc.worker_slots, "prune_idle",
                        lambda days, say, *, root=None: seen.append(days) or [])
    worker = make_worker(tmp_path)
    worker.reload(force=True)
    asyncio.run(worker.prune_idle())
    worker.cfg["slot_idle_days"] = 0
    asyncio.run(worker.prune_idle())
    assert seen == [7.0]


# --------------------------------------------------------------------------- #
# a person stops the lease (claunch-i5bqz.22, docs 4.5a)
# --------------------------------------------------------------------------- #

def test_a_persons_stop_ends_the_run_without_a_result(tmp_path):
    """The daemon's cancel paths, not a new protocol: a lease a person ends
    answers 410 to the worker's next report and lists the lease under the
    heartbeat's cancel, and the worker ends the run (no result posted)."""
    HeldLease.instances = []

    async def scenario():
        d = await PoolDaemon(tmp_path / "d1").start()
        write_config(tmp_path / "wcfg" / "config.json", {"d1": {"url": d.url}})
        rec = Recorder()
        worker = make_worker(tmp_path, recorder=rec, lease_factory=HeldLease)
        task = await run_worker(worker)
        await until(lambda: d.workers(), "registration")
        d.approve_all()
        d.pool.offer({"kind": "targeted", "workspace": "ws", "commit": "a" * 40, "tree": "b" * 40})
        await until(lambda: HeldLease.instances, "the lease")
        lid = HeldLease.instances[0].lease["lease_id"]
        d.pool.intervene(lid, "reject", by="user:cli", reason="wrong machine")
        await until(lambda: HeldLease.instances[0].cancelled, "the run to stop", timeout=10)
        results = [p for p in rec.paths() if p.endswith("/result")]
        await finish(worker, task, d)
        return results, d.pool.leases[lid]["state"]

    results, state = asyncio.run(scenario())
    assert results == []            # a stopped run sends no result
    assert state == "cancelled"
