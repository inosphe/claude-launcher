"""Worker lanes in the measurement window (claunch-xavjh, ``daemon/window.py``).

The budget is cut into lane A (targeted only), lane B (sweep only) and lane C
(the rest, either class). What is pinned here is the operator's ruling in
thread th-30da07: a sweep no longer needs an empty window, small tests keep
running in lane A through a sweep, a sweep that asks for 8 starts at 4 when 4
are free, and neither class can hold the other off indefinitely.
"""

from __future__ import annotations

import asyncio
import json
import os
import time as _time
from datetime import datetime, timezone

from claude_launcher.daemon import window as window_mod
from claude_launcher.daemon.window import WindowManager


def _make(tmp_path, caps=(1, 0), cores=32, **limits) -> WindowManager:
    # Budget 12, lanes A 4 / B 4 / C 4 unless a test says otherwise.
    shape = dict(window_mod.DEFAULT_LIMITS, **limits)
    return WindowManager(
        None,
        caps=lambda: caps,
        limits=lambda: shape,
        state_path=tmp_path / "window.json",
        cores=cores,
    )


def _pid() -> int:
    return os.getpid()


def test_default_limits_turn_lanes_on(tmp_path):
    w = _make(tmp_path)
    assert w.status()["lanes"] == {
        "targeted": 4, "sweep": 4, "shared": 4, "targeted_used": 0, "sweep_used": 0,
    }


def test_both_lanes_zero_restore_the_exclusive_sweep(tmp_path):
    async def run():
        w = _make(tmp_path, lane_targeted=0, lane_sweep=0)
        assert w.status()["lanes"] is None
        sweep = await w.acquire("sweep", session="s", pid=_pid())
        assert sweep["granted"]
        targeted = await w.acquire("targeted", session="t", pid=_pid(), workers=1)
        assert not targeted["granted"]
        assert "a sweep holds the window" in targeted["reason"]

    asyncio.run(run())


def test_a_budget_of_zero_turns_lanes_off(tmp_path):
    w = _make(tmp_path, worker_budget=0)
    assert w.status()["lanes"] is None


def test_targeted_runs_keep_lane_a_while_a_sweep_holds(tmp_path):
    async def run():
        w = _make(tmp_path)
        sweep = await w.acquire("sweep", session="s", pid=_pid())
        assert sweep["granted"]
        assert sweep["advisory_n"] == 8  # B 4 + C 4
        first = await w.acquire("targeted", session="t1", pid=_pid(), workers=2)
        second = await w.acquire("targeted", session="t2", pid=_pid(), workers=2)
        assert first["granted"] and second["granted"]
        third = await w.acquire("targeted", session="t3", pid=_pid(), workers=1)
        assert not third["granted"]
        assert "lane A (4)" in third["reason"]
        lanes = w.status()["lanes"]
        assert lanes["targeted_used"] == 4 and lanes["sweep_used"] == 8

    asyncio.run(run())


def test_a_sweep_asking_for_eight_starts_at_four_when_four_are_free(tmp_path):
    async def run():
        w = _make(tmp_path)
        # Targeted runs fill lane A and lane C.
        held = [
            await w.acquire("targeted", session=f"t{i}", pid=_pid(), workers=n)
            for i, n in enumerate((4, 2, 2))
        ]
        assert all(g["granted"] for g in held)
        assert w.status()["lanes"]["targeted_used"] == 8
        sweep = await w.acquire("sweep", session="s", pid=_pid(), workers=8)
        assert sweep["granted"]
        assert sweep["advisory_n"] == 4  # lane B, not a wait for all 8

    asyncio.run(run())


def test_a_holding_sweep_closes_lane_c_until_targeted_fall_back_to_lane_a(tmp_path):
    async def run():
        w = _make(tmp_path)
        a = await w.acquire("targeted", session="t1", pid=_pid(), workers=4)
        c = await w.acquire("targeted", session="t2", pid=_pid(), workers=4)
        sweep = await w.acquire("sweep", session="s", pid=_pid())
        assert a["granted"] and c["granted"] and sweep["granted"]
        assert sweep["advisory_n"] == 4
        # The runs in lane C finish beside the sweep; no new one enters C.
        w.release(c["grant_id"])
        refused = await w.acquire("targeted", session="t3", pid=_pid(), workers=1)
        assert not refused["granted"]
        assert "lane A (4) while a sweep holds or waits" in refused["reason"]
        w.release(a["grant_id"])
        back = await w.acquire("targeted", session="t3", pid=_pid(), workers=4)
        assert back["granted"] and back["advisory_n"] == 4
        rows = {r["grant_id"]: r for r in w.history(days=1)["entries"]}
        # The sweep's start overlapped A's 4 and C's 4.
        w.release(sweep["grant_id"])
        rows = {r["grant_id"]: r for r in w.history(days=1)["entries"]}
        assert rows[sweep["grant_id"]]["overlap_workers"] == 8

    asyncio.run(run())


