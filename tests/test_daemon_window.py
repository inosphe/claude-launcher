"""The measurement window's arbiter semantics (``daemon/window.py``).

What is pinned here is the part the chat protocol could not say: who holds
the machine's test window, decided by one process, with death releasing
instead of blocking. Board ``claunch-8y5j`` carries the design and the four
measured holes it closes (``claunch-rwq``'s blind spot, s286's stale slot,
``claunch-fnhu``'s out-of-mesh runner, the queue-in-chat).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from claude_launcher.daemon import window as window_mod
from claude_launcher.daemon.window import WindowManager


class _Manager:
    """The slice of SessionManager the window consults: get(name) -> session
    with an ``exited`` flag, KeyError for a session the daemon never had."""

    def __init__(self):
        self.states = {}

    def set(self, name: str, exited: bool) -> None:
        self.states[name] = exited

    def get(self, name: str):
        if name not in self.states:
            raise KeyError(name)
        return SimpleNamespace(exited=self.states[name])


class _MessageSink:
    """A mesh-shaped dependency that records any attempted state broadcast."""

    def __init__(self):
        self.messages = []

    def list(self):
        return [SimpleNamespace(name="observers")]

    async def send(self, *args, **kwargs):
        self.messages.append((args, kwargs))


class _ReminderSession:
    def __init__(self) -> None:
        self.exited = False
        self.delivered = []
        self.deliver_ok = True

    async def deliver(self, text: str) -> bool:
        if not self.deliver_ok:
            return False
        self.delivered.append(text)
        return True


class _ReminderManager(_Manager):
    def __init__(self, session) -> None:
        super().__init__()
        self.session = session

    def get(self, name: str):
        if name != "holder":
            raise KeyError(name)
        return self.session


def _make(tmp_path, manager=None, caps=(1, 0), cores=32, **limits) -> WindowManager:
    # This module pins the exclusive-sweep rule, which is the window with both
    # worker lanes at 0; the lanes (the default since claunch-xavjh) are
    # pinned in tests/test_window_lanes.py.
    limits.setdefault("lane_targeted", 0)
    limits.setdefault("lane_sweep", 0)
    shape = dict(window_mod.DEFAULT_LIMITS, **limits)
    return WindowManager(
        manager,
        caps=lambda: caps,
        limits=lambda: shape,
        state_path=tmp_path / "window.json",
        cores=cores,
    )


def test_background_sweep_waits_without_blocking_new_normal_targeted_runs(tmp_path):
    async def run():
        w = _make(tmp_path)
        holder = await w.acquire("targeted", session="a", pid=os.getpid())
        delayed = asyncio.create_task(w.acquire("sweep", session="leader", pid=os.getpid(),
                                                 priority=-1, wait=5))
        await asyncio.sleep(0)
        normal = await w.acquire("targeted", session="b", pid=os.getpid())
        assert normal["granted"]
        assert w.status()["queue"][0]["priority"] == -1
        w.release(grant_id=holder["grant_id"])
        assert not delayed.done()
        w.release(grant_id=normal["grant_id"])
        result = await delayed
        assert result["granted"]
        refused = await w.acquire("targeted", session="c", pid=os.getpid())
        assert not refused["granted"]  # in-flight sweeps remain exclusive
        w.release(grant_id=result["grant_id"])
    asyncio.run(run())


def test_agents_can_demote_but_cannot_request_operator_priority(tmp_path):
    async def run():
        w = _make(tmp_path)
        assert "operator" in (await w.acquire("sweep", session="s", priority=1))["error"]
        assert "integer" in (await w.acquire("sweep", session="s", priority=True))["error"]
        granted = await w.acquire("sweep", session="s", pid=os.getpid(), priority=-1)
        assert granted["granted"]
        w.release(grant_id=granted["grant_id"])
    asyncio.run(run())


def _session(name: str):
    return SimpleNamespace(sdef=SimpleNamespace(name=name))


def _dead_pid() -> int:
    """A pid that certainly is not running: one we just watched exit."""
    proc = subprocess.run(
        [sys.executable, "-c", "pass"], capture_output=True
    )
    return proc.pid if hasattr(proc, "pid") else _spawned_dead_pid()


def _spawned_dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


# --------------------------------------------------------------------------- #
# the two classes and their caps
# --------------------------------------------------------------------------- #
def test_a_sweep_excludes_everything(tmp_path):
    async def run():
        w = _make(tmp_path)
        first = await w.acquire("sweep", session="a", pid=os.getpid())
        assert first["granted"]
        second = await w.acquire("sweep", session="b", pid=os.getpid())
        targeted = await w.acquire("targeted", session="c", pid=os.getpid())
        assert not second["granted"]
        assert not targeted["granted"]

    asyncio.run(run())


def test_targeted_runs_share_as_far_as_the_worker_budget_goes(tmp_path):
    """No targeted count cap (claunch-xavjh.5): the budget binds the seventh."""
    async def run():
        w = _make(tmp_path)
        # Two workers each: six runs fill the budget of twelve.
        grants = [
            await w.acquire("targeted", session=f"t{i}", pid=os.getpid(), workers=2)
            for i in range(6)
        ]
        assert all(g["granted"] for g in grants)
        seventh = await w.acquire("targeted", session="t6", pid=os.getpid(), workers=2)
        assert not seventh["granted"]
        assert seventh["position"] == 1
        assert "worker budget (12) is spent" in seventh["reason"]
        assert "targeted cap" not in seventh["reason"]

    asyncio.run(run())


def test_a_sweep_does_not_enter_while_targeted_runs_hold(tmp_path):
    async def run():
        w = _make(tmp_path)
        await w.acquire("targeted", session="t0", pid=os.getpid())
        sweep = await w.acquire("sweep", session="s", pid=os.getpid())
        assert not sweep["granted"]

    asyncio.run(run())


def test_a_queued_sweep_blocks_new_targeted_grants(tmp_path):
    """Writer preference: without it, rotating targeted runs starve the sweep."""
    async def run():
        w = _make(tmp_path)
        holder = await w.acquire("targeted", session="t0", pid=os.getpid())
        waiting = asyncio.create_task(
            w.acquire("sweep", session="s", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.05)  # let the sweep reach the queue
        newcomer = await w.acquire("targeted", session="t1", pid=os.getpid())
        assert not newcomer["granted"]
        w.release(holder["grant_id"])
        granted = await waiting
        assert granted["granted"]

    asyncio.run(run())


def test_a_waiting_entry_jumps_no_queue_with_wait_zero(tmp_path):
    """A free-but-queued slot belongs to the queue's head, not to a poller."""
    async def run():
        # One run of four workers spends the whole budget: one slot.
        w = _make(tmp_path, worker_budget=4)
        await w.acquire("targeted", session="t0", pid=os.getpid(), workers=4)
        waiter = asyncio.create_task(
            w.acquire("targeted", session="t1", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.05)
        poller = await w.acquire("targeted", session="t2", pid=os.getpid())
        assert not poller["granted"]
        w.release_session("t0")
        assert (await waiter)["granted"]

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# death releases
# --------------------------------------------------------------------------- #
def test_an_exited_session_releases_and_the_queue_advances(tmp_path):
    async def run():
        manager = _Manager()
        manager.set("a", exited=False)
        manager.set("b", exited=False)
        w = _make(tmp_path, manager=manager)
        holder = await w.acquire("sweep", session="a", pid=os.getpid())
        assert holder["granted"]
        waiter = asyncio.create_task(
            w.acquire("sweep", session="b", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.05)
        manager.set("a", exited=True)
        w.session_exited(_session("a"))
        assert (await waiter)["granted"]
        assert len(w.status()["holders"]) == 1

    asyncio.run(run())


def test_a_dead_manual_holder_is_reaped_at_the_next_acquire(tmp_path):
    async def run():
        w = _make(tmp_path)
        held = await w.acquire("sweep", session=None, pid=_dead_pid())
        assert held["granted"]
        nxt = await w.acquire("sweep", session="b", pid=os.getpid())
        assert nxt["granted"]

    asyncio.run(run())


def test_a_session_the_daemon_never_had_is_reaped(tmp_path):
    async def run():
        w = _make(tmp_path, manager=_Manager())
        held = await w.acquire("sweep", session="ghost", pid=os.getpid())
        assert held["granted"]
        nxt = await w.acquire("sweep", session="b", pid=os.getpid())
        assert nxt["granted"]

    asyncio.run(run())


def test_reaping_a_dead_holder_advances_an_existing_waiter(tmp_path):
    async def run():
        manager = _Manager()
        for name in ("a", "b", "c"):
            manager.set(name, exited=False)
        w = _make(tmp_path, manager=manager)
        await w.acquire("sweep", session="a", pid=os.getpid())
        waiter = asyncio.create_task(
            w.acquire("sweep", session="b", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.05)
        manager.set("a", exited=True)
        newcomer = await w.acquire("targeted", session="c", pid=os.getpid())
        assert not newcomer["granted"]
        assert (await waiter)["granted"]
        assert [h["session"] for h in w.status()["holders"]] == ["b"]

    asyncio.run(run())


def test_a_cancelled_long_poll_leaves_no_orphan_queue_entry(tmp_path):
    async def run():
        w = _make(tmp_path)
        await w.acquire("sweep", session="a", pid=os.getpid())
        waiter = asyncio.create_task(
            w.acquire("sweep", session="b", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert w.status()["queue"] == []

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# advisory_n: the fair share the arbiter is positioned to compute
# --------------------------------------------------------------------------- #
def test_advisory_n_splits_cores_over_active_runs(tmp_path):
    async def run():
        # Budget off and a wide targeted ceiling isolate the core share.
        w = _make(tmp_path, cores=32, worker_budget=0, targeted_width=8)
        first = await w.acquire("targeted", session="t0", pid=os.getpid())
        assert first["advisory_n"] == 8  # 32 // 1, capped
        for i in range(1, 5):
            await w.acquire("targeted", session=f"t{i}", pid=os.getpid())
        assert w.advisory_n(extra=1) == 5  # 32 // 6
        # The floor binds when the share drops below it: 4 cores over 4
        # active runs is 1, and the answer stays 2.
        w2 = _make(tmp_path / "other", cores=4, worker_budget=0)
        for i in range(3):
            await w2.acquire("targeted", session=f"u{i}", pid=os.getpid())
        assert w2.advisory_n(extra=1) == window_mod.ADVISORY_MIN

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# spending limits (claunch-8kald): class width, worker budget, per session
# --------------------------------------------------------------------------- #
def test_a_targeted_grant_is_capped_at_the_class_width(tmp_path):
    async def run():
        w = _make(tmp_path, cores=32)
        targeted = await w.acquire("targeted", session="t0", pid=os.getpid())
        assert targeted["advisory_n"] == 4
        w.release(targeted["grant_id"])
        sweep = await w.acquire("sweep", session="s", pid=os.getpid())
        assert sweep["advisory_n"] == 8

    asyncio.run(run())


def test_the_grant_never_exceeds_the_requested_width(tmp_path):
    async def run():
        w = _make(tmp_path)
        one = await w.acquire("targeted", session="t0", pid=os.getpid(), workers=1)
        assert one["advisory_n"] == 1
        assert w.status()["workers_in_use"] == 1
        assert w.status()["holders"][0]["workers"] == 1

    asyncio.run(run())


def test_the_worker_budget_narrows_then_refuses_targeted_grants(tmp_path):
    async def run():
        w = _make(tmp_path, worker_budget=6)
        first = await w.acquire("targeted", session="a", pid=os.getpid())
        second = await w.acquire("targeted", session="b", pid=os.getpid())
        assert (first["advisory_n"], second["advisory_n"]) == (4, 2)
        third = await w.acquire("targeted", session="c", pid=os.getpid())
        assert not third["granted"]
        assert "worker budget (6)" in third["reason"]
        waiter = asyncio.create_task(
            w.acquire("targeted", session="c", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.05)
        w.release(first["grant_id"])
        granted = await waiter
        assert granted["granted"] and granted["advisory_n"] == 4

    asyncio.run(run())


def test_one_session_holds_one_targeted_grant_at_a_time(tmp_path):
    async def run():
        w = _make(tmp_path)
        mine = await w.acquire("targeted", session="a", pid=os.getpid(), workers=1)
        assert mine["granted"]
        again = await w.acquire("targeted", session="a", pid=os.getpid(), workers=1)
        assert not again["granted"]
        assert "session a already holds 1 targeted grant" in again["reason"]
        other = await w.acquire("targeted", session="b", pid=os.getpid(), workers=1)
        assert other["granted"]
        # A manual, sessionless hold is not a session and is not limited.
        manual = [
            await w.acquire("targeted", session=None, pid=os.getpid(), workers=1)
            for _ in range(2)
        ]
        assert all(m["granted"] for m in manual)

    asyncio.run(run())


def test_a_queued_same_session_request_does_not_block_other_sessions(tmp_path):
    async def run():
        w = _make(tmp_path)
        await w.acquire("targeted", session="a", pid=os.getpid(), workers=1)
        blocked = asyncio.create_task(
            w.acquire("targeted", session="a", pid=os.getpid(), workers=1, wait=5)
        )
        await asyncio.sleep(0.05)
        other = asyncio.create_task(
            w.acquire("targeted", session="b", pid=os.getpid(), workers=1, wait=5)
        )
        assert (await asyncio.wait_for(other, 1))["granted"]
        w.release_session("a")
        assert (await blocked)["granted"]

    asyncio.run(run())


def test_the_per_session_limit_can_be_switched_off(tmp_path):
    async def run():
        w = _make(tmp_path, targeted_per_session=0)
        for _ in range(2):
            got = await w.acquire("targeted", session="a", pid=os.getpid(), workers=1)
            assert got["granted"]

    asyncio.run(run())


def test_limits_default_from_the_daemon_config(home, tmp_path):
    from claude_launcher import store

    w = WindowManager(None, state_path=tmp_path / "window.json", cores=32)
    status = w.status()
    # The targeted cap is back as a configurable knob whose default is off
    # (claunch-eec8a): the key exists, the count cap does not bind by default.
    assert status["caps"] == {"sweep": 1, "targeted": 0, "heavy": 1}
    assert status["limits"] == window_mod.DEFAULT_LIMITS
    assert store.DAEMON_DEFAULTS["window_targeted_cap"] == 0
    assert window_mod.LIMIT_BOUNDS["targeted_cap"] == (0, 4096)
    for key, value in window_mod.DEFAULT_LIMITS.items():
        assert store.DAEMON_DEFAULTS[f"window_{key}"] == value


# --------------------------------------------------------------------------- #
# operator overrides (claunch-8kald): priority and force
# --------------------------------------------------------------------------- #
def test_prioritize_moves_a_waiting_request_to_the_top(tmp_path):
    async def run():
        w = _make(tmp_path)
        await w.acquire("sweep", session="holder", pid=os.getpid())
        first = asyncio.create_task(
            w.acquire("sweep", session="b", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.02)
        second = asyncio.create_task(
            w.acquire("sweep", session="c", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.05)
        queued = w.status()["queue"]
        assert [q["session"] for q in queued] == ["b", "c"]
        moved = w.prioritize(queued[1]["grant_id"])
        assert moved == {"priority": 1, "granted": False, "position": 1}
        assert [q["session"] for q in w.status()["queue"]] == ["c", "b"]
        w.release_session("holder")
        assert (await second)["granted"]
        assert not first.done()
        w.release_session("c")
        assert (await first)["granted"]

    asyncio.run(run())


def test_a_newcomer_queues_behind_priority_and_ahead_of_demoted_requests(tmp_path):
    async def run():
        w = _make(tmp_path)
        await w.acquire("sweep", session="holder", pid=os.getpid())
        demoted = asyncio.create_task(
            w.acquire("sweep", session="low", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.05)
        low = w.status()["queue"][0]["grant_id"]
        assert w.prioritize(low, -1)["position"] == 1
        poll = await w.acquire("sweep", session="new", pid=os.getpid())
        assert poll["position"] == 1  # nobody at priority >= 0 is waiting
        demoted.cancel()
        with pytest.raises(asyncio.CancelledError):
            await demoted

    asyncio.run(run())


def test_prioritizing_past_a_queued_sweep_can_grant_on_the_spot(tmp_path):
    """Writer preference yields to the operator's order."""
    async def run():
        w = _make(tmp_path)
        await w.acquire("targeted", session="t0", pid=os.getpid(), workers=1)
        sweep = asyncio.create_task(
            w.acquire("sweep", session="s", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.02)
        targeted = asyncio.create_task(
            w.acquire("targeted", session="t1", pid=os.getpid(), workers=1, wait=5)
        )
        await asyncio.sleep(0.05)
        waiting = [q for q in w.status()["queue"] if q["session"] == "t1"][0]
        result = w.prioritize(waiting["grant_id"])
        assert result["granted"] and result["position"] is None
        assert (await targeted)["granted"]
        sweep.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sweep

    asyncio.run(run())


def test_force_grants_a_waiting_request_next_to_the_holders(tmp_path):
    async def run():
        w = _make(tmp_path)
        await w.acquire("sweep", session="holder", pid=os.getpid())
        waiter = asyncio.create_task(
            w.acquire("sweep", session="urgent", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.05)
        grant_id = w.status()["queue"][0]["grant_id"]
        holder = w.force(grant_id)
        assert holder["forced"] and holder["workers"] == 8
        granted = await waiter
        assert granted["granted"] and granted["forced"]
        assert len(w.status()["holders"]) == 2
        assert w.force(grant_id) is None  # no longer waiting
        # A forced holder counts: nothing else enters past it.
        late = await w.acquire("targeted", session="late", pid=os.getpid())
        assert not late["granted"]

    asyncio.run(run())


def test_an_operator_acquisition_can_be_forced_but_a_session_cannot(tmp_path):
    async def run():
        w = _make(tmp_path)
        await w.acquire("sweep", session="holder", pid=os.getpid())
        refused = await w.acquire("sweep", session="agent", pid=os.getpid(), force=True)
        assert not refused["granted"]
        assert "operator action" in refused["error"]
        forced = await w.acquire("targeted", session=None, pid=os.getpid(), force=True)
        assert forced["granted"] and forced["forced"]

    asyncio.run(run())


def test_priority_and_force_survive_a_restart_as_recorded_state(tmp_path):
    async def run():
        w = _make(tmp_path)
        await w.acquire("sweep", session=None, pid=os.getpid(), force=True)
        w2 = _make(tmp_path)
        assert w2.status()["holders"][0]["forced"] is True

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# persistence and release paths
# --------------------------------------------------------------------------- #
def test_the_window_survives_a_restart(tmp_path):
    async def run():
        w = _make(tmp_path)
        holder = await w.acquire("targeted", session="a", pid=os.getpid())
        assert holder["granted"]
        # No reaping at load: restoring sessions have not come back yet, so
        # death is judged lazily, at the next acquire.
        w2 = _make(tmp_path)
        status = w2.status()
        assert [h["session"] for h in status["holders"]] == ["a"]

    asyncio.run(run())


def test_release_by_session_and_by_grant_id(tmp_path):
    async def run():
        w = _make(tmp_path)
        a = await w.acquire("targeted", session="a", pid=os.getpid())
        b = await w.acquire("targeted", session="b", pid=os.getpid())
        assert w.release(a["grant_id"])
        assert not w.release(a["grant_id"])  # already gone
        assert w.release_session("b") == 1
        assert w.status()["holders"] == []

    asyncio.run(run())


def test_requested_by_is_shown_and_recorded_but_never_owns_the_grant(tmp_path):
    # claunch-ersj2: a delayed sweep runs without CLAUNCH_SESSION, so the
    # Window page showed only its pid; requested_by names who it is for.
    async def run():
        w = _make(tmp_path)
        a = await w.acquire("sweep", session=None, pid=os.getpid(), requested_by="s29")
        holder = w.status()["holders"][0]
        assert holder["session"] is None and holder["requested_by"] == "s29"
        assert w.release_session("s29") == 0  # display only: not the owner
        # A session-held grant has its owner already; requested_by is dropped.
        w.release(a["grant_id"])
        b = await w.acquire("targeted", session="s1", pid=os.getpid(), requested_by="s29")
        assert "requested_by" not in w.status()["holders"][0]
        w.release(b["grant_id"])
        rows = w.history()["entries"]
        assert [r.get("requested_by") for r in rows if r["grant_id"] == a["grant_id"]] == ["s29"]

    asyncio.run(run())


def test_cancel_by_waiting_id_or_session_leaves_holders_untouched(tmp_path):
    async def run():
        w = _make(tmp_path)
        holder = await w.acquire("sweep", session="holder", pid=os.getpid())
        first = asyncio.create_task(
            w.acquire("sweep", session="waiter", pid=os.getpid(), wait=5)
        )
        second = asyncio.create_task(
            w.acquire("sweep", session="waiter", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.05)
        queued = w.status()["queue"]
        assert w.cancel(queued[0]["grant_id"])
        assert w.cancel_session("waiter") == 1
        assert not w.cancel(queued[0]["grant_id"])
        assert [h["grant_id"] for h in w.status()["holders"]] == [holder["grant_id"]]
        for task in (first, second):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())


def test_an_unknown_class_is_refused(tmp_path):
    async def run():
        w = _make(tmp_path)
        result = await w.acquire("sideways", session="a", pid=os.getpid())
        assert not result["granted"]
        assert "unknown window class" in result["error"]

    asyncio.run(run())


def test_a_wait_that_times_out_leaves_no_queue_entry(tmp_path):
    async def run():
        w = _make(tmp_path)
        await w.acquire("sweep", session="a", pid=os.getpid())
        result = await w.acquire("sweep", session="b", pid=os.getpid(), wait=0.1)
        assert not result["granted"]
        assert result["timeout"]
        assert w.status()["queue"] == []

    asyncio.run(run())


def test_window_wait_is_capped_at_ninety_minutes(tmp_path):
    # 30 min until claunch-wz0zd; tests/test_window_max_wait.py holds the key.
    w = _make(tmp_path)
    status = w.status()
    assert window_mod.MAX_WAIT == 90 * 60
    assert status["max_wait"] == 90 * 60


MIN = 60.0


def test_reminder_schedule_backs_off_from_held_since():
    """claunch-trh9f.4 (user decision th-778cc7): 30m, 1h, 2h, 4h, 5h, then
    every 5h -- cumulative offsets 30, 90, 210, 450, 750, 1050, 1350 min."""
    assert window_mod.REMINDER_SCHEDULE == (30 * MIN, 60 * MIN, 120 * MIN,
                                           240 * MIN, 300 * MIN)
    offsets = [window_mod.reminder_offset(i) / MIN for i in range(7)]
    assert offsets == [30, 90, 210, 450, 750, 1050, 1350]
    for i, at in enumerate(offsets):
        assert window_mod.reminders_passed(at * MIN - 1) == i
        assert window_mod.reminders_passed(at * MIN) == i + 1
    assert window_mod.reminders_passed(0) == 0
    assert [window_mod.reminder_gap(i) / MIN for i in range(7)] == [
        30, 60, 120, 240, 300, 300, 300]
    assert window_mod.schedule_text() == "30m, 1h, 2h, 4h, 5h, then every 5h"


def _hold(w, grant_id, held_at):
    """Pin a holder's ``held since`` (wall clock) for the reminder clock.

    Public methods reload the state file, so the edit is saved."""
    with w._locked():
        for h in w._holders:
            if h["grant_id"] == grant_id:
                h["acquired_ts"] = held_at
        w._save()


def test_window_holder_reminder_follows_the_backoff(tmp_path):
    async def run():
        session = _ReminderSession()
        manager = _ReminderManager(session)
        w = _make(tmp_path, manager=manager)
        granted = await w.acquire("sweep", session="holder", pid=os.getpid())
        gid = granted["grant_id"]
        _hold(w, gid, 0.0)
        clock = window_mod.WindowReminderClock(manager, w)

        assert clock.scan(now=0) == []            # first sight
        assert clock.scan(now=30 * MIN - 1) == []
        due = clock.scan(now=30 * MIN)
        assert [e["grant_id"] for e in due] == [gid]
        await clock._deliver(due[0])
        assert len(session.delivered) == 1
        text = session.delivered[0]
        assert "repeats on a backoff (30m, 1h, 2h, 4h, 5h, then every 5h)" in text
        assert "repeats every 3 minutes" not in text
        assert "next reminder: in 1h" in text
        assert gid in text and "completed or failed" in text

        # The next is 60 min later (90 min held), not 30 min later.
        assert clock.scan(now=89 * MIN) == []
        due = clock.scan(now=90 * MIN)
        assert len(due) == 1
        await clock._deliver(due[0])
        assert "next reminder: in 2h" in session.delivered[-1]
        assert clock.scan(now=209 * MIN) == []
        assert len(clock.scan(now=210 * MIN)) == 1

        assert w.release(gid)
        assert clock.scan(now=211 * MIN) == []

    asyncio.run(run())


def test_a_late_reminder_does_not_pull_the_next_one_forward(tmp_path):
    """The schedule runs off held since: a reminder delivered late (the
    session was busy) spends every slot already past."""
    async def run():
        session = _ReminderSession()
        manager = _ReminderManager(session)
        w = _make(tmp_path, manager=manager)
        gid = (await w.acquire("sweep", session="holder", pid=os.getpid()))["grant_id"]
        _hold(w, gid, 0.0)
        clock = window_mod.WindowReminderClock(manager, w)
        assert clock.scan(now=0) == []
        due = clock.scan(now=100 * MIN)           # 30 and 90 both past
        assert len(due) == 1
        await clock._deliver(due[0])
        assert len(session.delivered) == 1
        assert "next reminder: in 2h" in session.delivered[0]
        assert clock.scan(now=209 * MIN) == []
        assert len(clock.scan(now=210 * MIN)) == 1

    asyncio.run(run())


def test_a_failed_delivery_is_retried_without_spending_its_slot(tmp_path):
    async def run():
        session = _ReminderSession()
        manager = _ReminderManager(session)
        w = _make(tmp_path, manager=manager)
        gid = (await w.acquire("sweep", session="holder", pid=os.getpid()))["grant_id"]
        _hold(w, gid, 0.0)
        clock = window_mod.WindowReminderClock(manager, w)
        clock.scan(now=0)
        session.deliver_ok = False
        await clock._deliver(clock.scan(now=30 * MIN)[0])
        assert len(clock.scan(now=30 * MIN + 15)) == 1

    asyncio.run(run())


def test_a_daemon_restart_keeps_the_backoff(tmp_path):
    """Before claunch-trh9f.4 the clock armed each grant when it first saw
    it, so a daemon restarted every ~20 min reset every grant's cadence. A
    new clock (a restarted daemon) reads the same schedule off held since:
    slots already past are spent, nobody is reminded at once, and the next
    reminder comes at the next offset."""
    async def run():
        session = _ReminderSession()
        manager = _ReminderManager(session)
        w = _make(tmp_path, manager=manager)
        gid = (await w.acquire("sweep", session="holder", pid=os.getpid()))["grant_id"]
        _hold(w, gid, 0.0)
        first = window_mod.WindowReminderClock(manager, w)
        first.scan(now=0)
        await first._deliver(first.scan(now=30 * MIN)[0])
        assert len(session.delivered) == 1

        # The daemon restarts at 50 min: state file reloaded, clock new.
        w2 = _make(tmp_path, manager=manager)
        assert [h["grant_id"] for h in w2.status()["holders"]] == [gid]
        second = window_mod.WindowReminderClock(manager, w2)
        assert second.scan(now=50 * MIN) == []    # no reminder on restart
        assert second.scan(now=89 * MIN) == []
        due = second.scan(now=90 * MIN)            # 60 min after the first
        assert len(due) == 1
        await second._deliver(due[0])
        assert "next reminder: in 2h" in session.delivered[-1]

        # Restarting every 20 min still lets the schedule advance.
        for t in (100, 120, 140, 160, 180, 200):
            clock = window_mod.WindowReminderClock(manager, w2)
            assert clock.scan(now=t * MIN) == []
        clock = window_mod.WindowReminderClock(manager, w2)
        clock.scan(now=205 * MIN)
        assert len(clock.scan(now=210 * MIN)) == 1

    asyncio.run(run())


def test_the_clock_releases_a_bound_grant_whose_process_exited(tmp_path):
    """status() does not reap, so a dead pytest's bound grant stayed held --
    and was reminded -- until some acquire reaped it. The clock now releases
    it, records why, and tells nobody."""
    async def run():
        session = _ReminderSession()
        manager = _ReminderManager(session)
        manager.set("holder", exited=False)
        w = _make(tmp_path, manager=manager)
        held = await w.acquire("sweep", session="holder", pid=_dead_pid(), bound=True)
        assert held["granted"]
        clock = window_mod.WindowReminderClock(manager, w)
        assert clock.scan(now=time.time() + 10 * 3600) == []
        assert w.status()["holders"] == []
        assert session.delivered == []
        line = w.history()["entries"][0]
        assert line["grant_id"] == held["grant_id"]
        assert line["end"] == "reaped"
        assert line["reason"] == "holder exited"

    asyncio.run(run())


def _set_start(w, value):
    with w._locked():
        w._holders[0]["pid_start"] = value
        w._save()


def test_a_bound_grant_on_a_reused_pid_is_released(tmp_path, monkeypatch):
    async def run():
        w = _make(tmp_path)
        held = await w.acquire("sweep", session="a", pid=os.getpid(), bound=True)
        holder = w.status()["holders"][0]
        start = window_mod.pid_start(os.getpid())
        if start is None:
            pytest.skip("no /proc starttime on this platform")
        assert holder["pid_start"] == start
        assert window_mod.bound_exit_reason(holder) is None
        assert w.reap_exited() == []
        _set_start(w, start + 1)                   # the pid now names another process
        assert window_mod.bound_exit_reason(w.status()["holders"][0]) == "pid reused"
        assert w.reap_exited() == [held["grant_id"]]
        assert w.history()["entries"][0]["reason"] == "pid reused"

    asyncio.run(run())


def test_an_unreadable_start_time_is_not_taken_for_reuse(tmp_path, monkeypatch):
    async def run():
        w = _make(tmp_path)
        await w.acquire("sweep", session="a", pid=os.getpid(), bound=True)
        _set_start(w, 1)
        monkeypatch.setattr(window_mod, "pid_start", lambda pid: None)
        assert w.reap_exited() == []
        monkeypatch.undo()
        _set_start(w, None)                        # not recorded at grant time
        assert w.reap_exited() == []

    asyncio.run(run())


def test_an_unbound_grant_is_reminded_not_released(tmp_path):
    """``claunch window acquire`` binds no process: its pid exits at once and
    the session releases later. The clock only reminds it."""
    async def run():
        session = _ReminderSession()
        manager = _ReminderManager(session)
        manager.set("holder", exited=False)
        w = _make(tmp_path, manager=manager)
        gid = (await w.acquire("sweep", session="holder", pid=_dead_pid()))["grant_id"]
        _hold(w, gid, 0.0)
        clock = window_mod.WindowReminderClock(manager, w)
        assert clock.scan(now=0) == []
        due = clock.scan(now=30 * MIN)
        assert [e["grant_id"] for e in due] == [gid]
        assert [h["grant_id"] for h in w.status()["holders"]] == [gid]

    asyncio.run(run())


def test_a_bound_grant_that_cannot_be_released_is_told_once_at_once(tmp_path, monkeypatch):
    async def run():
        session = _ReminderSession()
        manager = _ReminderManager(session)
        manager.set("holder", exited=False)
        w = _make(tmp_path, manager=manager)
        gid = (await w.acquire("sweep", session="holder", pid=_dead_pid(),
                               bound=True))["grant_id"]

        def broken():
            raise OSError("disk full")

        monkeypatch.setattr(w, "reap_exited", broken)
        clock = window_mod.WindowReminderClock(manager, w)
        now = time.time()
        due = clock.scan(now=now)
        assert [e["grant_id"] for e in due] == [gid]
        await clock._deliver(due[0])
        assert "could not release the grant" in session.delivered[0]
        assert "sent once" in session.delivered[0]
        assert clock.scan(now=now + 15) == []

    asyncio.run(run())


def test_window_api_status_acquire_release_and_cancel(home, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(
            idle_threshold=0.5, scrollback=100, restore_default=False
        )
        window = _make(tmp_path)
        app = build_app(
            manager,
            "secret",
            started_at=time.monotonic(),
            window=window,
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        headers = {"Authorization": "Bearer secret"}
        try:
            assert (await client.get("/api/window")).status == 401
            status = await (await client.get("/api/window", headers=headers)).json()
            assert status["caps"] == {"sweep": 1, "targeted": 0, "heavy": 1}
            assert status["max_wait"] == 90 * 60
            assert status["reminder_interval"] == 30 * 60
            assert status["reminder_schedule"] == [1800.0, 3600.0, 7200.0,
                                                   14400.0, 18000.0]

            acquired = await (
                await client.post(
                    "/api/window/acquire",
                    json={
                        "class": "targeted",
                        "pid": os.getpid(),
                        "label": "api test",
                    },
                    headers=headers,
                )
            ).json()
            assert acquired["granted"]
            released = await (
                await client.post(
                    "/api/window/release",
                    json={"grant_id": acquired["grant_id"]},
                    headers=headers,
                )
            ).json()
            assert released == {"released": 1}

            bound = await (await client.post(
                "/api/window/acquire",
                json={"class": "targeted", "pid": os.getpid(), "bound": True},
                headers=headers,
            )).json()
            denied = await (await client.post(
                "/api/window/release", json={"grant_id": bound["grant_id"]},
                headers=headers,
            )).json()
            assert denied == {"released": 0}
            released = await (await client.post(
                "/api/window/release",
                json={"grant_id": bound["grant_id"], "owner_pid": os.getpid()},
                headers=headers,
            )).json()
            assert released == {"released": 1}

            held = await app["window"].acquire("sweep", session="holder", pid=os.getpid())
            waiting = asyncio.create_task(
                app["window"].acquire("sweep", session="waiter", pid=os.getpid(), wait=5)
            )
            await asyncio.sleep(0.05)
            queued = app["window"].status()["queue"][0]
            cancelled = await (
                await client.post(
                    "/api/window/cancel", json={"grant_id": queued["grant_id"]}, headers=headers
                )
            ).json()
            assert cancelled == {"cancelled": 1}
            assert [h["grant_id"] for h in app["window"].status()["holders"]] == [
                held["grant_id"]
            ]
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())


def test_window_api_prioritize_and_force(home, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(
            idle_threshold=0.5, scrollback=100, restore_default=False
        )
        app = build_app(
            manager, "secret", started_at=time.monotonic(), window=_make(tmp_path)
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        headers = {"Authorization": "Bearer secret"}
        try:
            await app["window"].acquire("sweep", session="holder", pid=os.getpid())
            waiting = asyncio.create_task(
                app["window"].acquire("sweep", session="waiter", pid=os.getpid(), wait=5)
            )
            await asyncio.sleep(0.05)
            grant_id = app["window"].status()["queue"][0]["grant_id"]

            missing = await client.post(
                "/api/window/prioritize", json={"grant_id": "nope"}, headers=headers
            )
            assert missing.status == 404
            bad = await client.post(
                "/api/window/prioritize",
                json={"grant_id": grant_id, "priority": "high"},
                headers=headers,
            )
            assert bad.status == 400
            moved = await (
                await client.post(
                    "/api/window/prioritize",
                    json={"grant_id": grant_id, "priority": 7},
                    headers=headers,
                )
            ).json()
            assert moved == {"priority": 7, "granted": False, "position": 1}

            forced = await (
                await client.post(
                    "/api/window/force", json={"grant_id": grant_id}, headers=headers
                )
            ).json()
            assert forced["forced"] and forced["holder"]["grant_id"] == grant_id
            assert (await waiting)["granted"]
            gone = await client.post(
                "/api/window/force", json={"grant_id": grant_id}, headers=headers
            )
            assert gone.status == 404

            refused = await client.post(
                "/api/window/acquire",
                json={"class": "sweep", "session": "agent", "force": True},
                headers=headers,
            )
            assert refused.status == 400
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# run history (claunch-8kald): the daemon's own record, kept 7 days
# --------------------------------------------------------------------------- #
def test_a_released_grant_leaves_one_history_line_with_its_result(tmp_path):
    async def run():
        w = _make(tmp_path)
        grant = await w.acquire(
            "targeted", session="a", pid=os.getpid(), label="pytest x", workers=2
        )
        assert w.report_result(grant["grant_id"], {
            "outcome": "failed", "passed": 10, "failed": 2, "exit_code": 1,
            "duration": 3.25, "junk": "dropped",
        })
        assert w.release(grant["grant_id"])
        history = w.history()
        assert history["retention_days"] == 7 and history["total"] == 1
        line = history["entries"][0]
        assert line["end"] == "released" and line["workers"] == 2
        assert line["label"] == "pytest x" and line["held_seconds"] is not None
        assert line["result"] == {
            "outcome": "failed", "passed": 10, "failed": 2, "exit_code": 1,
            "duration": 3.25,
        }  # the unknown "junk" field is dropped
        stats = history["stats"]["classes"]["targeted"]
        assert stats["runs"] == 1 and stats["outcomes"] == {"failed": 1}
        # The file carries the line across a restart.
        assert _make(tmp_path).history()["total"] == 1

    asyncio.run(run())


def _window_clock(monkeypatch, offset: float) -> dict:
    """Move only the window's monotonic clock -- the uptime the prune timer
    reads -- as tests/test_window_max_wait.py moves its clock: asyncio keeps
    the real one. Wall time stays real, so ``ended_at`` (a datetime) and the
    retention cutoff (``time.time``) agree. ``clock["offset"]`` can be moved
    later."""
    real = time
    clock = {"offset": offset}
    monkeypatch.setattr(window_mod, "time", SimpleNamespace(
        time=real.time,
        monotonic=lambda: real.monotonic() + clock["offset"],
        sleep=real.sleep,
    ))
    return clock


def test_a_fresh_managers_first_record_is_in_the_file_on_a_long_up_host(
    tmp_path, monkeypatch
):
    """claunch-n95vg.2: the prune clock started at 0.0, so on a host up for
    more than HISTORY_PRUNE_EVERY the first record took the rewrite branch,
    a background task under a running loop -- the file was missing right
    after release. The clock now starts at construction."""
    _window_clock(monkeypatch, 30 * 86400.0)  # a month of uptime

    async def run():
        w = _make(tmp_path)
        grant = await w.acquire("targeted", session="a", pid=os.getpid())
        assert w.release(grant["grant_id"])
        assert not w._history_rewriting
        lines = (tmp_path / "window-history.jsonl").read_text().splitlines()
        assert [json.loads(l)["grant_id"] for l in lines] == [grant["grant_id"]]

    asyncio.run(run())


def test_the_hourly_rewrite_still_runs_once_its_interval_passes(
    tmp_path, monkeypatch
):
    """The other half of claunch-n95vg.2: starting the prune clock at
    construction defers the whole-log rewrite, it does not drop it."""
    clock = _window_clock(monkeypatch, 0.0)
    path = tmp_path / "window-history.jsonl"

    async def run():
        w = _make(tmp_path)
        first = await w.acquire("targeted", session="a", pid=os.getpid())
        assert w.release(first["grant_id"])
        # A line only a whole-file rewrite (from memory) would drop.
        with path.open("a", encoding="utf-8") as fh:
            fh.write('{"stray": true}\n')
        clock["offset"] = window_mod.HISTORY_PRUNE_EVERY + 1.0
        second = await w.acquire("targeted", session="b", pid=os.getpid())
        assert w.release(second["grant_id"])
        await asyncio.sleep(0)
        deadline = time.monotonic() + 10
        while w._history_rewriting and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert not w._history_rewriting, "the history rewrite did not land in 10 s"
        rows = [json.loads(l) for l in path.read_text().splitlines()]
        assert [r.get("grant_id") for r in rows] == [
            first["grant_id"], second["grant_id"]
        ]

    asyncio.run(run())


def test_a_result_needs_a_live_grant_and_known_fields(tmp_path):
    async def run():
        w = _make(tmp_path)
        assert not w.report_result("nope", {"outcome": "passed"})
        grant = await w.acquire("targeted", session="a", pid=os.getpid())
        assert not w.report_result(grant["grant_id"], {"colour": "green"})
        assert not w.report_result(grant["grant_id"], "passed")
        assert w.report_result(grant["grant_id"], {"outcome": "sideways", "passed": "4"})
        assert w.status()["holders"][0]["result"] == {"passed": 4}

    asyncio.run(run())


def test_every_way_a_request_ends_is_recorded(tmp_path):
    async def run():
        manager = _Manager()
        for name in ("h", "gone", "w1", "w2"):
            manager.set(name, exited=False)
        w = _make(tmp_path, manager=manager)
        await w.acquire("sweep", session="h", pid=os.getpid())
        timed_out = await w.acquire("sweep", session="w1", pid=os.getpid(), wait=0.05)
        assert timed_out.get("timeout")
        waiting = asyncio.create_task(
            w.acquire("sweep", session="w2", pid=os.getpid(), wait=5)
        )
        await asyncio.sleep(0.05)
        assert w.cancel_session("w2") == 1
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        w.session_exited(_session("h"))
        manager.set("gone", exited=False)
        held = await w.acquire("sweep", session="gone", pid=os.getpid())
        assert held["granted"]
        manager.set("gone", exited=True)
        await w.acquire("targeted", session=None, pid=os.getpid())  # reaps "gone"
        ends = [e["end"] for e in reversed(w.history()["entries"])]
        assert ends == ["timeout", "cancelled", "session_exited", "reaped"]
        stats = w.history()["stats"]["classes"]["sweep"]
        # `gave_up_waiting` counts only the wait that hit the ceiling; the
        # other grant-less rows ended for their own reasons and are named in
        # `no_grant_ends` (claunch-d4klf). This assertion used to read == 2,
        # which was len(mine) - len(runs) -- every row without a grant.
        assert stats["runs"] == 2 and stats["gave_up_waiting"] == 1
        # Two different regressions, so two assertions: one for the meaning
        # of the narrowed count, one for the two counts sharing a population.
        assert stats["gave_up_waiting"] == stats["no_grant_ends"].get("timeout", 0)
        assert stats["runs"] + sum(stats["no_grant_ends"].values()) == 4

    asyncio.run(run())


def test_the_history_keeps_seven_days_and_drops_the_rest(tmp_path):
    from datetime import datetime, timedelta, timezone

    path = tmp_path / "window-history.jsonl"
    now = datetime.now(timezone.utc)
    lines = [
        {"grant_id": "old", "cls": "targeted", "acquired_at": "x",
         "ended_at": (now - timedelta(days=8)).isoformat()},
        {"grant_id": "new", "cls": "targeted", "acquired_at": "x",
         "ended_at": (now - timedelta(days=6)).isoformat()},
    ]
    path.write_text("".join(json.dumps(l) + "\n" for l in lines), encoding="utf-8")
    w = _make(tmp_path)
    assert [e["grant_id"] for e in w.history()["entries"]] == ["new"]
    # Dropped from the file too, not only from the answer.
    assert "old" not in path.read_text(encoding="utf-8")
    # A look-back never exceeds the retention, and can be narrower.
    assert w.history(days=30)["days"] == 7
    assert w.history(days=1)["total"] == 0


def test_history_statistics_and_filters(tmp_path):
    async def run():
        w = _make(tmp_path, targeted_per_session=0)
        for i in range(4):
            g = await w.acquire("targeted", session="a" if i < 3 else "b",
                                pid=os.getpid(), workers=1)
            w.report_result(g["grant_id"], {"outcome": "passed" if i else "failed"})
            w.release(g["grant_id"])
        both = w.history()
        assert both["stats"]["classes"]["targeted"]["outcomes"] == {"failed": 1, "passed": 3}
        assert both["stats"]["top_sessions"][0] == {"holder": "a", "runs": 3}
        assert w.history(session="b")["total"] == 1
        assert w.history(cls="sweep")["total"] == 0
        assert len(w.history(limit=2)["entries"]) == 2
        assert window_mod._quantile([1, 2, 3, 4, 100], 0.9) == 100
        assert window_mod._quantile([], 0.5) is None

    asyncio.run(run())


def test_window_api_report_and_history(home, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(
            idle_threshold=0.5, scrollback=100, restore_default=False
        )
        app = build_app(
            manager, "secret", started_at=time.monotonic(), window=_make(tmp_path)
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        headers = {"Authorization": "Bearer secret"}
        try:
            grant = await app["window"].acquire("targeted", session="s", pid=os.getpid())
            ok = await client.post(
                "/api/window/report",
                json={"grant_id": grant["grant_id"], "result": {"outcome": "passed"}},
                headers=headers,
            )
            assert ok.status == 200
            missing = await client.post(
                "/api/window/report",
                json={"grant_id": "nope", "result": {"outcome": "passed"}},
                headers=headers,
            )
            assert missing.status == 404
            released = await (
                await client.post(
                    "/api/window/release",
                    json={"grant_id": grant["grant_id"], "result": {"passed": 5}},
                    headers=headers,
                )
            ).json()
            assert released == {"released": 1}
            history = await (
                await client.get("/api/window/history?class=targeted&limit=5",
                                 headers=headers)
            ).json()
            assert history["retention_days"] == 7
            assert history["entries"][0]["result"] == {"passed": 5}
            bad = await client.get("/api/window/history?days=soon", headers=headers)
            assert bad.status == 400
            # A misspelled key is refused, not ignored (claunch-iu48x). aiohttp
            # drops unknown query parameters silently, so `?cls=` used to turn
            # the filter off and return every class -- and the answer said
            # nothing about it, so a reader could not tell which query they ran.
            # Two assertions because two different regressions: the alias must
            # not be accepted, and the real key must still filter.
            typo = await client.get("/api/window/history?cls=targeted", headers=headers)
            assert typo.status == 400, await typo.text()
            assert "class" in (await typo.json())["error"]
            # The row this test made is the only one in the log, and it is a
            # `targeted` one -- so `class=sweep` must return nothing while the
            # unfiltered call returns it. (Asking for `class=targeted` cannot
            # show the difference here: it is the same row either way.)
            sweep = await (
                await client.get("/api/window/history?class=sweep", headers=headers)
            ).json()
            every = await (await client.get("/api/window/history", headers=headers)).json()
            assert every["total"] == 1
            assert sweep["total"] == 0, (
                "class=sweep must exclude the targeted row; if the filter is off "
                "the answer is the same rows"
            )
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())


def test_window_state_changes_do_not_emit_mesh_messages(home, tmp_path):
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(
            idle_threshold=0.5, scrollback=100, restore_default=False
        )
        mesh = _MessageSink()
        app = build_app(
            manager,
            "secret",
            started_at=time.monotonic(),
            mesh=mesh,
        )
        try:
            grant = await app["window"].acquire(
                "targeted", session="worker", pid=os.getpid()
            )
            assert grant["granted"]
            assert app["window"].release(grant["grant_id"])
            await asyncio.sleep(0)
            assert mesh.messages == []
        finally:
            await manager.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# claunch-zawnr: a grant held for a client that is no longer there
# --------------------------------------------------------------------------- #
def test_a_bound_grant_is_reaped_with_its_pid_under_a_live_session(tmp_path):
    """A pytest run killed mid-run (shell timeout, daemon restart) left its
    grant held under a session that lives on, and per-session limits then
    blocked every later run of that session."""
    async def run():
        manager = _Manager()
        manager.set("a", exited=False)
        w = _make(tmp_path, manager=manager)
        held = await w.acquire("targeted", session="a", pid=_dead_pid(), bound=True)
        assert held["granted"]
        nxt = await w.acquire("targeted", session="a", pid=os.getpid(), bound=True)
        assert nxt["granted"], nxt
        assert [h["grant_id"] for h in w.status()["holders"]] == [nxt["grant_id"]]
        ends = [r["end"] for r in w.history()["entries"]]
        assert "reaped" in ends

    asyncio.run(run())


def test_an_unbound_session_grant_outlives_its_requesting_pid(tmp_path):
    """`claunch window acquire` exits at once and the session releases later:
    its grant must not be reaped by that pid."""
    async def run():
        manager = _Manager()
        manager.set("a", exited=False)
        w = _make(tmp_path, manager=manager)
        held = await w.acquire("targeted", session="a", pid=_dead_pid())
        assert held["granted"]
        nxt = await w.acquire("targeted", session="a", pid=os.getpid())
        assert not nxt["granted"]
        assert [h["grant_id"] for h in w.status()["holders"]] == [held["grant_id"]]

    asyncio.run(run())


def test_a_waiter_whose_client_left_leaves_the_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(window_mod, "GONE_POLL", 0.05)

    async def run():
        w = _make(tmp_path)
        first = await w.acquire("sweep", session="a", pid=os.getpid())
        left = {"gone": False}
        waiter = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=30,
            gone=lambda: left["gone"]))
        await asyncio.sleep(0.1)
        assert len(w.status()["queue"]) == 1
        left["gone"] = True
        assert await asyncio.wait_for(waiter, 2) == {
            "granted": False, "disconnected": True}
        assert w.status()["queue"] == []
        # and the window, once released, goes to nobody
        assert w.release(first["grant_id"])
        assert w.status()["holders"] == []
        assert [r["end"] for r in w.history()["entries"]].count("disconnected") == 1

    asyncio.run(run())


def test_a_grant_made_as_its_client_left_is_handed_back(tmp_path):
    async def run():
        w = _make(tmp_path)
        first = await w.acquire("sweep", session="a", pid=os.getpid())
        left = {"gone": False}
        waiter = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=30,
            gone=lambda: left["gone"]))
        await asyncio.sleep(0.05)
        left["gone"] = True
        w.release(first["grant_id"])          # grants b in the same turn
        assert (await waiter) == {"granted": False, "disconnected": True}
        assert w.status()["holders"] == []

    asyncio.run(run())


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_waiters_left_by_a_previous_daemon_are_dropped_and_holders_kept(tmp_path):
    async def run():
        w = _make(tmp_path)
        w._daemon_pid = _dead_pid()           # the previous daemon has exited
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        waiter = asyncio.create_task(
            w.acquire("sweep", session="b", pid=os.getpid(), wait=30))
        await asyncio.sleep(0.05)
        assert len(w.status()["queue"]) == 1
        w2 = _make(tmp_path)                  # the next daemon process
        status = w2.status()
        assert status["queue"] == []
        assert [h["grant_id"] for h in status["holders"]] == [held["grant_id"]]
        assert "disconnected" in [r["end"] for r in w2.history()["entries"]]
        # releasing the holder grants nobody
        assert w2.release(held["grant_id"]) and w2.status()["holders"] == []
        waiter.cancel()

    asyncio.run(run())


RID = "0123456789ab"


def _ends(w):
    return [r["end"] for r in w.history()["entries"]]


def test_a_waiter_that_sent_a_request_id_keeps_its_place_and_rejoins(tmp_path, monkeypatch):
    """The long-poll broke with the client alive: the entry waits detached,
    is not granted while nobody can take the id, and the same id and pid take
    the place back."""
    monkeypatch.setattr(window_mod, "GONE_POLL", 0.05)

    async def run():
        w = _make(tmp_path)
        first = await w.acquire("sweep", session="a", pid=os.getpid())
        left = {"gone": False}
        waiter = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=30, bound=True,
            request_id=RID, gone=lambda: left["gone"]))
        await asyncio.sleep(0.1)
        left["gone"] = True
        assert await asyncio.wait_for(waiter, 2) == {"granted": False, "disconnected": True}
        [entry] = w.status()["queue"]
        assert entry["grant_id"] == RID and entry["detached_at"]
        # a later request queues behind the detached one
        later = asyncio.create_task(w.acquire("sweep", session="c", pid=os.getpid(), wait=30))
        await asyncio.sleep(0.05)
        assert [q["grant_id"] for q in w.status()["queue"]][0] == RID
        back = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=30, bound=True, request_id=RID))
        await asyncio.sleep(0.05)
        assert "detached_at" not in w.status()["queue"][0]
        w.release(first["grant_id"])
        result = await asyncio.wait_for(back, 2)
        assert result["granted"] and result["grant_id"] == RID and result["rejoined"]
        assert "disconnected" not in _ends(w)
        w.release(RID)
        assert (await asyncio.wait_for(later, 3))["granted"]

    asyncio.run(run())


def test_a_detached_waiter_is_skipped_by_the_queue_and_lapses(tmp_path, monkeypatch):
    async def run():
        w = _make(tmp_path)
        first = await w.acquire("sweep", session="a", pid=os.getpid())
        waiter = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=30, bound=True, request_id=RID))
        await asyncio.sleep(0.05)
        waiter.cancel()                       # the handler is cancelled
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert w.status()["queue"][0]["detached_at"]
        w.release(first["grant_id"])          # grants nobody: no client to take it
        assert w.status()["holders"] == []
        assert len(w.status()["queue"]) == 1
        monkeypatch.setattr(window_mod, "REATTACH_GRACE", 0.0)
        await asyncio.sleep(0.01)
        assert (await w.acquire("targeted", session="c", pid=os.getpid()))["granted"]
        assert w.status()["queue"] == []
        assert _ends(w).count("disconnected") == 1

    asyncio.run(run())


def test_a_rejoin_with_another_pid_is_a_new_request(tmp_path):
    async def run():
        w = _make(tmp_path)
        first = await w.acquire("sweep", session="a", pid=os.getpid())
        waiter = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=30, bound=True, request_id=RID))
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        other = await w.acquire("sweep", session="b", pid=os.getppid(), wait=0,
                                bound=True, request_id=RID)
        assert not other["granted"] and other["position"] == 2
        assert w.status()["queue"][0].get("detached_at")
        w.release(first["grant_id"])

    asyncio.run(run())


def test_waiters_of_a_previous_daemon_with_a_request_id_are_kept_for_their_clients(tmp_path):
    """A daemon restart: the waiter's client still runs and sent a
    request_id, so the next daemon keeps its place for it."""
    async def run():
        w = _make(tmp_path)
        w._daemon_pid = _dead_pid()           # the previous daemon has exited
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        waiter = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=30, bound=True, request_id=RID))
        plain = asyncio.create_task(
            w.acquire("sweep", session="c", pid=os.getpid(), wait=30, bound=True))
        await asyncio.sleep(0.05)
        w2 = _make(tmp_path)                  # the next daemon process
        [kept] = w2.status()["queue"]
        assert kept["grant_id"] == RID and kept["detached_at"]
        assert _ends(w2).count("disconnected") == 1   # the one without an id
        assert w2.release(held["grant_id"]) and w2.status()["holders"] == []
        back = await w2.acquire("sweep", session="b", pid=os.getpid(), wait=30,
                                bound=True, request_id=RID)
        assert back["granted"] and back["grant_id"] == RID and back["rejoined"]
        waiter.cancel()
        plain.cancel()

    asyncio.run(run())


def test_a_rejoin_after_the_grant_was_made_returns_the_grant(tmp_path):
    async def run():
        w = _make(tmp_path)
        got = await w.acquire("targeted", session="b", pid=os.getpid(), wait=30,
                              bound=True, request_id=RID)
        assert got["grant_id"] == RID
        again = await w.acquire("targeted", session="b", pid=os.getpid(), wait=30,
                                bound=True, request_id=RID)
        assert again == {"granted": True, "grant_id": RID,
                         "advisory_n": got["advisory_n"], "rejoined": True}
        assert len(w.status()["holders"]) == 1

    asyncio.run(run())


def test_a_manager_built_while_the_daemon_serves_keeps_its_waiters(tmp_path):
    """claunch-ersj2.1: a pytest of a tree from before claunch-llmi1, run by the
    delayed-sweep runner, opened the machine's window file under the default
    instance while the main daemon served it. Building its manager emptied the
    daemon's queue, and each waiter came back ``cancelled`` one poll later
    while the history said ``disconnected``. The waiter must stay queued and
    end in a grant (or its own timeout)."""
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from claude_launcher.daemon.window import WindowManager\n"
        "WindowManager(None, caps=lambda: (1, 0), state_path=Path(sys.argv[1]))\n"
    )

    async def run():
        w = _make(tmp_path)
        held = await w.acquire("sweep", session=None, pid=os.getpid())
        # The waiter's own wait is not what this test pins, and it also covers
        # the subprocess's start-up: at wait=10 a start-up past ~8.8s ended
        # the waiter by its timeout before the check (claunch-qf4vx, call
        # 11.11s). The release below grants it at once, so a long wait costs
        # nothing when the test passes.
        waiter = asyncio.create_task(
            w.acquire("targeted", session=None, pid=os.getpid(), wait=120))
        await asyncio.sleep(0.05)
        assert len(w.status()["queue"]) == 1
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, str(tmp_path / "window.json"))
        assert await proc.wait() == 0
        await asyncio.sleep(window_mod.SHARED_POLL + 0.2)  # the waiter re-reads
        assert not waiter.done()
        assert len(w.status()["queue"]) == 1
        w.release(held["grant_id"])
        result = await waiter
        assert result["granted"], result
        assert "disconnected" not in [r["end"] for r in w.history()["entries"]]

    asyncio.run(run())


