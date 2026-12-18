"""The test worker pool's registry and routes (claunch-i5bqz.1,
docs/test-worker-pool.md), driven by a fake worker client."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from claude_launcher.daemon import worker_pool
from claude_launcher.daemon.worker_pool import PoolError, WorkerPool

PLATFORM = {"os": "linux", "arch": "x86_64", "wsl": True, "python": "3.12.4"}
SECRET = "s" * 40


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


CFG = {"enabled": True, "heartbeat": 15.0, "lease_timeout": 60.0, "worker_timeout": 60.0}


def _pool(tmp_path, clock=None, **kw) -> WorkerPool:
    return WorkerPool(tmp_path / "pool" / "workers.json", clock=clock or Clock(),
                      daemon_name=lambda: "d1", config=lambda: dict(CFG), **kw)


def _register(pool, name="w1", platform=PLATFORM, secret=SECRET):
    return pool.register({"protocol": 1, "name": name, "platform": dict(platform),
                          "version": "0.1", "workspaces": ["claunch"], "enroll_secret": secret})


def _approved(pool, **kw):
    wid = _register(pool, **kw)["worker_id"]
    pool.approve(wid)
    token = pool.register_status({"protocol": 1, "worker_id": wid,
                                  "enroll_secret": kw.get("secret", SECRET)})["token"]
    rec = pool.authenticate(f"Bearer {token}")
    return wid, token, rec


JOB = {"kind": "sweep", "workspace": "claunch", "commit": "c" * 40, "tree": "t" * 40,
       "args": ["-q"], "origin": {"grant": "g1"}}


def _claim(pool, rec, **body):
    return asyncio.run(pool.claim(rec, {"protocol": 1, "wait": 0, **body}))


# ---- registration, approval, tokens ---------------------------------------- #

def test_register_is_pending_and_secret_is_stored_hashed(tmp_path):
    pool = _pool(tmp_path)
    out = _register(pool)
    assert out["status"] == "pending"
    disk = (tmp_path / "pool" / "workers.json").read_text()
    assert SECRET not in disk
    status = pool.register_status({"protocol": 1, "worker_id": out["worker_id"],
                                   "enroll_secret": SECRET})
    assert status == {"worker_id": out["worker_id"], "status": "pending"}


def test_token_is_redelivered_until_first_use_then_dropped(tmp_path):
    pool = _pool(tmp_path)
    wid = _register(pool)["worker_id"]
    pool.approve(wid)
    ask = {"protocol": 1, "worker_id": wid, "enroll_secret": SECRET}
    first = pool.register_status(ask)["token"]
    # The first answer was lost: the same token comes again.
    assert pool.register_status(ask)["token"] == first
    pool.authenticate(f"Bearer {first}")
    assert "token" not in pool.register_status(ask)
    assert first not in (tmp_path / "pool" / "workers.json").read_text()


def test_wrong_enroll_secret_and_wrong_token_are_refused(tmp_path):
    pool = _pool(tmp_path)
    wid, token, rec = _approved(pool)
    with pytest.raises(PoolError) as exc:
        pool.register_status({"protocol": 1, "worker_id": wid, "enroll_secret": "x" * 40})
    assert (exc.value.status, exc.value.code) == (401, "token_mismatch")
    with pytest.raises(PoolError) as exc:
        pool.authenticate("Bearer not-the-token")
    assert (exc.value.status, exc.value.code) == (401, "token_mismatch")
    with pytest.raises(PoolError) as exc:
        pool.authenticate(None)
    assert exc.value.code == "token_required"


def test_reject_and_revoke(tmp_path):
    pool = _pool(tmp_path)
    wid = _register(pool, name="r1")["worker_id"]
    assert pool.reject(wid)["status"] == "rejected"
    with pytest.raises(PoolError) as exc:
        pool.approve(wid)
    assert (exc.value.status, exc.value.code) == (409, "not_approved")

    wid2, token, rec = _approved(pool, name="r2")
    pool.offer(dict(JOB))
    lease = _claim(pool, rec)
    pool.revoke(wid2)
    with pytest.raises(PoolError) as exc:
        pool.authenticate(f"Bearer {token}")
    assert (exc.value.status, exc.value.code) == (403, "not_approved")
    assert pool.leases[lease["lease_id"]]["state"] == "revoked"
    assert pool.list_leases()["jobs"][0]["state"] == "queued"


def test_register_validation_and_pending_ceiling(tmp_path, monkeypatch):
    pool = _pool(tmp_path)
    for bad, code in [
        ({"protocol": 2}, "protocol_unsupported"),
        ({"name": "bad name"}, "bad_request"),
        ({"enroll_secret": "short"}, "bad_request"),
        ({"platform": {"os": "linux", "arch": "x"}}, "bad_request"),  # no python
        ({"platform": {"os": "beos", "python": "3.12"}}, "bad_request"),
    ]:
        body = {"protocol": 1, "name": "w", "platform": PLATFORM, "enroll_secret": SECRET, **bad}
        with pytest.raises(PoolError) as exc:
            pool.register(body)
        assert exc.value.code == code, bad
    monkeypatch.setattr(worker_pool, "MAX_PENDING", 2)
    _register(pool, name="a")
    _register(pool, name="b")
    with pytest.raises(PoolError) as exc:
        _register(pool, name="c")
    assert (exc.value.status, exc.value.code) == (429, "too_many_pending")


def test_records_survive_a_reload(tmp_path):
    pool = _pool(tmp_path)
    wid, token, rec = _approved(pool)
    again = _pool(tmp_path)
    assert again.authenticate(f"Bearer {token}")["worker_id"] == wid


# ---- heartbeat and liveness ------------------------------------------------ #

def test_heartbeat_records_state_and_liveness(tmp_path):
    clock = Clock()
    pool = _pool(tmp_path, clock)
    wid, token, rec = _approved(pool)
    assert pool.liveness(rec) == "never"
    out = pool.heartbeat(rec, {"protocol": 1, "version": "0.2",
                               "policy_state": {"mode": "workstation", "eligible": False,
                                                "reasons": ["idle"]},
                               "remote_edit": True})
    assert out["interval"] == 15.0 and out["cancel"] == []
    view = pool.list_workers()[0]
    assert view["version"] == "0.2" and view["liveness"] == "online"
    assert view["policy_state"]["eligible"] is False
    assert view["platform_key"] == "linux-wsl-py3.12"
    assert "token_hash" not in view and "secret_hash" not in view
    clock.now += 61
    assert pool.list_workers()[0]["liveness"] == "offline"


def test_heartbeat_keeps_the_workers_free_disk(tmp_path):
    """claunch-f4ucp: the worker's free disk on its slots volume and its
    min_free_disk_mb, kept per worker for the window page; bad numbers
    become None and a heartbeat without the field keeps the last one."""
    pool = _pool(tmp_path)
    wid, token, rec = _approved(pool)
    assert "disk" not in pool.list_workers()[0]
    pool.heartbeat(rec, {"protocol": 1, "disk": {"free_mb": 9800, "min_free_mb": 15360,
                                                 "path": "C:\\", "low": True}})
    assert pool.list_workers()[0]["disk"] == {"free_mb": 9800, "min_free_mb": 15360,
                                              "path": "C:\\", "low": True}
    pool.heartbeat(rec, {"protocol": 1})
    assert pool.list_workers()[0]["disk"]["free_mb"] == 9800
    pool.heartbeat(rec, {"protocol": 1, "disk": {"free_mb": "lots", "min_free_mb": float("nan"),
                                                 "low": "yes"}})
    assert pool.list_workers()[0]["disk"] == {"free_mb": None, "min_free_mb": None,
                                              "path": None, "low": False}


def test_the_daemon_accepts_the_disk_settings_in_a_remote_config_request(tmp_path):
    assert {"min_free_disk_mb", "slot_idle_days"} <= set(worker_pool.REMOTE_FIELDS)
    pool = _pool(tmp_path)
    wid, token, rec = _approved(pool)
    assert pool.request_config(wid, {"set": {"min_free_disk_mb": 20480,
                                             "slot_idle_days": 3}})["change_id"]


# ---- leases ---------------------------------------------------------------- #

def test_full_lease_cycle_to_result(tmp_path):
    done = []
    pool = _pool(tmp_path, on_done=done.append)
    wid, token, rec = _approved(pool)
    job_id = pool.offer(dict(JOB))
    lease = _claim(pool, rec)
    assert lease["job"]["job_id"] == job_id and lease["job"]["origin"] == {"grant": "g1"}
    lid = lease["lease_id"]
    assert pool.progress(rec, lid, {"protocol": 1, "phase": "testing", "detail": "1/2"})["cancel"] is False
    pool.result(rec, lid, {"protocol": 1, "outcome": "passed", "exit_code": 0,
                           "platform": PLATFORM, "commit": JOB["commit"], "tree": JOB["tree"]})
    assert pool.leases[lid]["state"] == "done"
    assert done[0]["result"]["platform"] == PLATFORM and done[0]["state"] == "done"
    with pytest.raises(PoolError) as exc:
        pool.result(rec, lid, {"protocol": 1, "outcome": "passed"})
    assert (exc.value.status, exc.value.code) == (410, "lease_gone")


def test_no_job_returns_none_and_long_poll_wakes_on_offer(tmp_path):
    pool = _pool(tmp_path)
    wid, token, rec = _approved(pool)
    assert _claim(pool, rec) is None

    async def run():
        waiter = asyncio.ensure_future(pool.claim(rec, {"protocol": 1, "wait": 5}))
        await asyncio.sleep(0.05)
        started = time.monotonic()
        pool.offer(dict(JOB))
        lease = await waiter
        return lease, time.monotonic() - started

    lease, took = asyncio.run(run())
    assert lease is not None and took < 2


def test_lease_matching_by_workspace_kind_and_platform(tmp_path):
    pool = _pool(tmp_path)
    wid, token, rec = _approved(pool)
    pool.offer({**JOB, "workspace": "other"})
    pool.offer({**JOB, "require_platform": {"os": "windows"}})
    pool.offer({**JOB, "require_platform": {"os": "linux", "python": "3.11"}})
    assert _claim(pool, rec) is None
    assert _claim(pool, rec, kinds=["targeted"]) is None
    good = pool.offer({**JOB, "require_platform": {"os": "linux", "wsl": True, "python": "3.12"}})
    assert _claim(pool, rec)["job"]["job_id"] == good


def test_platform_helpers():
    assert worker_pool.platform_key({"os": "windows", "python": "3.13.1"}) == "windows-py3.13"
    assert worker_pool.platform_matches(PLATFORM, None)
    assert worker_pool.platform_matches(PLATFORM, {"python": "3.12.9"})
    assert not worker_pool.platform_matches(PLATFORM, {"wsl": False})


def test_offer_validates_files_and_args(tmp_path):
    pool = _pool(tmp_path)
    with pytest.raises(ValueError):
        pool.offer({**JOB, "args": ["@/tmp/x"]})
    # job_id names the result file; a path in it would write outside pool/.
    for bad_id in ("../../escaped", "a/b", "a\\b", "x" * 65):
        with pytest.raises(ValueError):
            pool.offer({**JOB, "job_id": bad_id})
    for bad in (["../x.py"], ["/abs.py"], ["C:/x.py"], [3]):
        with pytest.raises(ValueError):
            pool.offer({**JOB, "kind": "shard", "files": bad})
    jid = pool.offer({**JOB, "kind": "shard", "files": ["tests/test_a.py"],
                      "shard": {"index": 0, "total": 2}})
    assert pool.jobs[jid]["files"] == ["tests/test_a.py"]
    # Offering the same job id again does not make a second job.
    assert pool.offer({**JOB, "job_id": jid}) == jid
    assert len(pool.jobs) == 1


def test_unanswered_lease_is_reclaimed_and_requeued(tmp_path):
    clock = Clock()
    requeued = []
    pool = _pool(tmp_path, clock, on_requeue=requeued.append)
    wid, token, rec = _approved(pool)
    pool.offer(dict(JOB))
    lid = _claim(pool, rec)["lease_id"]
    clock.now += 30
    pool.heartbeat(rec, {"protocol": 1, "leases": [{"lease_id": lid, "phase": "setup"}]})
    clock.now += 59
    assert pool.reap() == []
    clock.now += 2
    assert pool.reap() == [lid]
    assert pool.leases[lid]["state"] == "expired" and requeued
    # The worker learns of it on its next beat, and its report is refused.
    assert pool.heartbeat(rec, {"protocol": 1, "leases": [{"lease_id": lid}]})["cancel"] == [lid]
    with pytest.raises(PoolError) as exc:
        pool.progress(rec, lid, {"protocol": 1, "phase": "testing"})
    assert exc.value.code == "lease_gone"
    # The job is offered to the next claim.
    assert _claim(pool, rec)["job"]["job_id"] == requeued[0]["job_id"]


def test_release_requeues_and_withdraw_cancels(tmp_path):
    pool = _pool(tmp_path)
    wid, token, rec = _approved(pool)
    jid = pool.offer(dict(JOB))
    lid = _claim(pool, rec)["lease_id"]
    pool.release(rec, lid, {"protocol": 1, "reason": "policy"})
    assert pool.jobs[jid]["state"] == "queued"
    # Another worker takes it: not the one that released it (claunch-i5bqz.8).
    _, _, other = _approved(pool, name="w2", secret="b" * 40)
    lid2 = _claim(pool, other)["lease_id"]
    assert pool.withdraw(jid)
    assert pool.leases[lid2]["state"] == "cancelled" and pool.jobs[jid]["state"] == "withdrawn"
    assert pool.heartbeat(other, {"protocol": 1, "leases": [{"lease_id": lid2}]})["cancel"] == [lid2]


def test_withdraw_with_more_ended_leases_than_are_kept(tmp_path):
    """Withdrawing a leased job ends its lease, and ending a lease trims the
    ended ones beyond KEEP_FINISHED out of the table being walked: the walk
    raised "dictionary changed size during iteration" on every scheduler
    pass that withdrew a job (2026-12-11)."""
    from claude_launcher.daemon import worker_pool as wp

    pool = _pool(tmp_path)
    wid, token, rec = _approved(pool)
    for i in range(wp.KEEP_FINISHED + 1):
        pool.leases[f"old-{i}"] = {"lease_id": f"old-{i}", "job_id": f"gone-{i}",
                                   "state": "cancelled", "worker_id": wid}
    jid = pool.offer(dict(JOB))
    lid = _claim(pool, rec)["lease_id"]
    assert pool.withdraw(jid)
    assert pool.leases[lid]["state"] == "cancelled" and pool.jobs[jid]["state"] == "withdrawn"
    assert sum(1 for x in pool.leases.values() if x["state"] != "active") <= wp.KEEP_FINISHED


def test_a_released_job_is_not_leased_again_to_the_worker_that_released_it(tmp_path):
    """claunch-i5bqz.8: one worker would otherwise take it straight back."""
    pool = _pool(tmp_path)
    _, _, a = _approved(pool, name="a", secret="a" * 40)
    jid = pool.offer(dict(JOB))
    lid = _claim(pool, a)["lease_id"]
    pool.release(a, lid, {"protocol": 1, "reason": "no sha"})
    assert pool.jobs[jid]["state"] == "queued"
    assert pool.jobs[jid]["exclude_workers"] == [a["worker_id"]]
    assert _claim(pool, a) is None
    _, _, b = _approved(pool, name="b", secret="b" * 40)
    lease = _claim(pool, b)
    assert lease["job"]["job_id"] == jid and "exclude_workers" not in lease["job"]


def test_offer_carries_exclude_workers_and_checks_its_shape(tmp_path):
    pool = _pool(tmp_path)
    wid, _, rec = _approved(pool)
    pool.offer({**JOB, "job_id": "j1", "exclude_workers": [wid]})
    assert _claim(pool, rec) is None
    with pytest.raises(ValueError):
        pool.offer({**JOB, "job_id": "j2", "exclude_workers": wid})


def test_another_workers_lease_is_refused(tmp_path):
    pool = _pool(tmp_path)
    _, _, a = _approved(pool, name="a", secret="a" * 40)
    _, _, b = _approved(pool, name="b", secret="b" * 40)
    pool.offer(dict(JOB))
    lid = _claim(pool, a)["lease_id"]
    with pytest.raises(PoolError) as exc:
        pool.result(b, lid, {"protocol": 1, "outcome": "passed"})
    assert (exc.value.status, exc.value.code) == (409, "lease_not_yours")


def test_leases_survive_a_restart_with_grace(tmp_path):
    clock = Clock()
    pool = _pool(tmp_path, clock)
    wid, token, rec = _approved(pool)
    jid = pool.offer(dict(JOB))
    queued = pool.offer({**JOB, "job_id": "j-second"})
    lid = _claim(pool, rec)["lease_id"]
    # The daemon goes down and comes back 100 s later -- past the 60 s lease timeout.
    clock.now += 100
    again = _pool(tmp_path, clock)
    assert again.reap() == []
    rec2 = again.authenticate(f"Bearer {token}")
    assert again.progress(rec2, lid, {"protocol": 1, "phase": "testing"})
    assert again.jobs[queued]["state"] == "queued"
    # A lease nobody comes back for is reclaimed once the grace runs out.
    lid2 = _claim(again, rec2)["lease_id"]
    clock.now += 10
    third = _pool(tmp_path, clock)
    clock.now += worker_pool.RESTART_GRACE + 1
    assert set(third.reap()) == {lid, lid2}
    assert third.jobs[jid]["state"] == "queued"


# ---- remote config --------------------------------------------------------- #

def test_remote_config_change_round_trip(tmp_path):
    pool = _pool(tmp_path)
    wid, token, rec = _approved(pool)
    pool.heartbeat(rec, {"protocol": 1, "remote_edit": True})
    out = pool.request_config(wid, {"set": {"mode": "dedicated", "budget": {"total": 2}}})
    beat = pool.heartbeat(rec, {"protocol": 1})
    assert beat["config_change"] == {"change_id": out["change_id"], "daemon": "d1",
                                     "set": {"mode": "dedicated", "budget": {"total": 2}}}
    pool.config_result(rec, {"protocol": 1, "change_id": out["change_id"], "applied": True,
                             "reasons": [], "config": {"mode": "dedicated"},
                             "last_change": {"by": "d1", "at": "2026-11-26T13:00:00Z"}})
    view = pool.list_workers()[0]
    assert view["config"] == {"mode": "dedicated"} and view["last_change"]["by"] == "d1"
    assert view["config_change"] is None and view["config_change_last"]["status"] == "applied"
    assert "config_change" not in pool.heartbeat(rec, {"protocol": 1})


def test_remote_config_refusals(tmp_path):
    pool = _pool(tmp_path)
    wid, token, rec = _approved(pool)
    for change, code in [({"daemons": {"d1": {"remote_edit": False}}}, "not_remote_editable"),
                         ({"budget": {"nope": 1}}, "not_remote_editable"),
                         ({}, "bad_request")]:
        with pytest.raises(PoolError) as exc:
            pool.request_config(wid, {"set": change})
        assert exc.value.code == code
    first = pool.request_config(wid, {"set": {"mode": "disabled"}})["change_id"]
    second = pool.request_config(wid, {"set": {"mode": "dedicated"}})["change_id"]
    assert pool.heartbeat(rec, {"protocol": 1, "remote_edit": False})["config_change"]["change_id"] == second
    assert first != second
    with pytest.raises(PoolError) as exc:
        pool.request_config(wid, {"set": {"mode": "dedicated"}})
    assert (exc.value.status, exc.value.code) == (409, "remote_edit_disabled")
    pool.config_result(rec, {"protocol": 1, "change_id": second, "applied": False,
                             "reasons": [{"code": "remote_edit_disabled", "field": "daemon"}]})
    assert pool.list_workers()[0]["config_change_last"]["status"] == "rejected"
    with pytest.raises(PoolError) as exc:
        pool.config_result(rec, {"protocol": 1, "change_id": second, "applied": True})
    assert exc.value.code == "unknown_change"


def test_a_person_removes_a_worker_record_unless_it_is_online_or_busy(tmp_path):
    clock = Clock()
    pool = _pool(tmp_path, clock)
    wid, token, rec = _approved(pool)
    pool.heartbeat(rec, {"protocol": 1})
    with pytest.raises(PoolError) as exc:
        pool.remove(wid)
    assert (exc.value.status, exc.value.code) == (409, "worker_online")
    clock.now += 100.0
    assert pool.remove(wid) == {"worker_id": wid, "removed": True}
    assert pool.list_workers() == []
    assert _pool(tmp_path, clock).list_workers() == []
    with pytest.raises(PoolError) as exc:
        pool.remove(wid)
    assert (exc.value.status, exc.value.code) == (404, "unknown_worker")


def test_a_person_removes_only_an_ended_lease_record(tmp_path):
    clock = Clock()
    pool = _pool(tmp_path, clock)
    wid, token, rec = _approved(pool)
    pool.heartbeat(rec, {"protocol": 1})
    pool.offer(dict(JOB))
    lid = _claim(pool, rec)["lease_id"]
    with pytest.raises(PoolError) as exc:
        pool.remove_lease(lid)
    assert (exc.value.status, exc.value.code) == (409, "lease_active")
    clock.now += 100.0
    with pytest.raises(PoolError) as exc:
        pool.remove(wid)
    assert (exc.value.status, exc.value.code) == (409, "worker_busy")
    pool.result(rec, lid, {"protocol": 1, "outcome": "passed"})
    assert pool.remove_lease(lid) == {"lease_id": lid, "removed": True}
    assert lid not in pool.leases and lid not in _pool(tmp_path, clock).leases
    with pytest.raises(PoolError) as exc:
        pool.remove_lease(lid)
    assert (exc.value.status, exc.value.code) == (404, "unknown_lease")
    assert pool.remove(wid) == {"worker_id": wid, "removed": True}


# ---- HTTP: a fake worker against the daemon app ---------------------------- #

def test_http_fake_worker_end_to_end(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import actors
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        person = {"Authorization": "Bearer secret"}
        agent = {**person, actors.HEADER: "agent:s1"}
        try:
            reg = await client.post("/pool/register", json={
                "protocol": 1, "name": "fake", "platform": PLATFORM, "version": "0.1",
                "workspaces": ["claunch"], "enroll_secret": SECRET})
            assert reg.status == 202
            wid = (await reg.json())["worker_id"]
            # A worker route never takes the daemon's Bearer token as a worker token.
            resp = await client.post("/pool/heartbeat", json={"protocol": 1}, headers=person)
            assert resp.status == 401 and (await resp.json())["code"] == "token_mismatch"
            # A session may list but not approve.
            assert (await client.get("/api/pool/workers", headers=agent)).status == 200
            resp = await client.post(f"/api/pool/workers/{wid}/approve", headers=agent)
            assert resp.status == 403 and (await resp.json())["code"] == "agent_refused"
            # The person routes stay behind the daemon's own auth.
            assert (await client.post(f"/api/pool/workers/{wid}/approve")).status == 401
            assert (await client.post(f"/api/pool/workers/{wid}/approve", headers=person)).status == 200
            st = await client.post("/pool/register/status", json={
                "protocol": 1, "worker_id": wid, "enroll_secret": SECRET})
            token = (await st.json())["token"]
            auth = {"Authorization": f"Bearer {token}"}
            beat = await client.post("/pool/heartbeat", headers=auth,
                                     json={"protocol": 1, "remote_edit": True})
            assert beat.status == 200
            resp = await client.post("/pool/lease", headers=auth, json={"protocol": 1, "wait": 0})
            assert resp.status == 204
            jid = app["worker_pool"].offer(dict(JOB))
            resp = await client.post("/pool/lease", headers=auth, json={"protocol": 1, "wait": 1})
            lease = (await resp.json())["lease"]
            assert lease["job"]["job_id"] == jid
            lid = lease["lease_id"]
            resp = await client.post(f"/pool/lease/{lid}/progress", headers=auth,
                                     json={"protocol": 1, "phase": "testing"})
            assert resp.status == 200
            resp = await client.post(f"/pool/lease/{lid}/result", headers=auth, json={
                "protocol": 1, "outcome": "failed", "exit_code": 1, "platform": PLATFORM})
            assert resp.status == 200 and (await resp.json())["accepted"] is True
            resp = await client.post(f"/pool/lease/{lid}/result", headers=auth,
                                     json={"protocol": 1, "outcome": "passed"})
            assert resp.status == 410
            resp = await client.post("/pool/lease/l-none/progress", headers=auth,
                                     json={"protocol": 1, "phase": "testing"})
            assert resp.status == 404 and (await resp.json())["code"] == "unknown_lease"
            # Remote config, from a person; refused to a session.
            resp = await client.post(f"/api/pool/workers/{wid}/config", headers=agent,
                                     json={"set": {"mode": "dedicated"}})
            assert resp.status == 403
            resp = await client.post(f"/api/pool/workers/{wid}/config", headers=person,
                                     json={"set": {"mode": "dedicated"}})
            assert resp.status == 202
            beat = await (await client.post("/pool/heartbeat", headers=auth,
                                            json={"protocol": 1})).json()
            assert beat["config_change"]["set"] == {"mode": "dedicated"}
            resp = await client.post("/pool/config/result", headers=auth, json={
                "protocol": 1, "change_id": beat["config_change"]["change_id"], "applied": True,
                "config": {"mode": "dedicated"}, "last_change": {"by": "x", "at": "t"}})
            assert resp.status == 200
            leases = await (await client.get("/api/pool/leases", headers=person)).json()
            assert leases["leases"][0]["state"] == "done"
            # Revoke: the token stops working.
            assert (await client.post(f"/api/pool/workers/{wid}/revoke", headers=person)).status == 200
            resp = await client.post("/pool/heartbeat", headers=auth, json={"protocol": 1})
            assert resp.status == 403 and (await resp.json())["code"] == "not_approved"
            # A body that is not JSON.
            resp = await client.post("/pool/register", data=b"nope")
            assert resp.status == 400 and (await resp.json())["code"] == "bad_request"
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())


def test_http_remove_routes_are_a_persons(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import actors
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        person = {"Authorization": "Bearer secret"}
        agent = {**person, actors.HEADER: "agent:s1"}
        try:
            reg = await (await client.post("/pool/register", json={
                "protocol": 1, "name": "fake", "platform": PLATFORM, "version": "0.1",
                "workspaces": ["claunch"], "enroll_secret": SECRET})).json()
            wid = reg["worker_id"]
            refused = await client.delete(f"/api/pool/workers/{wid}", headers=agent)
            refused_body = await refused.json()
            removed = await client.delete(f"/api/pool/workers/{wid}", headers=person)
            gone = await client.delete(f"/api/pool/workers/{wid}", headers=person)
            gone_body = await gone.json()

            reg = await (await client.post("/pool/register", json={
                "protocol": 1, "name": "busy", "platform": PLATFORM, "version": "0.1",
                "workspaces": ["claunch"], "enroll_secret": SECRET})).json()
            wid = reg["worker_id"]
            await client.post(f"/api/pool/workers/{wid}/approve", headers=person)
            token = (await (await client.post("/pool/register/status", json={
                "protocol": 1, "worker_id": wid, "enroll_secret": SECRET})).json())["token"]
            auth = {"Authorization": f"Bearer {token}"}
            await client.post("/pool/heartbeat", headers=auth, json={"protocol": 1})
            app["worker_pool"].offer(dict(JOB))
            lease = (await (await client.post("/pool/lease", headers=auth, json={
                "protocol": 1, "wait": 1})).json())["lease"]
            lid = lease["lease_id"]
            active = await client.delete(f"/api/pool/leases/{lid}", headers=agent)
            active_body = await active.json()
            online = await client.delete(f"/api/pool/workers/{wid}", headers=person)
            online_body = await online.json()
            await client.post(f"/pool/lease/{lid}/result", headers=auth,
                              json={"protocol": 1, "outcome": "passed"})
            ended = await client.delete(f"/api/pool/leases/{lid}", headers=person)
            ended_body = await ended.json()
            ended_again = await client.delete(f"/api/pool/leases/{lid}", headers=person)
            ended_again_body = await ended_again.json()
            await client.post(f"/api/pool/workers/{wid}/revoke", headers=person)
            worker = await client.delete(f"/api/pool/workers/{wid}", headers=person)
            return (refused.status, refused_body["code"],
                    removed.status, await removed.json(), gone.status, gone_body["code"],
                    active.status, active_body["code"], online.status, online_body["code"],
                    ended.status, ended_body, ended_again.status, ended_again_body["code"],
                    worker.status, await worker.json())
        finally:
            await client.close()
            await manager.shutdown_all()

    (refused, refused_code, removed, removed_body, gone, gone_code,
     active, active_code, online, online_code, ended, ended_body,
     ended_again, ended_again_code, worker, worker_body) = asyncio.run(run())
    assert refused == 403 and refused_code == "agent_refused"
    assert removed == 200 and removed_body["removed"] is True and removed_body["worker_id"].startswith("w-")
    assert gone == 404 and gone_code == "unknown_worker"
    assert active == 403 and active_code == "agent_refused"
    assert online == 409 and online_code == "worker_online"
    assert ended == 200 and ended_body["removed"] is True
    assert ended_again == 404 and ended_again_code == "unknown_lease"
    assert worker == 200 and worker_body["removed"] is True


def test_result_body_lives_outside_leases_json_and_waits_for_ack(tmp_path):
    clock = Clock()
    done = []
    pool = _pool(tmp_path, clock, on_done=done.append)
    wid, token, rec = _approved(pool)
    jid = pool.offer(dict(JOB))
    lid = _claim(pool, rec)["lease_id"]
    leases = tmp_path / "pool" / "leases.json"
    before = leases.stat().st_size
    junit = "<testsuite>" + "x" * (3 * 1024 * 1024) + "</testsuite>"
    pool.result(rec, lid, {"protocol": 1, "outcome": "failed", "exit_code": 1,
                           "platform": PLATFORM, "counts": {"failed": 1},
                           "output_tail": "y" * 200_000, "junit": junit})
    # leases.json carries the summary only; the body is the job's own file.
    assert leases.stat().st_size < before + 4096
    assert "junit" not in done[0]["result"] and done[0]["result"]["counts"] == {"failed": 1}
    assert pool.result_body(jid)["junit"] == junit
    # The daemon restarts before the scheduler took the result: it is still there.
    again = _pool(tmp_path, clock)
    pending = again.pending_results()
    assert [j["job_id"] for j in pending] == [jid]
    assert again.result_body(jid)["output_tail"] == "y" * 200_000
    assert again.ack(jid) is True
    assert again.pending_results() == [] and again.result_body(jid) is None
    assert again.ack(jid) is False
    assert _pool(tmp_path, clock).pending_results() == []


def test_unacked_results_are_not_trimmed(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_pool, "KEEP_FINISHED", 1)
    pool = _pool(tmp_path)
    wid, token, rec = _approved(pool)
    ids = []
    for n in range(3):
        ids.append(pool.offer({**JOB, "job_id": f"j-{n}"}))
        lid = _claim(pool, rec)["lease_id"]
        pool.result(rec, lid, {"protocol": 1, "outcome": "passed"})
    assert [j["job_id"] for j in pool.pending_results()] == ids
    for jid in ids:
        pool.ack(jid)
    assert len([j for j in pool.jobs.values() if j["state"] == "done"]) <= 1


def test_http_large_result_is_accepted_and_oversize_refused(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        person = {"Authorization": "Bearer secret"}
        try:
            reg = await (await client.post("/pool/register", json={
                "protocol": 1, "name": "big", "platform": PLATFORM,
                "workspaces": ["claunch"], "enroll_secret": SECRET})).json()
            wid = reg["worker_id"]
            await client.post(f"/api/pool/workers/{wid}/approve", headers=person)
            token = (await (await client.post("/pool/register/status", json={
                "protocol": 1, "worker_id": wid, "enroll_secret": SECRET})).json())["token"]
            auth = {"Authorization": f"Bearer {token}"}
            pool = app["worker_pool"]
            for n in range(2):
                pool.offer({**JOB, "job_id": f"j-big-{n}"})
            lease = (await (await client.post("/pool/lease", headers=auth,
                                              json={"protocol": 1, "wait": 0})).json())["lease"]
            junit = "<t>" + "x" * (4 * 1024 * 1024 - 16) + "</t>"
            resp = await client.post(f"/pool/lease/{lease['lease_id']}/result", headers=auth, json={
                "protocol": 1, "outcome": "passed", "exit_code": 0, "platform": PLATFORM,
                "output_tail": "y" * (256 * 1024), "junit": junit})
            assert resp.status == 200, await resp.text()
            assert pool.result_body(lease["job"]["job_id"])["junit"] == junit
            lease = (await (await client.post("/pool/lease", headers=auth,
                                              json={"protocol": 1, "wait": 0})).json())["lease"]
            resp = await client.post(f"/pool/lease/{lease['lease_id']}/result", headers=auth, json={
                "protocol": 1, "outcome": "passed", "junit": "x" * (worker_pool.RESULT_BODY_MAX + 10)})
            assert resp.status == 413 and (await resp.json())["code"] == "too_large"
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())


def test_http_pool_disabled(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    monkeypatch.setattr(worker_pool, "settings",
                        lambda doc=None: {**CFG, "enabled": False})

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post("/pool/register", json={"protocol": 1})
            assert resp.status == 503 and (await resp.json())["code"] == "pool_disabled"
            resp = await client.get("/api/pool/workers", headers={"Authorization": "Bearer secret"})
            assert resp.status == 200
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())


def test_defaults_carry_the_pool_keys():
    from claude_launcher import store

    for key in ("pool_enabled", "pool_heartbeat", "pool_lease_timeout", "pool_worker_timeout"):
        assert key in store.DAEMON_DEFAULTS
    assert worker_pool.settings({})["lease_timeout"] == 60.0
    assert json.dumps(worker_pool.settings({}))


def test_the_daemon_accepts_uv_system_certs_in_a_remote_config_request(tmp_path):
    # claunch-i5bqz.21: the daemon checks the name only; the worker checks the value.
    assert "uv_system_certs" in worker_pool.REMOTE_FIELDS
    pool = _pool(tmp_path)
    wid, token, rec = _approved(pool)
    assert pool.request_config(wid, {"set": {"uv_system_certs": True}})["change_id"]


def test_the_daemon_accepts_allow_commands_in_a_remote_config_request(tmp_path):
    # claunch-i5bqz.32 (user decision allow-edit-path): the setting can be
    # requested remotely; the worker validates and applies it under remote_edit.
    # claunch-i5bqz.38: it is one worker-wide switch now; the old list is not a
    # field any more.
    assert "allow_commands" in worker_pool.REMOTE_FIELDS
    assert "command_workspaces" not in worker_pool.REMOTE_FIELDS
    pool = _pool(tmp_path)
    wid, token, rec = _approved(pool)
    assert pool.request_config(wid, {"set": {"allow_commands": True}})["change_id"]


@pytest.mark.parametrize("config, allowed", [
    # The new switch, as a worker of this version reports it.
    ({"allow_commands": True}, True),
    ({"allow_commands": False}, False),
    # A worker older than the switch reports the old list: its own meaning
    # (it refuses a command outside the list itself).
    ({"command_workspaces": ["claunch"]}, True),
    ({"command_workspaces": ["other"]}, False),
    ({"command_workspaces": []}, False),
    # The switch wins when both are there.
    ({"allow_commands": False, "command_workspaces": ["claunch"]}, False),
    ({"allow_commands": True, "command_workspaces": []}, True),
    # A worker that reports neither predates commands: refused.
    ({}, False),
    (None, False),
    # Not a bool: not the switch.
    ({"allow_commands": "yes"}, False),
])
def test_how_the_daemon_reads_whether_a_worker_allows_commands(config, allowed):
    rec = {"workspaces": ["claunch"], "config": config}
    assert worker_pool.commands_allowed(rec, "claunch") is allowed
    # A workspace the worker does not serve is never allowed.
    assert worker_pool.commands_allowed(rec, "gds6") is False


# ---- a person stopping a lease (claunch-i5bqz.22, docs 4.5a) --------------- #

def _running(pool):
    """One approved worker holding one job: (worker_id, rec, lease_id)."""
    wid, _token, rec = _approved(pool)
    pool.offer(dict(JOB))
    lease = _claim(pool, rec, kinds=["sweep"])
    assert lease is not None
    return wid, rec, lease["lease_id"]


def test_return_hands_the_job_back_and_keeps_the_worker_off_it(tmp_path):
    pool = _pool(tmp_path)
    wid, _rec, lid = _running(pool)
    out = pool.intervene(lid, "return", by="user:yusanghyun", reason="stalled 7h")
    assert out["lease"]["state"] == "released"
    assert out["job"]["state"] == "queued"
    job = pool.jobs[out["job"]["job_id"]]
    # The release rule (claunch-i5bqz.8): the same worker does not take it again.
    assert wid in job["exclude_workers"]
    assert pool.list_leases()["jobs"][0]["job_id"] == job["job_id"]
    assert out["lease"]["audit"] == {"action": "return", "by": "user:yusanghyun",
                                     "at": out["lease"]["audit"]["at"], "reason": "stalled 7h"}


def test_skip_and_reject_cancel_the_lease_and_withdraw_the_job(tmp_path):
    for action in ("skip", "reject"):
        pool = _pool(tmp_path / action)
        _wid, _rec, lid = _running(pool)
        seen = []
        pool.on_stop = lambda job, act, why: seen.append((job["job_id"], act, why))
        out = pool.intervene(lid, action, by="user:cli", reason="wrong machine")
        assert out["lease"]["state"] == "cancelled"
        assert out["job"]["state"] == "withdrawn"
        assert seen == [(out["job"]["job_id"], action, "wrong machine")]
        # Withdrawn jobs are not queued again and remember no exclusion.
        assert pool.list_leases()["jobs"] == []
        assert pool.jobs[out["job"]["job_id"]].get("exclude_workers") is None


def test_intervene_refuses_an_unknown_or_finished_lease(tmp_path):
    pool = _pool(tmp_path)
    _wid, _rec, lid = _running(pool)
    with pytest.raises(PoolError) as missed:
        pool.intervene("l-nope", "skip", by="user:cli")
    assert (missed.value.status, missed.value.code) == (404, "unknown_lease")
    pool.intervene(lid, "reject", by="user:cli")
    with pytest.raises(PoolError) as gone:
        pool.intervene(lid, "return", by="user:cli")
    assert (gone.value.status, gone.value.code) == (410, "lease_gone")
    with pytest.raises(PoolError) as bad:
        pool.intervene(lid, "pause", by="user:cli")
    assert (bad.value.status, bad.value.code) == (400, "bad_request")


def test_skipping_a_waiting_job_takes_it_off_the_queue(tmp_path):
    pool = _pool(tmp_path)
    _wid, _rec, _lid = _running(pool)  # one leased job, so the queue is empty
    job_id = pool.offer(dict(JOB, job_id="j-wait"))
    seen = []
    pool.on_stop = lambda job, act, why: seen.append((job["job_id"], act))
    out = pool.skip_waiting(job_id, by="user:cli", reason="not needed")
    assert out["job"]["state"] == "withdrawn"
    assert seen == [("j-wait", "skip")]
    assert [j["job_id"] for j in pool.list_leases()["jobs"]] == []
    assert pool.jobs[job_id]["audit"]["by"] == "user:cli"


def test_a_leased_job_is_not_skipped_as_waiting(tmp_path):
    pool = _pool(tmp_path)
    _wid, _rec, lid = _running(pool)
    job_id = pool.leases[lid]["job_id"]
    with pytest.raises(PoolError) as exc:
        pool.skip_waiting(job_id, by="user:cli")
    assert (exc.value.status, exc.value.code) == (409, "not_waiting")


def test_a_lease_reports_when_the_worker_last_said_anything(tmp_path):
    clock = Clock()
    pool = _pool(tmp_path, clock=clock)
    _wid, rec, lid = _running(pool)
    assert pool.leases[lid].get("last_progress") is None
    clock.now += 3600
    pool.progress(rec, lid, {"protocol": 1, "phase": "testing", "detail": "412/1123"})
    assert pool.leases[lid]["last_progress"] == clock.now
    assert pool._lease_view(pool.leases[lid])["last_progress_at"]


def test_a_heartbeat_does_not_count_as_progress(tmp_path):
    """Review 2 on claunch-i5bqz.22: the worker names every running lease on
    every heartbeat, so refreshing ``last_progress`` there would show a
    stalled lease as freshly progressing — the very case the field exists
    for. Only a phase report moves it."""
    clock = Clock()
    pool = _pool(tmp_path, clock=clock)
    _wid, rec, lid = _running(pool)
    clock.now += 60
    pool.progress(rec, lid, {"protocol": 1, "phase": "testing", "detail": "1/9"})
    reported = pool.leases[lid]["last_progress"]
    # Hours of heartbeats, no phase report: the age keeps growing.
    for _ in range(4):
        clock.now += 900
        pool.heartbeat(rec, {"protocol": 1, "leases": [{"lease_id": lid, "phase": "testing"}]})
    assert pool.leases[lid]["last_progress"] == reported
    assert pool.leases[lid]["phase"] == "testing"
    # The heartbeat still keeps the lease from being reaped.
    assert pool.leases[lid]["expires"] > clock.now
    # A new phase report is what moves it.
    pool.progress(rec, lid, {"protocol": 1, "phase": "reporting", "detail": ""})
    assert pool.leases[lid]["last_progress"] == clock.now


# ---- process start time (claunch-i5bqz.29) ---------------------------------- #

def test_process_started_at_is_stored_and_a_restart_changes_it(tmp_path):
    pool = _pool(tmp_path)
    pool.register({"protocol": 1, "name": "w1", "platform": dict(PLATFORM), "version": "0.1",
                   "workspaces": ["claunch"], "enroll_secret": SECRET,
                   "process_started_at": "2026-12-04T06:50:12Z"})
    assert pool.list_workers()[0]["process_started_at"] == "2026-12-04T06:50:12Z"
    wid = pool.list_workers()[0]["worker_id"]
    pool.approve(wid)
    rec = pool.workers[wid]
    # Every heartbeat of one process carries the same value; the record keeps it.
    pool.heartbeat(rec, {"protocol": 1, "process_started_at": "2026-12-04T06:50:12Z"})
    assert pool.list_workers()[0]["process_started_at"] == "2026-12-04T06:50:12Z"
    # A restart sends a new one, an offset time is normalised to UTC.
    pool.heartbeat(rec, {"protocol": 1, "process_started_at": "2026-12-04T16:10:00+09:00"})
    assert pool.list_workers()[0]["process_started_at"] == "2026-12-04T07:10:00Z"


def test_a_worker_without_process_started_at_keeps_none_and_junk_is_ignored(tmp_path):
    pool = _pool(tmp_path)
    _register(pool)
    wid = pool.list_workers()[0]["worker_id"]
    rec = pool.workers[wid]
    assert pool.list_workers()[0]["process_started_at"] is None
    pool.heartbeat(rec, {"protocol": 1})
    pool.heartbeat(rec, {"protocol": 1, "process_started_at": "yesterday"})
    pool.heartbeat(rec, {"protocol": 1, "process_started_at": 12345})
    assert pool.list_workers()[0]["process_started_at"] is None
    pool.heartbeat(rec, {"protocol": 1, "process_started_at": "2026-12-04T06:50:12Z"})
    pool.heartbeat(rec, {"protocol": 1})
    assert pool.list_workers()[0]["process_started_at"] == "2026-12-04T06:50:12Z"
