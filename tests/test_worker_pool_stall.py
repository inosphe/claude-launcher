"""A lease whose worker still beats but makes no progress is reclaimed
(claunch-i5bqz.23): ``WorkerPool.reap`` judges it by its last phase report or
output, not by its heartbeat."""

from __future__ import annotations

import asyncio

from claude_launcher.daemon import worker_pool
from claude_launcher.daemon.worker_pool import WorkerPool

from test_worker_pool import CFG, JOB, PLATFORM, SECRET, Clock, _approved, _claim, _pool  # noqa: F401


def _leased(tmp_path, **cfg):
    clock = Clock()
    pool = WorkerPool(tmp_path / "pool" / "workers.json", clock=clock, daemon_name=lambda: "d1",
                      config=lambda: dict(CFG, **cfg))
    wid, token, rec = _approved(pool)
    pool.offer(dict(JOB))
    lease = _claim(pool, rec)
    return pool, clock, rec, lease["lease_id"]


def _beat(pool, rec, lid, **item):
    return pool.heartbeat(rec, {"protocol": 1, "leases": [{"lease_id": lid, **item}]})


def _beat_for(pool, clock, rec, lid, seconds, step=15.0, **item):
    """The worker beats every ``step`` seconds for ``seconds``, naming the lease."""
    end = clock.now + seconds
    while clock.now < end:
        clock.now += step
        _beat(pool, rec, lid, **item)
        pool.reap()