class _RestoringManager(_Manager):
    """A SessionManager whose boot restore has not run yet: ``get`` knows no
    session, and ``restore_pending`` says the fleet is still coming back."""

    def __init__(self):
        super().__init__()
        self.restore_pending = True


def test_a_restart_keeps_waiters_while_their_sessions_are_restored(tmp_path):
    """claunch-qzomq: the next daemon kept the waiters for their clients
    (``kept 13``) and the first reap, before the restore had added their
    sessions, dropped every one as a dead session (``reaped 13``) -- so each
    client that came back found no place and queued again at the end."""
    async def run():
        mgr = _Manager()
        mgr.set("a", False)
        mgr.set("b", False)
        mgr.set("c", False)
        w = _make(tmp_path, manager=mgr)
        w._daemon_pid = _dead_pid()           # the previous daemon has exited
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        waiter = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=30, bound=True, request_id=RID))
        await asyncio.sleep(0.05)
        # The next daemon process, before its restore has run.
        booting = _RestoringManager()
        w2 = _make(tmp_path, manager=booting)
        [kept] = w2.status()["queue"]
        assert kept["grant_id"] == RID and kept["detached_at"]
        # Another session asks first: the reap it runs keeps the waiter.
        late = asyncio.create_task(w2.acquire("sweep", session="c", pid=os.getpid(), wait=30))
        await asyncio.sleep(0.05)
        assert [q["grant_id"] for q in w2.status()["queue"]][0] == RID
        assert [h["grant_id"] for h in w2.status()["holders"]] == [held["grant_id"]]
        assert "reaped" not in _ends(w2)
        # The restore brings the sessions back; the client rejoins its place.
        booting.states.update({"a": False, "b": False, "c": False})
        booting.restore_pending = False
        back = asyncio.create_task(w2.acquire(
            "sweep", session="b", pid=os.getpid(), wait=30, bound=True, request_id=RID))
        await asyncio.sleep(0.05)
        w2.release(held["grant_id"])
        result = await asyncio.wait_for(back, 2)
        assert result["granted"] and result["grant_id"] == RID and result["rejoined"]
        w2.release(RID)
        assert (await asyncio.wait_for(late, 3))["granted"]
        waiter.cancel()

    asyncio.run(run())


