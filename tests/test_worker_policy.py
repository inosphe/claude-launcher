"""Worker machine policy: mode, thresholds at their boundaries, budget."""

import pytest

from claude_launcher import worker_policy as wp
from claude_launcher.worker_policy import Budget, Policy, Reading, evaluate

IDLE = Reading(cpu_pct=10, mem_available_mb=16000, idle_seconds=900, cpus=8)


def test_disabled_takes_nothing_even_on_an_idle_machine():
    d = evaluate(Policy(mode="disabled"), IDLE)
    assert (d.accept, d.code) == (False, "mode_disabled")


def test_dedicated_takes_work_while_the_machine_is_in_use():
    busy = Reading(cpu_pct=95, mem_available_mb=10, idle_seconds=0, cpus=8)
    assert evaluate(Policy(mode="dedicated"), busy).accept


def test_workstation_takes_work_when_every_condition_holds():
    d = evaluate(Policy(), IDLE)
    assert (d.accept, d.code, d.input_idle_signal) == (True, "workstation_idle", True)


@pytest.mark.parametrize("idle,ok", [(299.9, False), (300, True), (301, True)])
def test_min_idle_time_boundary_is_inclusive(idle, ok):
    r = Reading(cpu_pct=0, mem_available_mb=99999, idle_seconds=idle, cpus=8)
    d = evaluate(Policy(min_idle_seconds=300), r)
    assert d.accept is ok
    assert ok or d.code == "not_idle"


@pytest.mark.parametrize("mem,ok", [(4095.9, False), (4096, True)])
def test_min_free_memory_boundary_is_inclusive(mem, ok):
    r = Reading(cpu_pct=0, mem_available_mb=mem, idle_seconds=999, cpus=8)
    d = evaluate(Policy(min_free_memory_mb=4096), r)
    assert d.accept is ok
    assert ok or d.code == "low_memory"


@pytest.mark.parametrize("cpu,ok", [(30.1, False), (30, True), (0, True)])
def test_min_free_cpu_boundary_is_inclusive(cpu, ok):
    r = Reading(cpu_pct=cpu, mem_available_mb=99999, idle_seconds=999, cpus=8)
    d = evaluate(Policy(min_free_cpu_pct=70), r)
    assert d.accept is ok
    assert ok or d.code == "low_cpu"


def test_without_an_input_idle_signal_only_cpu_and_memory_decide():
    r = Reading(cpu_pct=10, mem_available_mb=16000, idle_seconds=None, cpus=8)
    d = evaluate(Policy(min_idle_seconds=10**6), r)
    assert d.accept and not d.input_idle_signal
    assert "no input-idle signal" in d.reason
    low = Reading(cpu_pct=10, mem_available_mb=1, idle_seconds=None, cpus=8)
    assert evaluate(Policy(), low).code == "low_memory"


def test_running_leases_always_finish():
    assert evaluate(Policy(mode="disabled"), IDLE).running_leases == "finish"
    assert evaluate(Policy(), Reading(100, 0, 0, 8)).running_leases == "finish"


def test_budget_defaults_follow_the_cpu_allowance():
    b = wp.resolve_budget(Policy(), logical=32)
    assert (b.total, b.sweep_width, b.targeted_width) == (32, 8, 4)
    b = wp.resolve_budget(Policy(cpu_count=2), logical=32)
    assert (b.total, b.sweep_width, b.targeted_width) == (2, 2, 2)


def test_cpu_count_is_capped_by_the_machine_and_scaled_by_the_multiplier():
    assert wp.cpu_allowance(Policy(cpu_count=64), logical=8) == 8
    assert wp.cpu_allowance(Policy(cpu_count=8, cpu_multiplier=0.5), logical=8) == 4
    assert wp.cpu_allowance(Policy(cpu_count=1, cpu_multiplier=0.1), logical=8) == 1


def test_configured_budget_wins_and_widths_never_exceed_total():
    p = Policy(budget=Budget(total=3, sweep_width=10, targeted_width=2))
    b = wp.resolve_budget(p, logical=32)
    assert (b.total, b.sweep_width, b.targeted_width) == (3, 3, 2)