def test_a_lease_that_only_beats_is_reclaimed_after_the_stall_limit(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    pool.progress(rec, lid, {"protocol": 1, "phase": "fetching"})
    _beat_for(pool, clock, rec, lid, 1700, phase="fetching")
    assert pool.leases[lid]["state"] == "active"  # inside the 1800 s limit
    _beat_for(pool, clock, rec, lid, 200, phase="fetching")
    lease = pool.leases[lid]
    assert lease["state"] == "expired"
    assert lease["end_reason"].startswith("stalled in fetching: no phase report or output for")
    assert "limit 1800s" in lease["end_reason"]
    # The job is back on the queue, and the worker is told to drop the lease.
    assert pool.list_leases()["jobs"][0]["job_id"] == lease["job_id"]
    assert pool.heartbeat(rec, {"protocol": 1, "leases": [{"lease_id": lid}]})["cancel"] == [lid]


def test_a_heartbeat_does_not_refresh_the_progress_time(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    pool.progress(rec, lid, {"protocol": 1, "phase": "setup"})
    reported = pool.leases[lid]["last_progress"]
    _beat_for(pool, clock, rec, lid, 600, phase="setup")
    assert pool.leases[lid]["last_progress"] == reported


def test_a_phase_report_restarts_the_stall_clock(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    for phase in ("fetching", "checkout", "setup"):
        _beat_for(pool, clock, rec, lid, 1500)
        pool.progress(rec, lid, {"protocol": 1, "phase": phase})
    assert pool.leases[lid]["state"] == "active"  # 4500 s in, never 1800 s silent


def test_testing_has_its_own_longer_limit(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    pool.progress(rec, lid, {"protocol": 1, "phase": "testing"})
    _beat_for(pool, clock, rec, lid, 7000, phase="testing")
    assert pool.leases[lid]["state"] == "active"
    _beat_for(pool, clock, rec, lid, 300, phase="testing")
    assert pool.leases[lid]["state"] == "expired"
    assert "stalled in testing" in pool.leases[lid]["end_reason"]
    assert "limit 7200s" in pool.leases[lid]["end_reason"]


def test_the_limits_are_the_daemon_settings(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path, stall_timeout=100.0, stall_timeout_testing=400.0)
    pool.progress(rec, lid, {"protocol": 1, "phase": "setup"})
    _beat_for(pool, clock, rec, lid, 150, phase="setup")
    assert pool.leases[lid]["state"] == "expired"
    assert pool.stall_limit({"phase": "testing"}) == 400.0
    assert worker_pool.settings({})["stall_timeout"] == 1800.0
    assert worker_pool.settings({})["stall_timeout_testing"] == 7200.0


def test_output_the_worker_reports_keeps_a_lease_alive(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    pool.progress(rec, lid, {"protocol": 1, "phase": "testing"})
    # Silent in phase reports for 3 h, but its pytest printed 20 s ago each beat.
    _beat_for(pool, clock, rec, lid, 3 * 3600 + 15, phase="testing", output_idle=20.0, proc_alive=True)
    lease = pool.leases[lid]
    assert lease["state"] == "active" and lease["proc_alive"] is True
    assert abs(lease["last_output_at"] - (clock.now - 20.0)) < 1e-6
    assert pool.list_leases()["leases"][0]["last_output_at"]


def test_a_worker_that_stops_printing_is_reclaimed_from_its_last_output(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    pool.progress(rec, lid, {"protocol": 1, "phase": "testing"})
    _beat(pool, rec, lid, output_idle=0.0)
    printed = clock.now
    # From here it beats with a growing idle time (its monotonic clock keeps counting).
    for _ in range(600):
        clock.now += 15
        _beat(pool, rec, lid, output_idle=clock.now - printed, proc_alive=True)
        pool.reap()
        if pool.leases[lid]["state"] != "active":
            break
    assert pool.leases[lid]["state"] == "expired"
    assert clock.now - printed > 7200


def test_malformed_progress_fields_are_ignored(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    _beat(pool, rec, lid, output_idle="soon", proc_alive="yes")
    _beat(pool, rec, lid, output_idle=-5, proc_alive=1)
    _beat(pool, rec, lid, output_idle=True)
    lease = pool.leases[lid]
    assert "last_output_at" not in lease and "proc_alive" not in lease


def _restarted(tmp_path, clock):
    return WorkerPool(tmp_path / "pool" / "workers.json", clock=clock, daemon_name=lambda: "d1",
                      config=lambda: dict(CFG))


def test_the_first_reap_after_a_long_stop_does_not_reclaim_before_the_worker_beats(tmp_path):
    # The daemon was down longer than the stall limit: the stored progress time
    # is older than the limit, but nobody has had a chance to refresh it yet
    # (claunch-i5bqz.27).
    pool, clock, rec, lid = _leased(tmp_path)
    pool.progress(rec, lid, {"protocol": 1, "phase": "fetching"})
    clock.now += 5000
    again = _restarted(tmp_path, clock)
    assert again.reap() == []
    assert again.leases[lid]["state"] == "active"
    # The worker comes back, reports a phase: judged by that report.
    again.progress(rec, lid, {"protocol": 1, "phase": "setup"})
    _beat_for(again, clock, rec, lid, 1700, phase="setup")
    assert again.reap() == []
    assert again.leases[lid]["state"] == "active"


def test_a_stalled_lease_is_reaped_a_stall_limit_after_the_restart(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    pool.progress(rec, lid, {"protocol": 1, "phase": "fetching"})
    clock.now += 5000
    again = _restarted(tmp_path, clock)
    clock.now += 1799
    _beat(again, rec, lid, phase="fetching")
    assert again.reap() == []
    clock.now += 2
    _beat(again, rec, lid, phase="fetching")
    assert again.reap() == [lid]
    assert again.leases[lid]["end_reason"].startswith("stalled in fetching")


def test_a_lease_whose_worker_never_beats_again_is_reclaimed_after_the_grace(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    pool.progress(rec, lid, {"protocol": 1, "phase": "fetching"})
    clock.now += 5000
    again = _restarted(tmp_path, clock)
    clock.now += max(CFG["lease_timeout"], worker_pool.RESTART_GRACE) - 1
    assert again.reap() == []
    clock.now += 2
    assert again.reap() == [lid]
    assert again.leases[lid]["state"] == "expired"


# --------------------------------------------------------------------------- #
# the lease's run limit (claunch-i5bqz.48)
# --------------------------------------------------------------------------- #

def test_a_granted_job_carries_the_run_limit_as_set_now(tmp_path):
    """The limit is read when the lease is granted: a value saved in Settings
    reaches the next lease's job and not the one already running."""
    cfg = dict(CFG, lease_limit=7200.0)
    pool = WorkerPool(tmp_path / "pool" / "workers.json", clock=Clock(), daemon_name=lambda: "d1",
                      config=lambda: cfg)
    _wid, _token, rec = _approved(pool)
    pool.offer(dict(JOB))
    first = _claim(pool, rec)
    cfg["lease_limit"] = 900.0
    pool.offer(dict(JOB, job_id="j-second"))
    second = _claim(pool, rec)
    assert (first["job"]["lease_limit"], second["job"]["lease_limit"]) == (7200.0, 900.0)


def test_a_config_without_the_limit_grants_the_default(tmp_path):
    """A config dict that predates the key still names a limit."""
    assert "lease_limit" not in CFG
    pool = WorkerPool(tmp_path / "pool" / "workers.json", clock=Clock(), daemon_name=lambda: "d1",
                      config=lambda: dict(CFG))
    _wid, _token, rec = _approved(pool)
    pool.offer(dict(JOB))
    assert _claim(pool, rec)["job"]["lease_limit"] == worker_pool.LEASE_LIMIT == 10800.0
    assert worker_pool.settings({})["lease_limit"] == 10800.0


# ---- the checkout phase (claunch-efwmg) --------------------------------------- #

def test_checkout_has_its_own_limit(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path, stall_timeout=5000.0, stall_timeout_checkout=600.0)
    pool.progress(rec, lid, {"protocol": 1, "phase": "checkout"})
    assert pool.list_leases()["leases"][0]["stall_limit"] == 600.0
    _beat_for(pool, clock, rec, lid, 700, phase="checkout")
    lease = pool.leases[lid]
    assert lease["state"] == "expired"
    assert "stalled in checkout" in lease["end_reason"] and "limit 600s" in lease["end_reason"]


def test_the_checkout_limit_defaults_to_the_other_phases_value():
    assert worker_pool.STALL_TIMEOUT_CHECKOUT == worker_pool.STALL_TIMEOUT == 1800.0
    assert worker_pool.settings({})["stall_timeout_checkout"] == 1800.0


def test_the_lease_records_how_long_its_checkout_took(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    pool.progress(rec, lid, {"protocol": 1, "phase": "fetching"})
    clock.now += 5
    pool.progress(rec, lid, {"protocol": 1, "phase": "checkout"})
    clock.now += 42.5
    pool.progress(rec, lid, {"protocol": 1, "phase": "setup"})
    assert pool.leases[lid]["checkout_seconds"] == 42.5
    clock.now += 100
    pool.progress(rec, lid, {"protocol": 1, "phase": "testing"})
    assert pool.leases[lid]["checkout_seconds"] == 42.5


def test_a_lease_that_ends_in_checkout_records_its_checkout_time_too(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    pool.progress(rec, lid, {"protocol": 1, "phase": "checkout"})
    _beat_for(pool, clock, rec, lid, 1900, phase="checkout")
    lease = pool.leases[lid]
    assert lease["state"] == "expired" and lease["checkout_seconds"] >= 1800


def test_a_release_with_checkout_failed_ends_the_lease_checkout_failed(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    pool.progress(rec, lid, {"protocol": 1, "phase": "checkout"})
    clock.now += 90
    error = "git worktree add --detach C:\\s\\1\\checkout abc: fatal: x.uasset: smudge filter lfs failed"
    assert pool.release(rec, lid, {"protocol": 1, "reason": "checkout failed",
                                   "checkout_failed": {"error": error, "attempts": 2}}) \
        == {"released": True}
    lease = pool.leases[lid]
    assert lease["state"] == "checkout-failed"
    assert lease["checkout_error"] == error and lease["checkout_attempts"] == 2
    assert lease["end_reason"] == f"checkout failed in 2 slot(s) with the same error: {error}"
    assert lease["checkout_seconds"] == 90.0
    # Seen on the page as it is kept.
    view = pool.list_leases()["leases"][0]
    assert view["state"] == "checkout-failed" and view["checkout_error"] == error


def test_a_plain_release_is_still_released(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    pool.release(rec, lid, {"protocol": 1, "reason": "commit not available"})
    assert pool.leases[lid]["state"] == "released"
    assert "checkout_error" not in pool.leases[lid]


def test_the_lease_carries_the_repeat_count(tmp_path):
    clock = Clock()
    pool = WorkerPool(tmp_path / "pool" / "workers.json", clock=clock, daemon_name=lambda: "d1",
                      config=lambda: dict(CFG, checkout_repeat=3))
    wid, token, rec = _approved(pool)
    pool.offer(dict(JOB))
    assert _claim(pool, rec)["job"]["checkout_repeat"] == 3