def test_a_queued_sweep_leaves_lane_a_open_to_new_targeted(tmp_path):
    async def run():
        w = _make(tmp_path, caps=(1, 0))
        first = await w.acquire("sweep", session="s1", pid=_pid())
        assert first["granted"]
        waiting = asyncio.create_task(
            w.acquire("sweep", session="s2", pid=_pid(), wait=5)
        )
        await asyncio.sleep(0.05)
        assert not waiting.done()  # the sweep cap
        newcomer = await w.acquire("targeted", session="t", pid=_pid(), workers=4)
        assert newcomer["granted"] and newcomer["advisory_n"] == 4
        w.release(first["grant_id"])
        second = await asyncio.wait_for(waiting, 2)
        assert second["granted"]

    asyncio.run(run())


def test_targeted_runs_use_lanes_a_and_c_without_a_sweep(tmp_path):
    async def run():
        w = _make(tmp_path, targeted_width=8)
        big = await w.acquire("targeted", session="t1", pid=_pid())
        assert big["granted"] and big["advisory_n"] == 8  # A 4 + C 4
        more = await w.acquire("targeted", session="t2", pid=_pid(), workers=1)
        assert not more["granted"]
        assert "lanes A+C (8)" in more["reason"]
        # Lane B is the sweep's: a sweep starts at once, on B's 4.
        sweep = await w.acquire("sweep", session="s", pid=_pid())
        assert sweep["granted"] and sweep["advisory_n"] == 4

    asyncio.run(run())


def test_min_workers_lets_a_sweep_start_narrower_or_insists_on_more(tmp_path):
    async def run():
        w = _make(tmp_path, sweep_min_width=6)
        # Asking for 3 caps the floor at 3 too.
        small = await w.acquire("sweep", session="s1", pid=_pid(), workers=3)
        assert small["granted"] and small["advisory_n"] == 3
        w.release(small["grant_id"])
        await w.acquire("targeted", session="t1", pid=_pid(), workers=4)
        await w.acquire("targeted", session="t2", pid=_pid(), workers=4)
        # B+C have 4 free: below this daemon's floor of 6 ...
        floor = await w.acquire("sweep", session="s2", pid=_pid())
        assert not floor["granted"]
        assert "this sweep starts at 6" in floor["reason"]
        # ... and a request may lower its own floor.
        low = await w.acquire("sweep", session="s3", pid=_pid(), min_workers=2)
        assert low["granted"] and low["advisory_n"] == 4

    asyncio.run(run())


def test_the_sweep_cap_still_counts_grants(tmp_path):
    async def run():
        w = _make(tmp_path, caps=(1, 0))
        first = await w.acquire("sweep", session="s1", pid=_pid(), workers=4)
        assert first["granted"]
        second = await w.acquire("sweep", session="s2", pid=_pid(), workers=4)
        assert not second["granted"]
        assert "sweep cap (1)" in second["reason"]

    asyncio.run(run())


def test_lanes_shrink_with_a_smaller_budget(tmp_path):
    # Lanes A 4 / B 4 do not fit a budget of 6: both scale to 3, C is empty.
    w = _make(tmp_path, worker_budget=6)
    lanes = w.status()["lanes"]
    assert (lanes["targeted"], lanes["sweep"], lanes["shared"]) == (3, 3, 0)
    w = _make(tmp_path, worker_budget=4)
    lanes = w.status()["lanes"]
    assert lanes["targeted"] + lanes["sweep"] + lanes["shared"] == 4
    assert lanes["targeted"] >= 1 and lanes["sweep"] >= 1


def test_a_sweep_floor_above_its_lanes_still_grants(tmp_path):
    async def run():
        w = _make(tmp_path, worker_budget=4)  # B+C = 3 < sweep_min_width 4
        sweep = await w.acquire("sweep", session="s", pid=_pid())
        assert sweep["granted"]
        a, b, c = w._lanes()
        assert b + c < 4
        assert sweep["advisory_n"] == b + c

    asyncio.run(run())


