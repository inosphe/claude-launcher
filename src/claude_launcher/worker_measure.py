"""Machine measurements for the worker policy.

CPU and memory come from ``daemon.sysperf`` (psutil, then procfs or Win32).
Input idle time is read where the OS has it: ``GetLastInputInfo`` on Windows
and the HID idle time (``ioreg``) on macOS. Linux, WSL and headless hosts have
no such signal, so ``input_idle_seconds`` returns None there and the policy
falls back to CPU and memory (claunch-i5bqz d-idle).

Every OS call takes an injected callable so the other platforms' branches are
testable on any host.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from typing import Callable, Optional

from .worker_policy import Reading

_HID_IDLE = re.compile(r'"HIDIdleTime"\s*=\s*(\d+)')


def windows_idle_seconds(api=None) -> Optional[float]:  # pragma: no cover - thin ctypes wrapper
    """Seconds since the last keyboard or mouse input (GetLastInputInfo)."""
    if api is None:
        import ctypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        def api() -> Optional[tuple]:
            info = LASTINPUTINFO()
            info.cbSize = ctypes.sizeof(LASTINPUTINFO)
            if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                return None
            return info.dwTime, ctypes.windll.kernel32.GetTickCount()

    return idle_from_ticks(api())


def idle_from_ticks(pair: Optional[tuple]) -> Optional[float]:
    """``(last_input_tick_ms, now_tick_ms)`` -> idle seconds. Both are 32-bit
    millisecond counters that wrap every 49.7 days, so the difference is taken
    modulo 2**32."""
    if pair is None:
        return None
    last, now = pair
    return ((now - last) % (1 << 32)) / 1000.0


def parse_hid_idle(text: str) -> Optional[float]:
    """Seconds from ``ioreg -c IOHIDSystem`` output (HIDIdleTime is in ns)."""
    match = _HID_IDLE.search(text or "")
    return int(match.group(1)) / 1e9 if match else None


def macos_idle_seconds(run: Optional[Callable[[], str]] = None) -> Optional[float]:
    if run is None:
        def run() -> str:
            return subprocess.run(
                ["ioreg", "-c", "IOHIDSystem", "-d", "4"],
                capture_output=True, text=True, timeout=5, check=False,
            ).stdout
    try:
        return parse_hid_idle(run())
    except (OSError, subprocess.SubprocessError):
        return None


def input_idle_seconds(
    platform: Optional[str] = None,
    *,
    windows: Optional[Callable[[], Optional[float]]] = None,
    macos: Optional[Callable[[], Optional[float]]] = None,
) -> Optional[float]:
    """Idle seconds on this platform, or None when it has no signal."""
    platform = platform or sys.platform
    try:
        if platform == "win32":
            return (windows or windows_idle_seconds)()
        if platform == "darwin":
            return (macos or macos_idle_seconds)()
    except Exception:
        return None
    return None


def reading_from_sample(sample: dict, idle: Optional[float]) -> Reading:
    """A policy reading from one ``sysperf.sample`` result."""
    mem_total = sample.get("mem_total") or 0
    mem_used = sample.get("mem_used") or 0
    return Reading(
        cpu_pct=float(sample.get("cpu_pct") or 0.0),
        mem_available_mb=max(mem_total - mem_used, 0) / (1024 * 1024),
        idle_seconds=idle,
        cpus=sample.get("cpus"),
    )


def measure(
    *,
    interval: float = 0.5,
    counters: Optional[Callable[[], dict]] = None,
    sleep: Callable[[float], None] = time.sleep,
    idle: Optional[Callable[[], Optional[float]]] = None,
) -> Reading:
    """Two counter readings ``interval`` seconds apart give the CPU use; the
    memory figure and the idle time are taken at the second one."""
    from .daemon import sysperf

    counters = counters or sysperf.read_counters
    first = counters()
    sleep(interval)
    second = counters()
    return reading_from_sample(
        sysperf.sample(first, second), (idle or input_idle_seconds)()
    )