def test_a_session_unknown_after_the_restore_is_reaped_and_recorded(tmp_path):
    """Once the restore is over a name the daemon never heard of is gone, as
    before -- and the waiter it drops now leaves a history row
    (claunch-jif51: the reap used to drop waiters without one)."""
    async def run():
        mgr = _Manager()
        mgr.set("a", False)
        mgr.set("b", False)
        w = _make(tmp_path, manager=mgr)
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        waiter = asyncio.create_task(w.acquire("sweep", session="b", pid=os.getpid(), wait=30))
        await asyncio.sleep(0.05)
        del mgr.states["b"]                   # the daemon no longer knows it
        mgr.restore_pending = False
        # The next acquire reaps before it decides.
        refused = await w.acquire("sweep", session="a", pid=os.getpid(), wait=0)
        assert not refused["granted"]
        assert w.status()["queue"] == []
        rows = [r for r in w.history()["entries"] if r["session"] == "b"]
        assert [r["end"] for r in rows] == ["reaped"]
        w.release(held["grant_id"])
        waiter.cancel()

    asyncio.run(run())


def test_a_holder_of_a_session_not_restored_yet_is_kept(tmp_path):
    """An unbound grant (``claunch window acquire``) is judged by its
    session; during the restore that session is not known yet."""
    async def run():
        mgr = _Manager()
        mgr.set("a", False)
        w = _make(tmp_path, manager=mgr)
        held = await w.acquire("targeted", session="a", pid=os.getpid())
        w2 = _make(tmp_path, manager=_RestoringManager())
        assert [h["grant_id"] for h in w2.status()["holders"]] == [held["grant_id"]]
        assert "reaped" not in _ends(w2)

    asyncio.run(run())