def test_unwindowed_load_counts_as_targeted(tmp_path):
    class Scan:
        def snapshot(self):
            return {"charge": True, "groups": [
                {"session": "x", "processes": 6, "workers": 6},
            ]}

        def view(self):
            return {}

    async def run():
        w = _make(tmp_path)
        w.unwindowed = Scan()
        # The scan charges min(6, targeted width 4) = 4: lane A is full.
        assert w.status()["lanes"]["targeted_used"] == 4
        sweep = await w.acquire("sweep", session="s", pid=_pid())
        assert sweep["granted"] and sweep["advisory_n"] == 8
        t = await w.acquire("targeted", session="t", pid=_pid(), workers=1)
        assert not t["granted"]

    asyncio.run(run())


def test_overlap_workers_records_the_peak_beside_each_grant(tmp_path):
    async def run():
        w = _make(tmp_path)
        sweep = await w.acquire("sweep", session="s", pid=_pid())
        t1 = await w.acquire("targeted", session="t1", pid=_pid(), workers=3)
        w.release(t1["grant_id"])
        t2 = await w.acquire("targeted", session="t2", pid=_pid(), workers=1)
        w.release(t2["grant_id"])
        w.release(sweep["grant_id"])
        rows = {r["grant_id"]: r for r in w.history(days=1)["entries"]}
        assert rows[sweep["grant_id"]]["overlap_workers"] == 3
        assert rows[t1["grant_id"]]["overlap_workers"] == 8
        lines = (tmp_path / "window-history.jsonl").read_text().splitlines()
        assert any(json.loads(l).get("overlap_workers") == 3 for l in lines)

    asyncio.run(run())


class _WallClock:
    """The wall clock ``daemon/window.py`` reads, held still by the test.

    Aging compares ``time.time()`` with the entry's ``enqueued_at``; both come
    from here, so the queue in the state file carries this clock's stamps and
    a reload reads the same wait back. ``monotonic`` and the rest stay real.
    """

    def __init__(self, now: float) -> None:
        self.now = now

    def time(self) -> float:
        return self.now

    def utcnow(self) -> str:
        return datetime.fromtimestamp(self.now, timezone.utc).isoformat(timespec="seconds")

    def __getattr__(self, name):
        return getattr(_time, name)


def test_aging_lifts_a_background_sweep_past_newer_requests(tmp_path, monkeypatch):
    # The real wall clock made this test fail two ways (claunch-x93nc):
    # enqueued_at is kept to the second, so the newer request aged up to 1s
    # early and took the window (TimeoutError below); and this machine's wall
    # clock steps back ~0.8s about every 31s, so the background sweep could
    # read as not yet aged (the queue order assert). The test moves the clock
    # itself instead of sleeping.
    clock = _WallClock(1_800_000_000.0)  # a whole second: nothing truncated
    monkeypatch.setattr(window_mod, "time", clock)
    monkeypatch.setattr(window_mod, "_utcnow", clock.utcnow)

    async def run():
        # aging_seconds is 600 by default; 1 keeps the numbers small.
        w = _make(tmp_path, caps=(1, 0), aging_seconds=1)
        holder = await w.acquire("sweep", session="s0", pid=_pid())
        background = asyncio.create_task(
            w.acquire("sweep", session="bg", pid=_pid(), priority=-1, wait=10)
        )
        await asyncio.sleep(0.05)
        clock.now += 1.5
        # The background sweep has waited past aging_seconds: a new default
        # request no longer outranks it and queues behind it. The clock stays
        # still from here, so the newer request cannot age past it.
        normal = asyncio.create_task(
            w.acquire("sweep", session="s1", pid=_pid(), wait=10)
        )
        await asyncio.sleep(0.05)
        assert [q["session"] for q in w._queue] == ["bg", "s1"]
        w.release(holder["grant_id"])
        granted = await asyncio.wait_for(background, 3)
        assert granted["granted"]
        assert not normal.done()
        w.release(granted["grant_id"])
        assert (await asyncio.wait_for(normal, 3))["granted"]

    asyncio.run(run())


def test_aging_off_keeps_priority_order(tmp_path):
    w = _make(tmp_path, aging_seconds=0)
    old = {"priority": -1, "enqueued_at": "2000-01-01T00:00:00+00:00"}
    assert w._ranked(old) == -1
    w2 = _make(tmp_path / "b", aging_seconds=600)
    assert w2._ranked(old) == 0
    assert w2._ranked({"priority": 0, "enqueued_at": window_mod._utcnow()}) == 0


