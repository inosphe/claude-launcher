"""Machine policy of a test worker: may it take a new lease right now?

Pure decision logic with no I/O and no dependency on the daemon. The inputs
are the policy (what the owner configured) and one reading of the machine;
the output is a :class:`Decision` with a stable ``code`` and a readable
``reason``. The configuration file, the measurement and the settings page
live in ``worker_config``, ``worker_measure`` and ``worker_settings``.

The model follows the Unreal Horde Agent settings:

* ``dedicated``   -- take work whether or not somebody uses the machine.
* ``workstation`` -- take work only while the machine is idle: nobody has
  touched the keyboard or mouse for ``min_idle_seconds`` (when the platform
  reports it), at least ``min_free_memory_mb`` of memory is available and at
  least ``min_free_cpu_pct`` percent of the CPU is unused.
* ``disabled``    -- take no work.

Rules worth knowing:

* Every threshold is inclusive: exactly ``min_free_cpu_pct`` free is enough.
* The idle, memory and CPU thresholds apply to ``workstation`` only. A
  dedicated machine is bounded by its budget instead.
* A platform without an input-idle signal (WSL, headless Linux) is judged on
  CPU and memory alone and the decision says so (``input_idle_signal`` is
  False; claunch-i5bqz d-idle).
* The worker's own load (``Reading.own_cpu_pct``, ``own_mem_mb``) is left out of
  the memory and CPU comparison, so a running lease does not make the machine
  look busy to the next lease. Idle time is unaffected.
* Free disk (claunch-f4ucp) applies in ``dedicated`` and ``workstation``
  alike: a lease needs room for its checkout and build whatever the mode.
  ``Reading.disk_free_mb`` is measured on the volume holding the worker's
  checkout slots; below ``min_free_disk_mb`` no lease is taken (code
  ``low_disk``). ``min_free_disk_mb`` 0 turns the check off, and a reading
  without a disk measurement (``None``) is not judged on disk.
* A lease that is already running is never cancelled by a policy change or a
  failed condition: it runs to its end and only new leases are refused
  (``Decision.running_leases == "finish"``).
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from typing import Optional

MODE_DEDICATED = "dedicated"
MODE_WORKSTATION = "workstation"
MODE_DISABLED = "disabled"
MODES = (MODE_DEDICATED, MODE_WORKSTATION, MODE_DISABLED)

DEFAULT_MODE = MODE_WORKSTATION
DEFAULT_MIN_IDLE_SECONDS = 300
DEFAULT_MIN_FREE_MEMORY_MB = 4096
DEFAULT_MIN_FREE_CPU_PCT = 70
DEFAULT_CPU_MULTIPLIER = 1.0
#: Free disk a lease needs on the slots volume (claunch-f4ucp, user decision
#: th-16de28: a checkout plus a build takes about 7 GB on horde-uba-2).
DEFAULT_MIN_FREE_DISK_MB = 15360
#: Days a free checkout slot may go unused before it is removed.
DEFAULT_SLOT_IDLE_DAYS = 7

#: Class ceilings the budget defaults mirror (store.DAEMON_DEFAULTS:
#: window_sweep_width 8, window_targeted_width 4, window_worker_budget 12).
DEFAULT_SWEEP_WIDTH = 8
DEFAULT_TARGETED_WIDTH = 4


def logical_cpus() -> int:
    return os.cpu_count() or 1


@dataclass(frozen=True)
class Budget:
    """Worker budget: how many pytest workers in total and per class. ``None``
    means "derive from the CPU allowance" (:func:`resolve_budget`)."""

    total: Optional[int] = None
    sweep_width: Optional[int] = None
    targeted_width: Optional[int] = None


@dataclass(frozen=True)
class Policy:
    mode: str = DEFAULT_MODE
    min_idle_seconds: float = DEFAULT_MIN_IDLE_SECONDS
    min_free_memory_mb: float = DEFAULT_MIN_FREE_MEMORY_MB
    min_free_cpu_pct: float = DEFAULT_MIN_FREE_CPU_PCT
    min_free_disk_mb: float = DEFAULT_MIN_FREE_DISK_MB
    #: Upper bound on the CPUs the worker may use; None means every logical CPU.
    cpu_count: Optional[int] = None
    cpu_multiplier: float = DEFAULT_CPU_MULTIPLIER
    budget: Budget = field(default_factory=Budget)


@dataclass(frozen=True)
class Reading:
    """One measurement of the machine. ``idle_seconds`` is None where the
    platform has no input-idle signal."""

    cpu_pct: float
    mem_available_mb: float
    idle_seconds: Optional[float] = None
    cpus: Optional[int] = None
    #: Load the worker's own running leases cause. The workstation CPU and
    #: memory thresholds are judged without it, so one running lease does not
    #: block the next one inside the budget. ``worker_usage.UsageMeter``
    #: supplies it (claunch-i5bqz.2). Units: ``own_cpu_pct`` is percent of
    #: the whole machine's CPU, the same scale as ``cpu_pct`` (CPU time of
    #: the lease process trees / wall time / logical CPUs * 100), so the two
    #: subtract directly; ``own_mem_mb`` is their resident set in MiB, the
    #: unit of ``mem_available_mb`` (claunch-i5bqz.7).
    own_cpu_pct: float = 0.0
    own_mem_mb: float = 0.0
    #: Free disk in MiB on the volume holding the checkout slots, and that
    #: volume's mount point or drive (``C:\``) for the reason text; None
    #: when it could not be measured (claunch-f4ucp).
    disk_free_mb: Optional[float] = None
    disk_path: str = ""


@dataclass(frozen=True)
class Decision:
    accept: bool
    code: str
    reason: str
    input_idle_signal: bool
    #: What happens to leases that already run: always "finish".
    running_leases: str = "finish"

    def to_dict(self) -> dict:
        return asdict(self)


def cpu_allowance(policy: Policy, logical: Optional[int] = None) -> int:
    """CPUs the worker may use: ``min(cpu_count, logical) * cpu_multiplier``,
    rounded down, at least 1."""
    logical = logical or logical_cpus()
    cap = logical if policy.cpu_count is None else min(policy.cpu_count, logical)
    return max(1, int(cap * policy.cpu_multiplier))


def resolve_budget(policy: Policy, logical: Optional[int] = None) -> Budget:
    """The budget in force: configured values, the rest derived from the CPU
    allowance. ``total`` defaults to the allowance, a class width to its
    ceiling clipped by ``total``."""
    total = policy.budget.total or cpu_allowance(policy, logical)
    sweep = policy.budget.sweep_width or min(DEFAULT_SWEEP_WIDTH, total)
    targeted = policy.budget.targeted_width or min(DEFAULT_TARGETED_WIDTH, total)
    return Budget(total=total, sweep_width=min(sweep, total), targeted_width=min(targeted, total))


def low_disk(policy: Policy, reading: Reading) -> bool:
    """Whether the slots volume has less free disk than the policy needs."""
    return (policy.min_free_disk_mb > 0 and reading.disk_free_mb is not None
            and reading.disk_free_mb < policy.min_free_disk_mb)


def evaluate(policy: Policy, reading: Reading, *, active_workers: int = 0) -> Decision:
    """May a new lease be taken now? ``active_workers`` counts the budget
    already spent by running leases."""
    signal = reading.idle_seconds is not None
    if policy.mode == MODE_DISABLED:
        return Decision(False, "mode_disabled", "mode is disabled", signal)
    if policy.mode not in MODES:
        return Decision(False, "mode_unknown", f"unknown mode {policy.mode!r}", signal)
    budget = resolve_budget(policy, reading.cpus)
    if active_workers >= budget.total:
        return Decision(
            False, "budget_full",
            f"budget full: {active_workers} of {budget.total} workers in use", signal,
        )
    if low_disk(policy, reading):
        where = f"{reading.disk_path} " if reading.disk_path else ""
        return Decision(
            False, "low_disk",
            f"{where}{reading.disk_free_mb:.0f} MB free, needs {policy.min_free_disk_mb:.0f} MB",
            signal,
        )
    if policy.mode == MODE_DEDICATED:
        return Decision(True, "dedicated", "dedicated: accepts work regardless of use", signal)
    # Workstation: idle, memory and CPU conditions.
    if signal and reading.idle_seconds < policy.min_idle_seconds:
        return Decision(
            False, "not_idle",
            f"input {reading.idle_seconds:.0f}s ago, needs {policy.min_idle_seconds:.0f}s idle",
            signal,
        )
    mem_free = reading.mem_available_mb + max(0.0, reading.own_mem_mb)
    if mem_free < policy.min_free_memory_mb:
        return Decision(
            False, "low_memory",
            f"{mem_free:.0f} MB free, needs {policy.min_free_memory_mb:.0f} MB",
            signal,
        )
    free_cpu = 100.0 - max(0.0, reading.cpu_pct - max(0.0, reading.own_cpu_pct))
    if free_cpu < policy.min_free_cpu_pct:
        return Decision(
            False, "low_cpu",
            f"{free_cpu:.0f}% CPU free, needs {policy.min_free_cpu_pct:.0f}%",
            signal,
        )
    note = "" if signal else " (no input-idle signal on this platform: CPU and memory only)"
    return Decision(True, "workstation_idle", "workstation: conditions met" + note, signal)