def test_the_api_drops_a_long_poll_whose_client_hung_up(home, tmp_path, monkeypatch):
    """End to end over a real socket, served the way the daemon serves
    (``daemon/__main__``: ``web.AppRunner`` with aiohttp's default
    ``handler_cancellation=False``). aiohttp's ``TestServer`` turns handler
    cancellation ON, which is why the cancelled-long-poll path looked covered
    while the daemon never took it: the queue entry stayed and was later
    granted to nobody."""
    from aiohttp import web

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    monkeypatch.setattr(window_mod, "GONE_POLL", 0.05)

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        window = _make(tmp_path)
        runner = web.AppRunner(build_app(
            manager, "secret", started_at=time.monotonic(), window=window),
            access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0, shutdown_timeout=1.0)
        await site.start()
        host, port = site._server.sockets[0].getsockname()[:2]
        try:
            held = await window.acquire("sweep", session=None, pid=os.getpid())
            body = json.dumps({"class": "sweep", "pid": os.getpid(), "wait": 60,
                               "bound": True}).encode()
            reader, writer = await asyncio.open_connection(host, port)
            writer.write(
                b"POST /api/window/acquire HTTP/1.1\r\nHost: x\r\n"
                b"Authorization: Bearer secret\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
            await writer.drain()
            for _ in range(50):
                if window.status()["queue"]:
                    break
                await asyncio.sleep(0.02)
            queued = window.status()["queue"][0]
            writer.close()
            for _ in range(100):
                if not window.status()["queue"]:
                    break
                await asyncio.sleep(0.02)
            assert window.status()["queue"] == []
            window.release(held["grant_id"])
            assert window.status()["holders"] == []
            # a loopback test_window client's grant is bound to its pid
            assert queued.get("bound") is True
        finally:
            await runner.cleanup()
            await manager.shutdown_all()

    # bounded: without the fix the handler outlives the client and the server
    # close waits on it for the whole 60s long-poll
    asyncio.run(asyncio.wait_for(run(), 15))


# ---- unwindowed test load (daemon/window_unwindowed.py, 2026-11-17) ------- #


class _Unwindowed:
    """A scanner's stored snapshot, as UnwindowedClock.snapshot() gives it."""

    def __init__(self, groups, charge=True):
        self.snap = {"supported": True, "scanned_at": "now", "scanned_ts": time.time(),
                     "charge": charge, "groups": groups}

    def snapshot(self):
        return self.snap

    def view(self, covered=()):
        return {"enabled": True, "supported": True, "scanned_at": "now",
                "charge": self.snap["charge"],
                "groups": [{k: v for k, v in g.items() if k != "members"}
                           for g in self.snap["groups"]]}


def _group(session, members, orphan=False):
    return {
        "session": session, "instance": "", "orphan": orphan,
        "processes": len(members), "workers": sum(1 for m in members if m[2]),
        "rss_bytes": 0, "sample": "node --test", "started_at": "t", "started_ts": 1.0,
        "members": [list(m) for m in members],
    }


def test_unwindowed_load_is_charged_against_the_worker_budget(tmp_path):
    async def run():
        w = _make(tmp_path, worker_budget=8, targeted_width=4, targeted_per_session=0)
        # 166 node workers in one session cost one targeted width, not 166.
        w.unwindowed = _Unwindowed(
            [_group("s6451-qf4-4", [(100 + i, 1, True, 0) for i in range(166)])])
        assert w.unwindowed_charge() == 4
        first = await w.acquire("targeted", session="a", pid=os.getpid())
        assert first["granted"] and first["advisory_n"] == 4
        refused = await w.acquire("targeted", session="b", pid=os.getpid())
        assert not refused["granted"]
        assert "unwindowed load" in refused["reason"]
        assert "s6451-qf4-4" in refused["reason"]
        status = w.status()
        assert status["unwindowed"]["charged_workers"] == 4
        assert status["unwindowed"]["charges"][0]["session"] == "s6451-qf4-4"
        # The load ends: the budget is whole again.
        w.unwindowed.snap["groups"] = []
        again = await w.acquire("targeted", session="b", pid=os.getpid())
        assert again["granted"]

    asyncio.run(run())


def test_a_group_with_few_workers_is_charged_its_workers_and_at_least_one(tmp_path):
    w = _make(tmp_path)
    w.unwindowed = _Unwindowed([
        _group("two", [(10, 1, True, 0), (11, 10, True, 0)]),
        # chromium renderers only: load, no worker -- still charged 1.
        _group("renderers", [(20, 1, False, 0), (21, 20, False, 0)]),
    ])
    charges = {c["session"]: c["charge"] for c in w.unwindowed_charges()}
    assert charges == {"two": 2, "renderers": 1}


def test_charging_off_leaves_the_budget_alone(tmp_path):
    w = _make(tmp_path, worker_budget=4)
    w.unwindowed = _Unwindowed([_group("s", [(10 + i, 1, True, 0) for i in range(4)])],
                               charge=False)
    assert w.unwindowed_charge() == 0
    assert w._budget_left() == 4


def test_a_windowed_pytest_process_and_its_children_are_not_charged(tmp_path):
    """The pytest plugin acquires inside pytest: that process's environ never
    shows the grant, so a holder's pid (and what descends from it) is left out."""
    async def run():
        w = _make(tmp_path)
        held = await w.acquire("targeted", session="a", pid=os.getpid())
        assert held["granted"]
        me = os.getpid()
        w.unwindowed = _Unwindowed([
            _group("a", [(me, 1, True, 0), (me + 100000, me, True, 0)]),
        ])
        assert w.unwindowed_charges() == []

    asyncio.run(run())


def test_unwindowed_load_holds_a_sweep(tmp_path):
    async def run():
        w = _make(tmp_path)
        w.unwindowed = _Unwindowed([_group("busy", [(10, 1, True, 0)], orphan=True)])
        refused = await w.acquire("sweep", session="leader", pid=os.getpid())
        assert not refused["granted"]
        assert "unwindowed load session busy (orphaned)" in refused["reason"]

    asyncio.run(run())


def test_window_api_status_carries_the_unwindowed_snapshot(home, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        window = _make(tmp_path)
        window.unwindowed = _Unwindowed([_group("s9", [(10, 1, True, 0)])])
        app = build_app(manager, "secret", started_at=time.monotonic(), window=window)
        assert app["window_unwindowed"] is window.unwindowed
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            status = await (await client.get(
                "/api/window", headers={"Authorization": "Bearer secret"})).json()
            unwindowed = status["unwindowed"]
            assert [g["session"] for g in unwindowed["groups"]] == ["s9"]
            assert "members" not in unwindowed["groups"][0]
            assert unwindowed["charged_workers"] == 1
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())


def test_the_app_attaches_a_clock_that_charges_nothing_before_a_scan(home, tmp_path):
    from claude_launcher.daemon import window_unwindowed
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        window = _make(tmp_path)
        try:
            app = build_app(manager, "secret", started_at=time.monotonic(), window=window)
            assert isinstance(app["window_unwindowed"], window_unwindowed.UnwindowedClock)
            assert app["window_unwindowed"] is window.unwindowed
            assert window.unwindowed_charge() == 0
            assert window.status()["unwindowed"]["groups"] == []
        finally:
            await manager.shutdown_all()

    asyncio.run(run())


def test_a_rewrite_writes_the_log_from_a_snapshot_in_the_background(tmp_path, monkeypatch):
    """The rewrite serialised 9,008 rows on the event loop and was one of the
    two-second stalls after the 2026-11-30 restart (claunch-4tpku). It runs in
    the background pool now, from a snapshot taken on the loop."""

    async def run():
        w = _make(tmp_path, targeted_per_session=0)
        seen = {}
        real_write = w._write_history_rows

        def seen_write(rows):
            seen["thread"] = threading.current_thread() is not threading.main_thread()
            return real_write(rows)

        monkeypatch.setattr(w, "_write_history_rows", seen_write)
        await w._rewrite_history_off_loop()
        assert seen["thread"] is True
        text = (tmp_path / "window-history.jsonl").read_text(encoding="utf-8")
        assert text == "".join(json.dumps(e, ensure_ascii=False) + "\n"
                               for e in w._history)

    asyncio.run(run())


def test_a_record_made_during_a_rewrite_is_not_lost(tmp_path, monkeypatch):
    """The replace lands after the record; the line was queued and is
    appended once the snapshot is written."""

    async def run():
        w = _make(tmp_path, targeted_per_session=0)
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_background(func, *args, **kwargs):
            started.set()
            await release.wait()
            return func(*args, **kwargs)

        monkeypatch.setattr(window_mod.pools, "background", slow_background)
        task = asyncio.create_task(w._rewrite_history_off_loop())
        await started.wait()
        w._record({"grant_id": "g-during", "cls": "targeted", "session": "s"}, "released")
        path = tmp_path / "window-history.jsonl"
        before = path.read_text(encoding="utf-8") if path.exists() else ""
        assert "g-during" not in before
        release.set()
        await task
        assert "g-during" in path.read_text(encoding="utf-8")
        # ...and once only: the queued line is not written twice.
        assert path.read_text(encoding="utf-8").count("g-during") == 1

    asyncio.run(run())