def test_lane_limits_are_editable_and_bounded():
    assert window_mod.validate_limits({"lane_targeted": 6}) == {"lane_targeted": 6}
    assert window_mod.validate_limits({"lane_sweep": 0}) == {"lane_sweep": 0}
    for bad in ({"sweep_min_width": 0}, {"aging_seconds": -1}):
        try:
            window_mod.validate_limits(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad} accepted")


def test_targeted_grants_have_no_count_cap_only_lanes_a_and_c(tmp_path):
    """claunch-xavjh.5: Targeted 3/3 with the budget half free is gone.

    Budget 7 (lanes A 2 / B 2 / C 3, the live shape after an AIMD cut):
    five sessions asking for one worker each all run at once -- A+C is 5 --
    and the sixth waits on the lanes, not on a count.
    """
    async def run():
        w = _make(tmp_path, worker_budget=7, lane_targeted=2, lane_sweep=2)
        grants = [
            await w.acquire("targeted", session=f"t{i}", pid=_pid(), workers=1)
            for i in range(5)
        ]
        assert all(g["granted"] for g in grants), [g.get("reason") for g in grants]
        sixth = await w.acquire("targeted", session="t5", pid=_pid(), workers=1)
        assert not sixth["granted"]
        assert "lanes A+C (5) are spent" in sixth["reason"]
        assert "targeted cap" not in sixth["reason"]
        # The count cap is off by default (claunch-eec8a): the cap is
        # reported, at 0, and the lanes are what refuse the sixth run.
        assert w.status()["caps"] == {"sweep": 1, "targeted": 0, "heavy": 1}

    asyncio.run(run())


def test_a_targeted_cap_bounds_grants_before_the_lanes_do(tmp_path):
    """claunch-eec8a: a set cap counts grants; 0 leaves the lanes to refuse."""
    async def run():
        w = _make(tmp_path, caps=(1, 3), worker_budget=12)
        grants = [
            await w.acquire("targeted", session=f"t{i}", pid=_pid(), workers=1)
            for i in range(3)
        ]
        assert all(g["granted"] for g in grants), [g.get("reason") for g in grants]
        refused = await w.acquire("targeted", session="t3", pid=_pid(), workers=1)
        assert not refused["granted"]
        # Lanes A+C are 8 and only 3 workers are spent: the cap is the refusal.
        assert "targeted cap (3)" in refused["reason"]
        w.release(grants[0]["grant_id"])
        again = await w.acquire("targeted", session="t3", pid=_pid(), workers=1)
        assert again["granted"]

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# A background sweep is held to lane B (claunch-xavjh.2)
# --------------------------------------------------------------------------- #


def test_a_background_sweep_on_an_idle_window_takes_only_lane_b(tmp_path):
    async def run():
        w = _make(tmp_path)
        sweep = await w.acquire("sweep", session="bg", pid=_pid(), priority=-1)
        assert sweep["granted"]
        assert sweep["advisory_n"] == 4  # lane B only, not B 4 + C 4
        held = [h for h in w._holders if h["cls"] == "sweep"]
        assert held and held[0]["background"] is True
        lanes = w.status()["lanes"]
        assert lanes["sweep_used"] == 4

    asyncio.run(run())


def test_targeted_runs_keep_lanes_a_and_c_beside_a_background_sweep(tmp_path):
    async def run():
        w = _make(tmp_path)
        sweep = await w.acquire("sweep", session="bg", pid=_pid(), priority=-1)
        assert sweep["granted"]
        grants = []
        for i in range(8):
            got = await w.acquire("targeted", session=f"t{i}", pid=_pid(), workers=1)
            assert got["granted"], got.get("reason")
            grants.append(got)
        ninth = await w.acquire("targeted", session="t9", pid=_pid(), workers=1)
        assert not ninth["granted"]
        assert "lanes A+C (8)" in ninth["reason"]
        lanes = w.status()["lanes"]
        assert lanes["targeted_used"] == 8 and lanes["sweep_used"] == 4

    asyncio.run(run())


def test_a_waiting_background_sweep_does_not_close_lane_c(tmp_path):
    async def run():
        w = _make(tmp_path)
        # Lane B is spent by a repair sweep (priority 0 may use B and C).
        repair = await w.acquire("sweep", session="fix", pid=_pid(), workers=4)
        assert repair["granted"]
        background = asyncio.create_task(
            w.acquire("sweep", session="bg", pid=_pid(), priority=-1, wait=10)
        )
        await asyncio.sleep(0.05)
        assert [q["session"] for q in w._queue] == ["bg"]
        # The holding repair sweep closes lane C (writer preference); the
        # waiting background sweep adds nothing to that: lane A grants, and
        # the refusal names the repair, not the background sweep.
        got = []
        for i in range(5):
            r = await w.acquire("targeted", session=f"t{i}", pid=_pid(), workers=1)
            got.append(r)
        assert [r["granted"] for r in got] == [True] * 4 + [False]
        assert "lane A (4)" in got[4]["reason"]
        w.release(repair["grant_id"])
        background.cancel()

    asyncio.run(run())


