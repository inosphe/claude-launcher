"""The test window's limits are set on the main daemon (claunch-k7x63).

The machine has one window (claunch-afmzw), so it has one set of limits. The
default daemon owns them: it publishes its effective values (config plus the
overrides set on its Window page) into the shared ``window.json``, and a named
instance on the same machine enforces what was published. Two
:class:`WindowManager` objects on one state file stand in for the two daemon
processes, as in ``test_window_machine.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

from claude_launcher.daemon import window as window_mod
from claude_launcher.daemon.window import LimitsNotEditable, WindowManager


def _make(path, instance, owns, caps=(1,), **limits) -> WindowManager:
    shape = dict(window_mod.DEFAULT_LIMITS, **limits)
    return WindowManager(
        None,
        caps=lambda: caps,
        limits=lambda: shape,
        state_path=path,
        cores=32,
        instance=instance,
        owns_limits=owns,
    )


def test_a_sub_daemon_enforces_what_the_main_daemon_published(tmp_path):
    path = tmp_path / "window.json"
    main = _make(path, "", True, caps=(1,), worker_budget=12)
    sub = _make(path, "kimyori", False, caps=(2,), worker_budget=40)
    view = sub.limits_view()
    assert view["source"] == "published" and not view["editable"]
    assert view["values"]["sweep_cap"] == 1
    assert view["values"]["worker_budget"] == 12
    assert sub.status()["caps"] == {"sweep": 1, "targeted": 0, "heavy": 1}
    assert main.limits_view()["editable"]


def test_a_sub_daemon_uses_its_own_config_until_something_is_published(tmp_path):
    sub = _make(tmp_path / "window.json", "kimyori", False, caps=(2,))
    view = sub.limits_view()
    assert view["source"] == "own"
    assert view["values"]["sweep_cap"] == 2
    # A caps source with no targeted entry reads as "no cap" (claunch-eec8a).
    assert view["values"]["targeted_cap"] == 0


def test_a_legacy_one_item_caps_source_leaves_targeted_uncapped(tmp_path):
    """Callers that still pass (sweep_cap,) keep working."""
    w = _make(tmp_path / "window.json", "", True, caps=(1,))
    assert w.status()["caps"] == {"sweep": 1, "targeted": 0, "heavy": 1}
    assert w.limits_view()["values"]["targeted_cap"] == 0


def test_a_two_item_caps_source_reads_the_targeted_cap(tmp_path):
    """Callers that pass (sweep_cap, targeted_cap) set both (claunch-eec8a)."""
    w = _make(tmp_path / "window.json", "", True, caps=(1, 3))
    assert w.status()["caps"] == {"sweep": 1, "targeted": 3, "heavy": 1}
    assert w.limits_view()["values"]["targeted_cap"] == 3


def test_a_targeted_cap_override_is_accepted(tmp_path):
    main = _make(tmp_path / "window.json", "", True)
    main.set_limits({"targeted_cap": 2})
    assert main.limits_view()["values"]["targeted_cap"] == 2
    # None drops the override and the config value (0) applies again.
    main.set_limits({"targeted_cap": None})
    assert main.limits_view()["values"]["targeted_cap"] == 0


def test_only_the_main_daemon_sets_limits(tmp_path):
    path = tmp_path / "window.json"
    main = _make(path, "", True)
    sub = _make(path, "kimyori", False)
    with pytest.raises(LimitsNotEditable):
        sub.set_limits({"worker_budget": 6})
    main.set_limits({"worker_budget": 6, "sweep_cap": 2}, by="cli")
    view = sub.limits_view()
    assert view["values"]["worker_budget"] == 6
    assert view["values"]["sweep_cap"] == 2
    assert view["set_by"] == "cli" and view["set_at"]
    assert sub.status()["caps"]["sweep"] == 2


def test_clearing_an_override_returns_to_the_config_value(tmp_path):
    path = tmp_path / "window.json"
    main = _make(path, "", True, worker_budget=12)
    main.set_limits({"worker_budget": 5})
    assert main.limits_view()["overrides"] == {"worker_budget": 5}
    main.set_limits({"worker_budget": None})
    view = main.limits_view()
    assert view["overrides"] == {}
    assert view["values"]["worker_budget"] == 12


def test_overrides_survive_a_restart_of_the_main_daemon(tmp_path):
    path = tmp_path / "window.json"
    _make(path, "", True).set_limits({"sweep_width": 16})
    again = _make(path, "", True)
    assert again.limits_view()["values"]["sweep_width"] == 16


def test_the_main_daemons_config_edits_are_republished(tmp_path):
    path = tmp_path / "window.json"
    shape = dict(window_mod.DEFAULT_LIMITS, worker_budget=12)
    main = WindowManager(
        None, caps=lambda: (1, 3), limits=lambda: shape, state_path=path,
        cores=32, instance="", owns_limits=True,
    )
    sub = _make(path, "kimyori", False)
    shape["worker_budget"] = 20
    # The owner republishes its effective values on every save.
    main.set_limits({"sweep_width": 9})
    assert sub.limits_view()["values"]["worker_budget"] == 20


@pytest.mark.parametrize("changes", [
    {"worker_budget": -1},
    {"sweep_cap": 99},
    {"targeted_cap": -1},
    {"targeted_cap": 4097},
    {"no_such_limit": 1},
    {"targeted_width": "wide"},
    {"targeted_width": 2.5},
])
def test_a_bad_request_changes_nothing(tmp_path, changes):
    main = _make(tmp_path / "window.json", "", True)
    before = main.limits_view()["values"]
    with pytest.raises(ValueError):
        main.set_limits(changes)
    assert main.limits_view()["values"] == before


def test_a_targeted_cap_refuses_past_the_count_and_a_raise_admits_it(tmp_path):
    """claunch-eec8a: the count cap counts held targeted grants.

    Lanes are off here, so the cap is the only thing that can refuse a
    third run the budget has room for.
    """
    async def run():
        main = _make(
            tmp_path / "window.json", "", True, caps=(1, 2),
            worker_budget=12, lane_targeted=0, lane_sweep=0,
        )
        assert main.status()["caps"] == {"sweep": 1, "targeted": 2, "heavy": 1}
        held = [
            await main.acquire("targeted", session=f"s{i}", pid=os.getpid(),
                               workers=1)
            for i in range(2)
        ]
        assert all(g["granted"] for g in held)
        waiter = asyncio.create_task(
            main.acquire("targeted", session="late", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.05)
        assert not waiter.done()
        main.set_limits({"targeted_cap": 3})
        granted = await asyncio.wait_for(waiter, 5)
        assert granted["granted"]

    asyncio.run(run())


def test_a_release_frees_a_slot_under_the_targeted_cap(tmp_path):
    async def run():
        main = _make(
            tmp_path / "window.json", "", True, caps=(1, 1),
            worker_budget=12, lane_targeted=0, lane_sweep=0,
        )
        first = await main.acquire("targeted", session="a", pid=os.getpid(),
                                   workers=1)
        assert first["granted"]
        refused = await main.acquire("targeted", session="b", pid=os.getpid(),
                                     workers=1)
        assert not refused["granted"]
        assert "targeted cap (1)" in refused["reason"]
        main.release(first["grant_id"])
        second = await main.acquire("targeted", session="b", pid=os.getpid(),
                                    workers=1)
        assert second["granted"]

    asyncio.run(run())


def test_raising_the_budget_admits_a_waiter(tmp_path):
    async def run():
        main = _make(
            tmp_path / "window.json", "", True,
            worker_budget=4, lane_targeted=0, lane_sweep=0,
        )
        first = await main.acquire("targeted", session="a", pid=os.getpid(), workers=4)
        assert first["granted"]
        waiter = asyncio.create_task(
            main.acquire("targeted", session="b", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.05)
        main.set_limits({"worker_budget": 8})
        granted = await asyncio.wait_for(waiter, 5)
        assert granted["granted"]

    asyncio.run(run())


def test_the_limits_block_is_kept_in_the_shared_state_file(tmp_path):
    path = tmp_path / "window.json"
    _make(path, "", True).set_limits({"targeted_per_session": 2}, by="web")
    doc = json.loads(path.read_text(encoding="utf-8"))
    block = doc["limits"]
    assert block["overrides"] == {"targeted_per_session": 2}
    assert block["values"]["targeted_per_session"] == 2
    assert block["by"] == "default" and block["set_by"] == "web"


def test_window_limits_api(home, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    path = tmp_path / "window.json"

    async def run():
        manager = SessionManager(
            idle_threshold=0.5, scrollback=100, restore_default=False
        )
        main = _make(path, "", True)
        sub = _make(path, "kimyori", False)
        headers = {"Authorization": "Bearer secret"}
        main_app = build_app(manager, "secret", started_at=time.monotonic(), window=main)
        sub_app = build_app(manager, "secret", started_at=time.monotonic(), window=sub)
        main_client = TestClient(TestServer(main_app))
        sub_client = TestClient(TestServer(sub_app))
        await main_client.start_server()
        await sub_client.start_server()
        try:
            got = await (await main_client.get(
                "/api/window/limits", headers=headers)).json()
            assert got["editable"] and "worker_budget" in got["values"]
            resp = await main_client.put(
                "/api/window/limits",
                json={"limits": {"worker_budget": 7}, "by": "web"},
                headers=headers,
            )
            assert resp.status == 200
            assert (await resp.json())["values"]["worker_budget"] == 7
            bad = await main_client.put(
                "/api/window/limits", json={"limits": {"sweep_cap": 0}},
                headers=headers,
            )
            assert bad.status == 400
            refused = await sub_client.put(
                "/api/window/limits", json={"limits": {"worker_budget": 3}},
                headers=headers,
            )
            assert refused.status == 409
            assert (await refused.json())["editable"] is False
            status = await (await sub_client.get(
                "/api/window", headers=headers)).json()
            assert status["limits_control"]["values"]["worker_budget"] == 7
            assert status["limits_control"]["source"] == "published"
        finally:
            await main_client.close()
            await sub_client.close()

    asyncio.run(run())


# ---- the config limits are read once per pass (claunch-igq4t) ----------- #
#
# ``_process_queue`` asks for the limits once per queued entry, and each of
# those reads used to call ``store.daemon_config()`` twice. The tests below
# count those calls: the config-derived part is reused for
# ``LIMITS_CONFIG_TTL``, an override lays over it without a read, and an
# injected source (a test's own caps/limits) is never cached.

def _counting_config(monkeypatch, **values) -> list:
    calls: list = []

    def config():
        calls.append(1)
        return dict(window_mod.DEFAULT_LIMITS, window_sweep_cap=1,
                    window_targeted_cap=0, **values)

    monkeypatch.setattr(window_mod.store, "daemon_config", config)
    return calls


def _frozen(w) -> list:
    """Give ``w`` a clock the test walks, and clear the cached config limits."""
    clock = [1000.0]
    w._clock = lambda: clock[0]
    w._config_limits = None
    return clock


def test_the_config_limits_are_read_once_per_ttl(tmp_path, monkeypatch):
    calls = _counting_config(monkeypatch, window_worker_budget=8)
    w = WindowManager(None, state_path=tmp_path / "window.json", cores=32)
    # The constructor already read the config once (it publishes the limits),
    # so the cold path starts here.
    clock = _frozen(w)
    calls.clear()
    for _ in range(10):
        assert w._limits()["worker_budget"] == 8
        clock[0] += window_mod.LIMITS_CONFIG_TTL / 20
    # One read for the caps, one for the limits; the other eight calls are
    # served from the cache.
    assert len(calls) == 2


def test_the_config_limits_are_read_again_after_the_ttl(tmp_path, monkeypatch):
    calls = _counting_config(monkeypatch, window_worker_budget=8)
    w = WindowManager(None, state_path=tmp_path / "window.json", cores=32)
    clock = _frozen(w)
    assert w._limits()["worker_budget"] == 8
    calls.clear()
    clock[0] += window_mod.LIMITS_CONFIG_TTL + 0.01
    assert w._limits()["worker_budget"] == 8
    assert len(calls) == 2


def test_an_override_lands_before_the_cache_expires(tmp_path, monkeypatch):
    calls = _counting_config(monkeypatch, window_worker_budget=8)
    w = WindowManager(None, state_path=tmp_path / "window.json", cores=32)
    _frozen(w)
    assert w._limits()["worker_budget"] == 8
    calls.clear()
    w.set_limits({"worker_budget": 12})
    assert w._all_limits()["worker_budget"] == 12
    # The override is laid over the cached config part, so setting it needs
    # no config read even though the cache is still fresh.
    assert len(calls) == 0


def test_an_injected_limits_source_is_read_on_every_call(tmp_path):
    shape = dict(window_mod.DEFAULT_LIMITS, worker_budget=4)
    seen: list = []

    def limits():
        seen.append(1)
        return dict(shape)

    w = WindowManager(
        None, caps=lambda: (1,), limits=limits,
        state_path=tmp_path / "window.json", cores=32,
    )
    w._limits()
    before = len(seen)
    w._limits()
    assert len(seen) == before + 1
