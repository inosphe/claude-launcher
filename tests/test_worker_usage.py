"""The worker's own load (Reading.own_cpu_pct / own_mem_mb, claunch-i5bqz.2)."""

from __future__ import annotations

import os

import pytest

from claude_launcher import worker_usage as wu

MiB = 1024 * 1024


def test_parse_proc_stat_counts_from_the_last_paren():
    text = "123 (py (a) b) S 7 0 0 0 -1 0 0 0 0 0 150 50 0 0 20 0 1 0 0 0 2048 0"
    assert wu.parse_proc_stat(text, 0.01, 4096) == (7, 2.0, 2048 * 4096)
    assert wu.parse_proc_stat("garbage", 0.01, 4096) is None
    assert wu.parse_proc_stat("1 (x) S", 0.01, 4096) is None


def test_descendants_follow_the_tree_only():
    table = {10: (1, 0, 0), 11: (10, 0, 0), 12: (11, 0, 0), 20: (1, 0, 0)}
    assert wu.descendants(table, [10]) == {10, 11, 12}
    assert wu.descendants(table, [99]) == set()


def test_meter_reports_machine_percent_and_mib():
    clock = [0.0]
    tables = [
        {10: (1, 1.0, 100 * MiB), 11: (10, 1.0, 50 * MiB), 20: (1, 0.0, 999 * MiB)},
        # 2 s later: the tree used 4 CPU-seconds; the unrelated process 20 is ignored.
        {10: (1, 3.0, 100 * MiB), 11: (10, 3.0, 50 * MiB), 20: (1, 9.0, 999 * MiB)},
    ]
    m = wu.UsageMeter(lambda: tables.pop(0), source="t", cpus=4, clock=lambda: clock[0])
    cpu, mem = m.sample([10])
    assert cpu == 0.0 and mem == pytest.approx(150.0)
    clock[0] = 2.0
    cpu, mem = m.sample([10])
    # 4 CPU-seconds / (2 s * 4 CPUs) * 100 = 50 % of the machine.
    assert cpu == pytest.approx(50.0) and mem == pytest.approx(150.0)


def test_meter_without_a_reader_or_roots_reports_zero():
    m = wu.UsageMeter(None, source="none", cpus=2)
    assert m.sample([1, 2]) == (0.0, 0.0)
    m = wu.UsageMeter(lambda: {1: (0, 5.0, MiB)}, source="t", cpus=2)
    assert m.sample([]) == (0.0, 0.0)


def test_meter_survives_a_failing_read():
    def boom():
        raise OSError("race")

    assert wu.UsageMeter(boom, source="t").sample([1]) == (0.0, 0.0)


@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="procfs only")
def test_procfs_table_sees_this_process():
    table = wu.procfs_table()
    assert os.getpid() in table and table[os.getpid()][2] > 0