def test_a_repair_sweep_still_takes_lanes_b_and_c(tmp_path):
    async def run():
        w = _make(tmp_path)
        repair = await w.acquire("sweep", session="fix", pid=_pid())
        assert repair["granted"] and repair["advisory_n"] == 8
        assert not [h for h in w._holders if h.get("background")]

    asyncio.run(run())


def test_background_is_read_from_priority_or_the_holder_flag():
    bg = WindowManager._background
    assert bg({"priority": -1}) and bg({"background": True})
    assert not bg({"priority": 0}) and not bg({}) and not bg(None)
    assert not bg({"priority": "x"})


# --------------------------------------------------------------------------- #
# a wide floor that lapses (claunch-xavjh.9)
# --------------------------------------------------------------------------- #
async def _fill_targeted_to_one_free(w) -> list:
    """Lanes A+C (8) used to 7: one free worker, as at the observed grant."""
    held = []
    for i, n in enumerate((4, 3)):
        g = await w.acquire("targeted", session=f"busy{i}", pid=_pid(), workers=n)
        assert g["granted"] and g["advisory_n"] == n
        held.append(g["grant_id"])
    return held


def test_a_wide_floor_waits_then_lapses_to_what_is_free(tmp_path):
    async def run():
        w = _make(tmp_path)
        await _fill_targeted_to_one_free(w)
        # Without a floor the large run takes the one worker at once ...
        plain = await w.acquire("targeted", session="p", pid=_pid(), workers=4)
        assert plain["granted"] and plain["advisory_n"] == 1
        w.release(plain["grant_id"])
        # ... with one it queues, and after min_wait starts on the one.
        asked = asyncio.get_running_loop().time()
        wide = await w.acquire(
            "targeted", session="wide", pid=_pid(), workers=4,
            min_workers=4, min_wait=0.3, wait=10,
        )
        took = asyncio.get_running_loop().time() - asked
        assert wide["granted"] and wide["advisory_n"] == 1
        assert took >= 0.3, "the floor held for its min_wait"
        assert took < 5, "the lapsed floor granted at the next queue pass"

    asyncio.run(run())


def test_a_wide_floor_takes_the_full_width_when_it_frees_in_time(tmp_path):
    async def run():
        w = _make(tmp_path)
        held = await _fill_targeted_to_one_free(w)

        async def free_later():
            await asyncio.sleep(0.2)
            w.release(held[0])

        task = asyncio.create_task(free_later())
        wide = await w.acquire(
            "targeted", session="wide", pid=_pid(), workers=4,
            min_workers=4, min_wait=30, wait=10,
        )
        await task
        assert wide["granted"] and wide["advisory_n"] == 4

    asyncio.run(run())


def test_a_wide_floor_refuses_a_no_wait_ask_while_it_holds(tmp_path):
    async def run():
        w = _make(tmp_path)
        await _fill_targeted_to_one_free(w)
        ask = await w.acquire(
            "targeted", session="wide", pid=_pid(), workers=4,
            min_workers=4, min_wait=30,
        )
        assert not ask["granted"]
        assert "lanes A+C" in ask["reason"]

    asyncio.run(run())


def test_a_wide_floor_holds_without_lanes_too(tmp_path):
    async def run():
        # No lanes: the budget alone (12) bounds targeted runs.
        w = _make(tmp_path, lane_targeted=0, lane_sweep=0, targeted_per_session=0)
        for i in range(11):
            g = await w.acquire("targeted", session=f"b{i}", pid=_pid(), workers=1)
            assert g["granted"]
        ask = await w.acquire(
            "targeted", session="wide", pid=_pid(), workers=4,
            min_workers=4, min_wait=30,
        )
        assert not ask["granted"]
        assert "waits for 4" in ask["reason"]
        lapsed = await w.acquire(
            "targeted", session="wide", pid=_pid(), workers=4,
            min_workers=4, min_wait=0.2, wait=10,
        )
        assert lapsed["granted"] and lapsed["advisory_n"] == 1

    asyncio.run(run())
