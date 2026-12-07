"""The daemon's two thread pools (claunch-d18v8)."""

from __future__ import annotations

import asyncio
import contextvars
import sys
import sysconfig
import threading

import pytest

from claude_launcher.daemon import pools


@pytest.fixture(autouse=True)
def _no_pool_left_behind():
    yield
    pools.shutdown()


def test_sizes_follow_the_core_count_unless_configured(monkeypatch):
    monkeypatch.setattr(pools.os, "cpu_count", lambda: 24)
    assert pools.interactive_size() == 28
    assert pools.background_size() == 6
    monkeypatch.setattr(pools.os, "cpu_count", lambda: 2)
    assert pools.interactive_size() == 6
    assert pools.background_size() == 2
    monkeypatch.setattr(pools.os, "cpu_count", lambda: 128)
    assert pools.interactive_size() == 32
    assert pools.background_size() == 8
    assert pools.interactive_size(5) == 5
    assert pools.background_size(3) == 3


def test_each_pool_runs_on_its_own_named_threads():
    async def main():
        sizes = pools.install(asyncio.get_running_loop(), {})
        inter = await asyncio.to_thread(lambda: threading.current_thread().name)
        back = await pools.background(lambda: threading.current_thread().name)
        return sizes, inter, back

    sizes, inter, back = asyncio.run(main())
    assert sizes == {"interactive": pools.interactive_size(), "background": pools.background_size()}
    assert inter.startswith("interactive")
    assert back.startswith("background")


def test_a_saturated_background_pool_does_not_delay_the_interactive_one():
    release = threading.Event()

    async def main():
        loop = asyncio.get_running_loop()
        pools.install(loop, {"thread_pool_background": 2})
        started = [threading.Event(), threading.Event()]
        busy = [
            asyncio.create_task(pools.background(lambda e=e: (e.set(), release.wait(10))))
            for e in started
        ]
        for e in started:
            assert await loop.run_in_executor(None, e.wait, 5)
        # Both background workers are held; a third background job queues ...
        queued = asyncio.create_task(pools.background(lambda: "late"))
        await asyncio.sleep(0.05)
        assert not queued.done()
        # ... while interactive work answers at once.
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "now"), 2) == "now"
        release.set()
        await asyncio.gather(*busy)
        return await queued

    try:
        assert asyncio.run(main()) == "late"
    finally:
        release.set()


def test_background_carries_context_variables():
    var = contextvars.ContextVar("v", default="unset")

    async def main():
        pools.install(asyncio.get_running_loop(), {})
        var.set("kept")
        return await pools.background(var.get)

    assert asyncio.run(main()) == "kept"


def test_background_without_an_installed_pool_still_runs():
    async def main():
        return await pools.background(lambda a, b=0: a + b, 1, b=2)

    assert asyncio.run(main()) == 3


def test_background_exceptions_reach_the_caller():
    async def main():
        pools.install(asyncio.get_running_loop(), {})
        await pools.background(int, "x")

    with pytest.raises(ValueError):
        asyncio.run(main())


@pytest.mark.parametrize("free_threaded, gil_on, build, reenabled", [
    (0, True, "gil", False),
    (1, False, "free-threaded", False),
    (1, True, "free-threaded", True),
])
def test_gil_state_names_the_build_and_the_live_gil(monkeypatch, free_threaded, gil_on, build, reenabled):
    real = sysconfig.get_config_var
    monkeypatch.setattr(
        sysconfig, "get_config_var",
        lambda name: free_threaded if name == "Py_GIL_DISABLED" else real(name))
    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: gil_on, raising=False)
    state = pools.gil_state()
    assert state["build"] == build
    assert state["gil"] is gil_on
    assert state["reenabled"] is reenabled
    assert state["python"].count(".") == 2


def test_tune_gil_shortens_the_switch_interval_only_with_the_gil_on(monkeypatch):
    # claunch-6oxg6 (C): with the GIL on, each GIL-releasing call on the loop
    # thread waited up to the switch interval to take it back.
    import sys
    from claude_launcher import store
    from claude_launcher.daemon import pools as pools_mod

    original = sys.getswitchinterval()
    try:
        monkeypatch.setattr(pools_mod, "gil_state", lambda: {"gil": True})
        out = pools_mod.tune_gil({})
        assert out["changed"] and abs(sys.getswitchinterval() - pools_mod.GIL_SWITCH_INTERVAL) < 1e-9
        sys.setswitchinterval(original)
        assert not pools_mod.tune_gil({"gil_switch_interval": 0})["changed"]
        assert sys.getswitchinterval() == original
        pools_mod.tune_gil({"gil_switch_interval": "x"})
        assert abs(sys.getswitchinterval() - pools_mod.GIL_SWITCH_INTERVAL) < 1e-9
        sys.setswitchinterval(original)
        monkeypatch.setattr(pools_mod, "gil_state", lambda: {"gil": False})
        assert not pools_mod.tune_gil({"gil_switch_interval": 0.0001})["changed"]
        assert sys.getswitchinterval() == original
        assert store.DAEMON_DEFAULTS["gil_switch_interval"] == pools_mod.GIL_SWITCH_INTERVAL
    finally:
        sys.setswitchinterval(original)


def test_branch_read_is_its_own_metered_pool():
    from claude_launcher.daemon import executor_meter

    async def main():
        pools.install(asyncio.get_running_loop(), {})
        pool = pools.branch_read()
        name = await asyncio.get_running_loop().run_in_executor(
            pool, lambda: threading.current_thread().name)
        return pool, name

    pool, name = asyncio.run(main())
    assert name.startswith(pools.BRANCH_READ)
    assert pool._max_workers == pools.BRANCH_READ_WORKERS
    if executor_meter.enabled_from_env():
        assert pools.BRANCH_READ in executor_meter.meters()