def test_a_full_budget_blocks_new_leases_in_every_mode():
    p = Policy(mode="dedicated", budget=Budget(total=2))
    assert evaluate(p, IDLE, active_workers=1).accept
    d = evaluate(p, IDLE, active_workers=2)
    assert (d.accept, d.code) == (False, "budget_full")


def test_defaults_match_the_issue():
    p = Policy()
    assert (p.mode, p.min_free_cpu_pct) == ("workstation", 70)


def test_own_load_is_left_out_of_the_cpu_and_memory_thresholds():
    # One running lease uses 60% CPU and 6000 MB; the rest of the machine is quiet.
    own_only = Reading(cpu_pct=60, mem_available_mb=1000, idle_seconds=900, cpus=8,
                       own_cpu_pct=60, own_mem_mb=6000)
    assert evaluate(Policy(), own_only, active_workers=1).accept
    # Without the own-load fields the same machine reading is refused.
    plain = Reading(cpu_pct=60, mem_available_mb=1000, idle_seconds=900, cpus=8)
    assert evaluate(Policy(), plain, active_workers=1).code == "low_memory"


def test_load_of_other_processes_is_still_refused_with_own_load_present():
    other_cpu = Reading(cpu_pct=90, mem_available_mb=16000, idle_seconds=900, cpus=8,
                        own_cpu_pct=20, own_mem_mb=0)
    assert evaluate(Policy(), other_cpu).code == "low_cpu"
    other_mem = Reading(cpu_pct=10, mem_available_mb=1000, idle_seconds=900, cpus=8,
                        own_cpu_pct=0, own_mem_mb=2000)
    assert evaluate(Policy(), other_mem).code == "low_memory"


def test_own_load_does_not_change_idle_or_dedicated_or_budget():
    not_idle = Reading(cpu_pct=0, mem_available_mb=16000, idle_seconds=5, cpus=8, own_cpu_pct=50)
    assert evaluate(Policy(), not_idle).code == "not_idle"
    assert evaluate(Policy(budget=Budget(total=1)), IDLE, active_workers=1).code == "budget_full"


# ---- free disk (claunch-f4ucp) ----------------------------------------------- #

@pytest.mark.parametrize("mode", ["dedicated", "workstation"])
@pytest.mark.parametrize("free,ok", [(15359.9, False), (15360, True)])
def test_min_free_disk_applies_in_every_mode_and_is_inclusive(mode, free, ok):
    r = Reading(cpu_pct=0, mem_available_mb=99999, idle_seconds=999, cpus=8,
                disk_free_mb=free, disk_path="C:\\")
    d = evaluate(Policy(mode=mode, min_free_disk_mb=15360), r)
    assert d.accept is ok
    if not ok:
        assert d.code == "low_disk"
        assert d.reason.startswith("C:\\ ") and d.reason.endswith("needs 15360 MB")


def test_the_low_disk_reason_names_the_drive_and_both_numbers():
    r = Reading(cpu_pct=0, mem_available_mb=99999, idle_seconds=999, cpus=8,
                disk_free_mb=9800, disk_path="C:\\")
    d = evaluate(Policy(min_free_disk_mb=15360), r)
    assert (d.code, d.reason) == ("low_disk", "C:\\ 9800 MB free, needs 15360 MB")


def test_disk_is_not_judged_when_off_or_unmeasured():
    r = Reading(cpu_pct=0, mem_available_mb=99999, idle_seconds=999, cpus=8, disk_free_mb=1)
    assert evaluate(Policy(min_free_disk_mb=0), r).accept
    assert evaluate(Policy(min_free_disk_mb=15360), IDLE).accept  # disk_free_mb None


def test_disabled_and_a_full_budget_come_before_low_disk():
    r = Reading(cpu_pct=0, mem_available_mb=99999, idle_seconds=999, cpus=8, disk_free_mb=1)
    assert evaluate(Policy(mode="disabled"), r).code == "mode_disabled"
    assert evaluate(Policy(budget=Budget(total=2)), r, active_workers=2).code == "budget_full"


def test_the_disk_defaults():
    assert (wp.DEFAULT_MIN_FREE_DISK_MB, wp.DEFAULT_SLOT_IDLE_DAYS) == (15360, 7)
    assert Policy().min_free_disk_mb == 15360
