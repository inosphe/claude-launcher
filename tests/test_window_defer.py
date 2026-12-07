"""A person's ``defer`` on a windowed run (claunch-az237.8.1).

``defer`` ends nothing: the root that its caller waits on exits 75 at once,
after moving the grant to the runner it started, and the runner runs the
tests to the end. Only a run whose request said ``defer_aware`` may be
deferred; the rest is refused, so no root is left that would end its tests.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from claude_launcher import test_window
from claude_launcher.daemon import window as window_mod
from claude_launcher.daemon import window_verdict
from claude_launcher.daemon.window import WindowManager

PROC = pytest.mark.skipif(not os.path.isdir("/proc"), reason="needs /proc for the tree")


def _make(tmp_path, *, targeted: int = 0) -> WindowManager:
    """``targeted`` is the targeted cap (0 = none): 1 makes a second run wait."""
    shape = dict(window_mod.DEFAULT_LIMITS, lane_targeted=0, lane_sweep=0)
    return WindowManager(
        None, caps=lambda: (1, targeted), limits=lambda: shape,
        state_path=tmp_path / "window.json", cores=32,
    )


def _history(tmp_path) -> list:
    path = tmp_path / "window-history.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


async def _landed_history(tmp_path, w: WindowManager) -> list:
    """The log once the manager's rewrite has landed.

    A record made under a running loop may schedule the whole-log rewrite on
    the background pool (claunch-4tpku) once an hour has passed since the
    last prune (claunch-n95vg.2). The row is in memory at once but
    reaches the file only when that rewrite lands, so reading the file right
    after the record finds it empty (claunch-9f98d). One yield lets the
    scheduled task take its snapshot; then this waits out the write.
    """
    await asyncio.sleep(0)
    deadline = time.monotonic() + 10
    while w._history_rewriting and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert not w._history_rewriting, "the history rewrite did not land in 10 s"
    return _history(tmp_path)


#: A root that starts one child (its runner) and waits; it prints the child.
ROOT = (
    "import subprocess, sys\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "print(child.pid, flush=True)\n"
    "child.wait()\n"
)


# ---- the manager ----------------------------------------------------------- #

def test_only_a_defer_aware_held_run_may_be_deferred(tmp_path):
    async def run():
        w = _make(tmp_path)
        plain = await w.acquire("targeted", session="a", pid=4242, verdict_aware=True)
        refused = w.judge(plain["grant_id"], "defer")
        assert "cannot be deferred" in refused["error"]
        assert w.verdict_of(plain["grant_id"]) is None, "a refusal records nothing"
        # The same run still takes a skip: defer_aware gates defer alone.
        assert w.judge(plain["grant_id"], "skip")["state"] == "held"

        aware = await w.acquire("targeted", session="b", pid=4343, defer_aware=True)
        holder = w._holder(aware["grant_id"])
        assert holder["defer_aware"] and holder["verdict_aware"], "defer_aware implies verdict_aware"
        # The view the header bar and the Window page draw the button from.
        assert w.session_view("b")["holding"][0]["defer_aware"] is True
        assert w.session_view("a")["holding"][0]["defer_aware"] is False
        waiting = asyncio.create_task(
            w.acquire("sweep", session="c", pid=4444, wait=10, defer_aware=True))
        await asyncio.sleep(0.05)
        queued = w.status()["queue"][0]["grant_id"]
        assert "has nothing to defer" in w.judge(queued, "defer")["error"]
        assert w.verdict_of(queued) is None
        w.cancel(queued)
        await asyncio.wait_for(waiting, 5)

        answer = w.judge(aware["grant_id"], "defer", by="user (web)")
        assert answer["state"] == "held" and answer["verdict"]["verdict"] == "defer"

        default = await w.acquire("targeted", session="d", pid=4545, verdict_aware=True)
        assert "defer_aware" not in w._holder(default["grant_id"]), "off unless the request says so"

    asyncio.run(run())


def test_apply_ends_nothing_on_a_defer(tmp_path):
    async def run():
        w = _make(tmp_path)
        held = await w.acquire("targeted", session="a", pid=4242, bound=True, defer_aware=True)
        ended, signalled = [], []
        answer = await window_verdict.apply(
            w, held["grant_id"], "defer",
            ender=lambda pid: ended.append(pid) or 1,
            signaller=lambda pid: signalled.append(pid) or True,
        )
        assert answer["state"] == "held" and answer["ended"] == 0
        assert ended == [] and signalled == []

    asyncio.run(run())


def test_the_clock_leaves_a_deferred_run_alone(tmp_path):
    async def run():
        w = _make(tmp_path)
        held = await w.acquire("targeted", session="a", pid=4242, defer_aware=True)
        w.judge(held["grant_id"], "defer")
        w._holder(held["grant_id"])["verdict"]["at"] = "2026-01-01T00:00:00+00:00"
        w._save()
        # The same aged verdict would be overdue as a skip.
        skipped = await w.acquire("targeted", session="b", pid=4343, verdict_aware=True)
        w.judge(skipped["grant_id"], "skip")
        w._holder(skipped["grant_id"])["verdict"]["at"] = "2026-01-01T00:00:00+00:00"
        w._save()
        assert [h["grant_id"] for h in w.overdue_verdicts()] == [skipped["grant_id"]]
        w.release(skipped["grant_id"])
        assert w.overdue_verdicts() == []
        clock = window_verdict.VerdictClock(w, None, ender=lambda pid: pytest.fail("ended"))
        assert await clock.tick() == []
        assert [h["grant_id"] for h in w.status()["holders"]] == [held["grant_id"]]

    asyncio.run(run())


def test_handoff_is_refused_unless_deferred_and_to_a_descendant(tmp_path):
    async def run():
        w = _make(tmp_path)
        tree = lambda root: [5001, 5002]  # noqa: E731 - the root's descendants
        held = await w.acquire("targeted", session="a", pid=4242, defer_aware=True)
        gid = held["grant_id"]
        assert "no such run" in w.handoff("nope", 5001, tree)["error"]
        assert "only a deferred run" in w.handoff(gid, 5001, tree)["error"]

        skipped = await w.acquire("targeted", session="b", pid=4343, defer_aware=True)
        w.judge(skipped["grant_id"], "skip")
        assert "only a deferred run" in w.handoff(skipped["grant_id"], 5001, tree)["error"]

        w.judge(gid, "defer")
        assert "not a process the run's root" in w.handoff(gid, 6000, tree)["error"]
        assert "not a process the run's root" in w.handoff(gid, 4242, tree)["error"]
        assert w._holder(gid)["pid"] == 4242, "a refusal moves nothing"

        moved = w.handoff(gid, 5002, tree)
        assert moved == {"state": "held", "grant_id": gid, "pid": 5002, "from": 4242}
        assert w._holder(gid)["handed_off"]["from"] == 4242
        assert "already handed off" in w.handoff(gid, 5001, tree)["error"]

    asyncio.run(run())


@PROC
def test_a_handed_grant_outlives_its_root_and_ends_with_its_runner(tmp_path):
    """The order the root keeps: handoff first, exit second. Then the root's
    death reaps nothing; the runner's release ends the run ``human_defer``."""
    async def run():
        root = subprocess.Popen([sys.executable, "-c", ROOT], stdout=subprocess.PIPE, text=True)
        try:
            runner = int(root.stdout.readline())
            w = _make(tmp_path)
            held = await w.acquire("targeted", session=None, pid=root.pid, bound=True,
                                   defer_aware=True)
            gid = held["grant_id"]
            w.judge(gid, "defer", by="user (web)")
            answer = w.handoff(gid, runner, window_verdict.runner_descendants)
            assert answer["pid"] == runner
            os.kill(runner, 0)
            root.kill()
            root.wait()
            # The root is gone; the grant names the live runner, so it stays.
            assert [h["grant_id"] for h in w.status()["holders"]] == [gid]
            # ... through a reap too: the start time moved with the pid, so
            # the runner does not read as a reused pid (claunch-az237.8.3).
            assert window_mod.bound_exit_reason(w._holder(gid)) is None
            w._reap()
            assert [h["grant_id"] for h in w.status()["holders"]] == [gid]
            assert w.release(gid, owner_pid=runner, protect_live=True)
            row = (await _landed_history(tmp_path, w))[-1]
            assert row["grant_id"] == gid
            assert row["end"] == "human_defer"
            assert row["handed_off"]["from"] == root.pid
            assert row["verdict"]["verdict"] == "defer"
        finally:
            for pid in (root.pid,):
                with __import__("contextlib").suppress(OSError):
                    os.kill(pid, 9)
            root.wait()
            with __import__("contextlib").suppress(OSError):
                os.kill(runner, 9)

    asyncio.run(run())


@PROC
def test_a_skip_on_a_deferrable_run_spares_the_runner():
    """skip/reject end the tests, not the runner that writes the verdict."""
    # A runner that outlives its tests, as a real one does to file the receipt.
    lives = ROOT + "import time; time.sleep(60)\n"
    script = (
        "import subprocess, sys\n"
        "runner = subprocess.Popen([sys.executable, '-c', " + repr(lives) + "],"
        " stdout=subprocess.PIPE, text=True)\n"
        "print(runner.pid, runner.stdout.readline().strip(), flush=True)\n"
        "runner.wait()\n"
    )
    root = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    try:
        runner, tests = (int(x) for x in root.stdout.readline().split())
        sent = window_verdict.end_descendants(root.pid, grace=2.0, spare_children=True)
        assert sent == 1
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and window_verdict.memory_guard._alive(tests):
            time.sleep(0.1)
        assert not window_verdict.memory_guard._alive(tests) or _zombie(tests)
        os.kill(runner, 0)  # the runner lives on
    finally:
        root.kill()
        root.wait()
        with __import__("contextlib").suppress(OSError):
            os.kill(runner, 9)


def _zombie(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return stat[stat.rfind(")") + 2:].split()[0] == "Z"


# ---- a deferred waiter keeps its place (claunch-az237.8.3) ---------------- #

def _spawn_root():
    root = subprocess.Popen([sys.executable, "-c", ROOT], stdout=subprocess.PIPE, text=True)
    return root, int(root.stdout.readline())


def _end(root, runner):
    import contextlib

    with contextlib.suppress(OSError):
        os.kill(root.pid, 9)
    root.wait()
    with contextlib.suppress(OSError):
        os.kill(runner, 9)


async def _queue_deferrable(w, root_pid, rid, **kw):
    """A bound waiter that can hand its place on, behind a held run."""
    task = asyncio.create_task(w.acquire(
        "targeted", session=None, pid=root_pid, bound=True, wait=30, request_id=rid,
        defer_aware=True, defer_queued=True, **kw))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if w._queued(rid) is not None:
            break
    assert w._queued(rid) is not None
    return task


def test_only_a_waiter_that_can_hand_its_place_on_is_deferred(tmp_path):
    async def run():
        w = _make(tmp_path, targeted=1)
        await w.acquire("targeted", session=None, pid=os.getpid())
        me = os.getpid()
        # defer_aware alone is a client from before claunch-az237.8.3.
        old = asyncio.create_task(w.acquire(
            "targeted", session=None, pid=me, bound=True, wait=30,
            request_id="aaaaaaaaaaa1", defer_aware=True))
        # defer_queued without a request id cannot be rejoined.
        unbound = asyncio.create_task(w.acquire(
            "targeted", session=None, pid=me, wait=30, defer_aware=True, defer_queued=True))
        await asyncio.sleep(0.1)
        queue = w.status()["queue"]
        assert len(queue) == 2
        for row in queue:
            assert "has nothing to defer" in w.judge(row["grant_id"], "defer")["error"]
            assert w.verdict_of(row["grant_id"]) is None
            w.cancel(row["grant_id"])
        await asyncio.wait_for(asyncio.gather(old, unbound), 5)

    asyncio.run(run())


@PROC
def test_a_deferred_waiter_keeps_its_place_and_its_runner_takes_it(tmp_path):
    """The queued half of defer: the root is answered ``deferred``, hands
    the place to its runner and exits; the runner asks again with the
    request id and is granted in that place, ahead of a later waiter."""
    async def run():
        root, runner = _spawn_root()
        try:
            w = _make(tmp_path, targeted=1)
            held = await w.acquire("targeted", session=None, pid=os.getpid())
            rid = "b0b0b0b0b0b1"
            waiting = await _queue_deferrable(w, root.pid, rid)
            later = asyncio.create_task(
                w.acquire("targeted", session=None, pid=os.getpid(), wait=30))
            await asyncio.sleep(0.05)
            assert [q["grant_id"] for q in w.status()["queue"]][0] == rid
            view = w.status()["queue"][0]
            assert view["defer_queued"] is True and view["defer_aware"] is True

            judged = w.judge(rid, "defer", by="user (web)", reason="")
            assert judged["state"] == "queued"
            answer = await asyncio.wait_for(waiting, 5)
            assert answer["deferred"] is True and answer["granted"] is False
            assert answer["verdict"]["verdict"] == "defer"
            # Still first in the queue, detached for its runner.
            assert w.status()["queue"][0]["grant_id"] == rid
            assert w._queued(rid)["detached_at"]

            tree = lambda r: [runner]  # noqa: E731
            assert "not a process the run's root" in w.handoff(rid, os.getpid(), tree)["error"]
            moved = w.handoff(rid, runner, tree)
            assert moved == {"state": "queued", "grant_id": rid, "pid": runner,
                             "from": root.pid}
            assert "already handed off" in w.handoff(rid, runner, tree)["error"]

            rejoin = asyncio.create_task(w.acquire(
                "targeted", session=None, pid=runner, bound=True, wait=30,
                request_id=rid, defer_aware=True, defer_queued=True))
            await asyncio.sleep(0.1)
            assert not rejoin.done(), "the runner waits in the place"
            assert "detached_at" not in w._queued(rid)
            w.release(held["grant_id"])
            got = await asyncio.wait_for(rejoin, 5)
            assert got["granted"] and got["grant_id"] == rid and got.get("rejoined")
            holder = w._holder(rid)
            assert holder["pid"] == runner and holder["verdict"]["verdict"] == "defer"
            assert window_mod.bound_exit_reason(holder) is None
            assert not later.done(), "the later waiter is still behind it"
            w.release(rid, owner_pid=runner)
            row = [r for r in await _landed_history(tmp_path, w) if r["grant_id"] == rid][-1]
            assert row["end"] == "human_defer"
            assert row["handed_off"]["from"] == root.pid
            await asyncio.wait_for(later, 5)
        finally:
            _end(root, runner)

    asyncio.run(run())


@PROC
def test_a_root_that_exits_before_its_runner_rejoins_leaves_the_place(tmp_path):
    """The race: the daemon answered ``deferred``, the place was handed to
    the runner, and the root exits 75 before the runner has asked again.
    No reap, no dropped connection and no restart takes the place away."""
    async def run():
        root, runner = _spawn_root()
        try:
            w = _make(tmp_path, targeted=1)
            held = await w.acquire("targeted", session=None, pid=os.getpid())
            rid = "c0c0c0c0c0c1"
            waiting = await _queue_deferrable(w, root.pid, rid)
            behind = await _queue_deferrable(w, os.getpid(), "c0c0c0c0c0c2")
            w.judge(rid, "defer")
            assert (await asyncio.wait_for(waiting, 5))["deferred"]
            assert w.handoff(rid, runner, lambda r: [runner])["state"] == "queued"
            root.kill()
            root.wait()

            assert w._reap() is False or w._queued(rid) is not None
            assert w._queued(rid) is not None, "reaped with its root"
            assert w._detach(rid) is True and w._queued(rid) is not None
            # A restarted daemon reads the place back (the machine's file).
            again = _make(tmp_path, targeted=1)
            again._daemon_pid = -1  # another daemon's state, as after a restart
            assert again._queued(rid) is not None
            assert [q["grant_id"] for q in w.status()["queue"]][:2] == [rid, "c0c0c0c0c0c2"]

            rejoin = asyncio.create_task(w.acquire(
                "targeted", session=None, pid=runner, bound=True, wait=30,
                request_id=rid, defer_aware=True, defer_queued=True))
            await asyncio.sleep(0.1)
            assert w.status()["queue"][0]["grant_id"] == rid
            w.release(held["grant_id"])
            got = await asyncio.wait_for(rejoin, 5)
            assert got["granted"] and got["grant_id"] == rid
            assert not behind.done()
            w.cancel("c0c0c0c0c0c2")
            await asyncio.wait_for(behind, 5)
        finally:
            _end(root, runner)

    asyncio.run(run())


@PROC
def test_a_deferred_place_nobody_takes_lapses(tmp_path):
    """A root that never hands off (it died at the answer): the place is
    detached and goes after REATTACH_GRACE, as a broken connection's."""
    async def run():
        root, runner = _spawn_root()
        try:
            w = _make(tmp_path, targeted=1)
            await w.acquire("targeted", session=None, pid=os.getpid())
            rid = "d0d0d0d0d0d1"
            waiting = await _queue_deferrable(w, root.pid, rid)
            w.judge(rid, "defer")
            assert (await asyncio.wait_for(waiting, 5))["deferred"]
            w._queued(rid)["detached_at"] = time.time() - window_mod.REATTACH_GRACE - 1
            w._reap()
            assert w._queued(rid) is None
            # The verdict reached nobody but the history (verdict_end).
            assert [r for r in await _landed_history(tmp_path, w) if r["grant_id"] == rid][-1]["end"] \
                == "human_defer_forced"
        finally:
            _end(root, runner)

    asyncio.run(run())


@PROC
def test_the_handoff_api_takes_a_deferred_waiter(home, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        window = _make(tmp_path, targeted=1)
        app = build_app(manager, "secret", started_at=time.monotonic(), window=window)
        client = TestClient(TestServer(app))
        await client.start_server()
        headers = {"Authorization": "Bearer secret"}
        root, runner = _spawn_root()
        try:
            await window.acquire("targeted", session=None, pid=os.getpid())
            rid = "e0e0e0e0e0e1"
            waiting = await _queue_deferrable(window, root.pid, rid)
            given = await client.post(
                "/api/window/verdict", json={"grant_id": rid, "verdict": "defer"},
                headers=headers)
            assert given.status == 200
            assert (await given.json())["state"] == "queued"
            assert (await asyncio.wait_for(waiting, 5))["deferred"]
            stranger = await client.post(
                "/api/window/handoff", json={"grant_id": rid, "pid": os.getpid()},
                headers=headers)
            assert stranger.status == 409
            moved = await client.post(
                "/api/window/handoff", json={"grant_id": rid, "pid": runner},
                headers=headers)
            assert moved.status == 200
            assert (await moved.json())["state"] == "queued"
            assert window._queued(rid)["pid"] == runner
        finally:
            _end(root, runner)
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())


# ---- the API ---------------------------------------------------------------- #

@PROC
def test_the_handoff_api_checks_the_tree_and_the_verdict_api_takes_defer(home, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        window = _make(tmp_path, targeted=1)
        app = build_app(manager, "secret", started_at=time.monotonic(), window=window)
        client = TestClient(TestServer(app))
        await client.start_server()
        headers = {"Authorization": "Bearer secret"}
        root = subprocess.Popen([sys.executable, "-c", ROOT], stdout=subprocess.PIPE, text=True)
        try:
            runner = int(root.stdout.readline())
            plain = await window.acquire("targeted", session="p", pid=0, verdict_aware=True)
            refused = await client.post(
                "/api/window/verdict",
                json={"grant_id": plain["grant_id"], "verdict": "defer"}, headers=headers)
            assert refused.status == 409
            assert "cannot be deferred" in (await refused.json())["error"]
            window.release(plain["grant_id"])

            held = await window.acquire("targeted", session=None, pid=root.pid, bound=True,
                                        defer_aware=True)
            gid = held["grant_id"]
            early = await client.post("/api/window/handoff",
                                      json={"grant_id": gid, "pid": runner}, headers=headers)
            assert early.status == 409, "no defer yet"
            bad = await client.post("/api/window/handoff", json={"grant_id": gid},
                                    headers=headers)
            assert bad.status == 400

            given = await client.post(
                "/api/window/verdict", json={"grant_id": gid, "verdict": "defer"},
                headers=headers)
            assert given.status == 200
            body = await given.json()
            assert body["verdict"]["verdict"] == "defer" and body["ended"] == 0
            os.kill(runner, 0)  # the defer ended nothing

            stranger = await client.post(
                "/api/window/handoff", json={"grant_id": gid, "pid": os.getpid()},
                headers=headers)
            assert stranger.status == 409
            assert "not a process the run's root" in (await stranger.json())["error"]
            missing = await client.post(
                "/api/window/handoff", json={"grant_id": "nope", "pid": runner},
                headers=headers)
            assert missing.status == 404

            moved = await client.post(
                "/api/window/handoff", json={"grant_id": gid, "pid": runner},
                headers=headers)
            assert moved.status == 200
            assert (await moved.json())["pid"] == runner
            assert window._holder(gid)["pid"] == runner
        finally:
            root.kill()
            root.wait()
            with __import__("contextlib").suppress(OSError):
                os.kill(runner, 9)
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())


# ---- the root and its runner (test_window.run_deferrable) ------------------ #

class _Grant(test_window.WindowGrant):
    """A daemon grant whose verdict and handoff are this test's."""

    def __init__(self, *, verdict_after: float, handoff_error=None, go_on_handoff=None):
        super().__init__("targeted", "g-defer", 3, "daemon", 1.5, "s-test")
        self._after = time.monotonic() + verdict_after
        self._handoff_error = handoff_error
        #: The runner's go file, written once the root asks for the handoff:
        #: the runner then cannot exit before the root has tried it.
        self._go = go_on_handoff
        self.handed = []

    def verdict(self):
        if time.monotonic() < self._after:
            return None
        return {"verdict": "defer", "by": "user (web)", "at": "2026-11-24T00:00:00+00:00"}

    def handoff(self, pid):
        self.handed.append(pid)
        if self._go is not None:
            self._go.write_text("")
        return self._handoff_error


#: The bound both handoff tests give the runner: the normal path writes go
#: within the test's own deadlines (30 s for the root, 20 s for seen.json).
GO_LIMIT = 60

#: The runner: takes the handed grant through acquire(), says what it sees,
#: waits for a file, and leaves its exit in the done file. An optional third
#: argument bounds that wait in seconds: past it the runner exits 4 instead
#: of 3, so a root that never hands off makes the test fail rather than wait
#: forever (no pytest-timeout here; claunch-qf4vx review).
RUNNER = (
    "import json, os, sys, time\n"
    "from claude_launcher import test_window\n"
    "g = test_window.acquire('targeted')\n"
    "env = g.child_env()\n"
    "out = {k: env.get(k) for k in (test_window.WINDOW_GRANT_ENV, test_window.WINDOW_CLASS_ENV,"
    " test_window.WINDOW_WORKERS_ENV, test_window.WINDOW_DEFER_RUNNER_ENV)}\n"
    "out['runner'] = test_window.is_runner(); out['wait'] = g.wait_seconds\n"
    "out['sid'] = os.getsid(0) if hasattr(os, 'getsid') else None\n"
    "out['pid'] = os.getpid(); out['ppid'] = os.getppid()\n"
    "open(sys.argv[1], 'w').write(json.dumps(out))\n"
    "limit = time.monotonic() + float(sys.argv[3]) if len(sys.argv) > 3 else None\n"
    "while not os.path.exists(sys.argv[2]):\n"
    "    if limit is not None and time.monotonic() > limit:\n"
    "        sys.exit(test_window.runner_exit(4))\n"
    "    time.sleep(0.05)\n"
    "sys.exit(test_window.runner_exit(3))\n"
)


def _read_done(done: Path, deadline: float) -> str:
    """Read the done file the runner is still writing, once it can be opened.

    The runner renames ``<done>.tmp`` onto ``done`` while this test polls.
    On Windows the name can be visible before the rename has finished, and an
    open in that span fails with PermissionError (Errno 13): a thread doing
    write-tmp + os.replace against a reader that opens right after exists()
    measured 2943 of 3000 such failures, none once the writer had returned
    (claunch-5xqhd.3.4.2). stat() is not affected, which is why
    ``gates/targeted_done`` -- it only stats -- needs no such wait.
    """
    while True:
        try:
            return done.read_text()
        except (FileNotFoundError, PermissionError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def test_a_deferred_root_exits_75_and_the_runner_finishes(tmp_path, capsys):
    seen, go = tmp_path / "seen.json", tmp_path / "go"
    grant = _Grant(verdict_after=0.5)
    started = time.monotonic()
    code = test_window.run_deferrable(
        grant, [sys.executable, "-c", RUNNER, str(seen), str(go), str(GO_LIMIT)],
        poll=0.1, state_dir=tmp_path)
    assert code == test_window.DEFER_EXIT
    assert time.monotonic() - started < 30
    assert len(grant.handed) == 1
    runner = grant.handed[0]
    os.kill(runner, 0)  # still running after the root returned
    out = capsys.readouterr().out
    assert "HUMAN VERDICT: defer by user (web)" in out
    assert str(tmp_path / "g-defer.done") in out
    done = tmp_path / "g-defer.done"
    assert not done.exists()

    deadline = time.monotonic() + 20
    while not seen.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    view = json.loads(seen.read_text())
    # The runner's pytest environment is the root's: same grant, class, width,
    # and the handover variable stops at the runner.
    root_env = grant.child_env()
    assert view[test_window.WINDOW_GRANT_ENV] == root_env[test_window.WINDOW_GRANT_ENV]
    assert view[test_window.WINDOW_CLASS_ENV] == root_env[test_window.WINDOW_CLASS_ENV]
    assert view[test_window.WINDOW_WORKERS_ENV] == root_env[test_window.WINDOW_WORKERS_ENV]
    assert view[test_window.WINDOW_DEFER_RUNNER_ENV] is None
    assert view["runner"] is True and view["wait"] == 1.5
    if hasattr(os, "getsid"):
        assert view["sid"] == runner, "the runner leads its own session"
    # The grant went to the process the root started. On Windows a venv's
    # python.exe is a launcher whose child is the interpreter, so the code
    # may run one level below the handed pid (claunch-5xqhd.3.4).
    if os.name == "nt":
        assert runner in (view["pid"], view["ppid"])
    else:
        assert view["pid"] == runner, "the runner is the handed process itself"
    # The pid file names the pid the grant was handed to.
    assert int((tmp_path / "g-defer.pid").read_text()) == runner

    go.write_text("")
    assert _read_done(done, deadline).strip() == "3", "the done file holds the runner's own exit"


def test_a_refused_handoff_waits_for_the_tests(tmp_path, capsys):
    # The go file is written by the handoff, not before the run: a runner
    # that may exit at once (~0.14s) was gone before a loaded root's first
    # poll came back, so the root returned its exit without trying the
    # handoff and printed nothing (claunch-qf4vx).
    seen, go = tmp_path / "seen.json", tmp_path / "go"
    grant = _Grant(verdict_after=0.0, handoff_error="refused", go_on_handoff=go)
    code = test_window.run_deferrable(
        grant, [sys.executable, "-c", RUNNER, str(seen), str(go), str(GO_LIMIT)],
        poll=0.05, state_dir=tmp_path)
    assert code == 3, "no 75 without the daemon's answer: the root waits for the runner"
    assert len(grant.handed) == 1
    assert "could not be handed to its runner (refused)" in capsys.readouterr().err
    assert (tmp_path / "g-defer.done").read_text().strip() == "3"


def test_a_run_without_a_verdict_returns_the_runners_exit(tmp_path):
    seen, go = tmp_path / "seen.json", tmp_path / "go"
    go.write_text("")
    grant = _Grant(verdict_after=3600)
    code = test_window.run_deferrable(
        grant, [sys.executable, "-c", RUNNER, str(seen), str(go)],
        poll=0.05, state_dir=tmp_path)
    assert code == 3 and grant.handed == []


#: A runner with tests of its own (a long child): says both pids, then waits.
LONG_RUNNER = (
    "import json, subprocess, sys, time\n"
    "from claude_launcher import test_window\n"
    "g = test_window.acquire('targeted')\n"
    "tests = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "open(sys.argv[1] + '.tmp', 'w').write(json.dumps({'runner': __import__('os').getpid(),"
    " 'tests': tests.pid}))\n"
    "__import__('os').replace(sys.argv[1] + '.tmp', sys.argv[1])\n"
    "time.sleep(60)\n"
    "sys.exit(test_window.runner_exit(0))\n"
)

#: A real root process: run_deferrable with a grant that defers after argv[1]
#: seconds (or never, if it is negative) and whose handoff the daemon takes.
ROOT_SCRIPT = (
    "import pathlib, sys, time\n"
    "from claude_launcher import test_window as tw\n"
    "class G(tw.WindowGrant):\n"
    "    def __init__(s, after):\n"
    "        super().__init__('targeted', 'g-root', 1, 'daemon', 0.0, 's-test')\n"
    "        s.at = None if after < 0 else time.monotonic() + after\n"
    "    def verdict(s):\n"
    "        if s.at is None or time.monotonic() < s.at: return None\n"
    "        return {'verdict': 'defer', 'by': 'test'}\n"
    "    def handoff(s, pid): return None\n"
    "sys.exit(tw.run_deferrable(G(float(sys.argv[1])),"
    " [sys.executable, '-c', " + repr(LONG_RUNNER) + ", sys.argv[2]],"
    " poll=0.05, state_dir=pathlib.Path(sys.argv[3])))\n"
)


def _pids(seen: Path) -> dict:
    deadline = time.monotonic() + 20
    while not seen.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    return json.loads(seen.read_text())


def _gone(pid: int, within: float = 10.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not window_verdict.memory_guard._alive(pid) or _zombie(pid):
            return True
        time.sleep(0.05)
    return False


def _cleanup(*pids: int) -> None:
    for pid in pids:
        with __import__("contextlib").suppress(OSError):
            os.kill(pid, 9)


@PROC
def test_a_root_that_dies_before_the_handoff_takes_its_runner_and_tests_with_it(tmp_path):
    """SIGTERM (a shell timeout, a group kill) is not KeyboardInterrupt: the
    runner still must not go on outside the window once its root is gone."""
    seen = tmp_path / "pids.json"
    root = subprocess.Popen([sys.executable, "-c", ROOT_SCRIPT, "-1", str(seen), str(tmp_path)])
    pids = {}
    try:
        pids = _pids(seen)
        os.kill(pids["runner"], 0)
        root.terminate()
        root.wait(timeout=10)
        assert _gone(pids["runner"]), "the runner ends when its root dies before a handoff"
        assert _gone(pids["tests"]), "and so do its tests"
    finally:
        root.kill()
        _cleanup(*pids.values())


@PROC
def test_after_the_handoff_the_runner_outlives_its_root(tmp_path):
    seen = tmp_path / "pids.json"
    root = subprocess.Popen([sys.executable, "-c", ROOT_SCRIPT, "0.3", str(seen), str(tmp_path)])
    pids = {}
    try:
        assert root.wait(timeout=30) == test_window.DEFER_EXIT
        pids = _pids(seen)
        time.sleep(1.0)  # the root's end closed the runner's stdin by now
        os.kill(pids["runner"], 0)
        os.kill(pids["tests"], 0)
        assert not _zombie(pids["runner"]) and not _zombie(pids["tests"])
    finally:
        root.kill()
        _cleanup(*pids.values())


#: A runner's watch, then a child of the runner that reads the stdin it
#: inherited. The child prints what it read and how long it took.
WATCH_CHILD = (
    "import subprocess, sys, time\n"
    "from claude_launcher import test_window as tw\n"
    "tw._watch_root(sys.stdin.fileno())\n"
    "time.sleep(0.3)  # the watch thread is in its read by now\n"
    "t = time.monotonic()\n"
    "out = subprocess.run([sys.executable, '-c',"
    " 'import sys; print(repr(sys.stdin.buffer.read()))'],"
    " capture_output=True, text=True, timeout=20).stdout.strip()\n"
    "print(out, round(time.monotonic() - t, 1), flush=True)\n"
)


def test_a_runners_children_do_not_inherit_the_watched_pipe(tmp_path):
    """The watch reads the root's pipe for the runner's whole life. A child
    that inherited that pipe as stdin read the root's bytes (or, on Windows,
    waited behind the pending read at its first call on the handle: every
    git call of a windowed targeted run stopped there, claunch-tbsay.1.1.2).
    The runner's stdin reads devnull once the watch holds its own copy."""
    runner = subprocess.Popen([sys.executable, "-c", WATCH_CHILD],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        line = runner.stdout.readline().split()
        assert line and line[0] == "b''", line
        assert float(line[1]) < 15, line
        runner.stdin.write(test_window.HANDOFF_BYTE.decode())
        runner.stdin.flush()
        assert runner.wait(timeout=20) == 0
    finally:
        runner.kill()


def test_the_state_dir_is_the_sessions_scratch_or_a_private_temp(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path))
    assert test_window.defer_state_dir() == tmp_path / "window-defer"
    monkeypatch.delenv("CLAUNCH_SCRATCH")
    fresh = test_window.defer_state_dir()
    try:
        assert fresh.name.startswith("claunch-defer-") and fresh != test_window.defer_state_dir()
    finally:
        fresh.rmdir()


def test_verdict_line_names_a_defer():
    line = test_window.verdict_line({"verdict": "defer", "by": "user (web)"})
    assert line == "HUMAN VERDICT: defer by user (web) — counted as deferred"
    assert test_window.VERDICT_EXIT["defer"] == 75 == window_mod.VERDICT_EXIT["defer"]


# ---- the root and its runner, deferred while waiting (claunch-az237.8.3) --- #

#: Points ``test_window`` at the test's daemon (argv[1] = its URL), then runs
#: the rest of the script.
_CONNECT = (
    "import os, sys\n"
    "from claude_launcher import daemon_client, test_window\n"
    "_url = os.environ['DEFER_TEST_URL']\n"
    "daemon_client.connect = lambda: daemon_client.DaemonClient(_url, 'secret', actor='')\n"
)

#: The root: queues defer_aware, and on a queued defer hands its place to a
#: runner that is this same script with ``runner`` as argv[1].
QUEUED_ROOT = _CONNECT + (
    "import json, time\n"
    "seen, go = sys.argv[2], sys.argv[3]\n"
    "if sys.argv[1] == 'runner':\n"
    "    g = test_window.acquire('targeted', wait=30, defer_aware=True)\n"
    "    env = g.child_env()\n"
    "    open(seen, 'w').write(json.dumps({'grant': env.get(test_window.WINDOW_GRANT_ENV),\n"
    "        'runner': test_window.is_runner(), 'pid': os.getpid(),\n"
    "        'handover': env.get(test_window.WINDOW_DEFER_RUNNER_ENV)}))\n"
    "    while not os.path.exists(go): time.sleep(0.05)\n"
    "    g.release()\n"
    "    sys.exit(test_window.runner_exit(3))\n"
    "try:\n"
    "    test_window.acquire('targeted', wait=30, defer_aware=True)\n"
    "except test_window.QueuedDefer as exc:\n"
    "    print('QUEUED', exc.grant.grant_id, flush=True)\n"
    "    code = test_window.defer_waiting(\n"
    "        exc, [sys.executable, __file__, 'runner', seen, go])\n"
    "    sys.exit(code)\n"
    "sys.exit(9)\n"
)


class _Served:
    """The daemon's app on a real port in a thread: the root and its runner
    are other processes and talk HTTP to it."""

    def __init__(self, home, tmp_path):
        import threading

        from aiohttp import web

        from claude_launcher.daemon.api import build_app
        from claude_launcher.daemon.manager import SessionManager

        self.window = _make(tmp_path, targeted=1)
        self.loop = asyncio.new_event_loop()
        ready = threading.Event()

        async def start():
            self.manager = SessionManager(idle_threshold=0.5, scrollback=100,
                                          restore_default=False)
            app = build_app(self.manager, "secret", started_at=time.monotonic(),
                            window=self.window)
            self.runner = web.AppRunner(app)
            await self.runner.setup()
            site = web.TCPSite(self.runner, "127.0.0.1", 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            self.url = f"http://127.0.0.1:{port}"

        def serve():
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(start())
            ready.set()
            self.loop.run_forever()

        self.thread = threading.Thread(target=serve, daemon=True)
        self.thread.start()
        assert ready.wait(20)
        from claude_launcher import daemon_client

        self.client = daemon_client.DaemonClient(self.url, "secret", actor="")

    def close(self):
        async def stop():
            await self.runner.cleanup()
            await self.manager.shutdown_all()

        asyncio.run_coroutine_threadsafe(stop(), self.loop).result(20)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)


def _until(pred, within: float = 20.0):
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        got = pred()
        if got:
            return got
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


@PROC
@pytest.mark.parametrize("stale_grant", [False, True], ids=["no-grant-env", "grant-env-dropped"])
def test_a_root_deferred_while_waiting_exits_75_and_its_runner_takes_the_place(
        home, tmp_path, stale_grant):
    """End to end, over HTTP: a person defers a waiting run; the root exits
    75 with a done file named, the runner rejoins the same place, is granted
    it when the window frees, and writes its own exit to the done file.

    The runner's pytest environment carries the place's grant id either way
    -- whether the root's own environment had a grant id that was dropped
    before acquire (``grant-env-dropped``: ``CLAUNCH_WINDOW_GRANT_ID`` of the
    calling pytest, which the root must not inherit, or it never queues) or
    had none at all."""
    served = _Served(home, tmp_path)
    seen, go = tmp_path / "seen.json", tmp_path / "go"
    script = tmp_path / "root.py"
    script.write_text(QUEUED_ROOT)
    env = dict(os.environ, DEFER_TEST_URL=served.url, CLAUNCH_SCRATCH=str(tmp_path))
    env.pop("CLAUNCH_SESSION", None)
    for key in (test_window.WINDOW_GRANT_ENV, test_window.WINDOW_CLASS_ENV,
                test_window.WINDOW_WORKERS_ENV, test_window.WINDOW_DEFER_RUNNER_ENV):
        env.pop(key, None)
    if stale_grant:
        # What the parent pytest exported; the root's caller drops it (as
        # changed_tests' own pytest children do not see it either).
        env[test_window.WINDOW_GRANT_ENV] = ""
    root = None
    try:
        held = served.client.post("/api/window/acquire", {
            "class": "targeted", "session": None, "pid": os.getpid(), "wait": 0})
        assert held["granted"]
        # A file, not a pipe: the runner inherits the root's stdout and lives
        # on, so a pipe would not reach EOF when the root exits.
        log = tmp_path / "root.out"
        with log.open("w") as sink:
            root = subprocess.Popen([sys.executable, str(script), "root", str(seen), str(go)],
                                    env=env, stdout=sink, text=True)
        rid = _until(lambda: next((q["grant_id"] for q in served.window.status()["queue"]), None))
        judged = served.client.post("/api/window/verdict",
                                    {"grant_id": rid, "verdict": "defer"})
        assert judged["state"] == "queued"
        root.wait(timeout=30)
        out = log.read_text()
        assert root.returncode == test_window.DEFER_EXIT, out
        assert f"QUEUED {rid}" in out
        done = tmp_path / "window-defer" / f"{rid}.done"
        pid_file = tmp_path / "window-defer" / f"{rid}.pid"
        assert str(done) in out
        runner = int(pid_file.read_text())
        os.kill(runner, 0)
        assert not done.exists()

        # The place waits for the runner; it is not granted while the window is held.
        entry = _until(lambda: (served.window._queued(rid) or {}).get("pid") == runner
                       and "detached_at" not in served.window._queued(rid)
                       and served.window._queued(rid))
        assert entry["handed_off"]["from"] == root.pid
        assert not seen.exists()
        served.client.post("/api/window/release",
                           {"grant_id": held["grant_id"], "owner_pid": os.getpid()})
        view = json.loads(_until(lambda: seen.exists() and seen.read_text()))
        assert view == {"grant": rid, "runner": True, "pid": runner, "handover": None}
        assert served.window._holder(rid)["pid"] == runner
        go.write_text("")
        assert _read_done(done, time.monotonic() + 20).strip() == "3"
        row = _until(lambda: next((r for r in _history(tmp_path) if r["grant_id"] == rid), None))
        assert row["end"] == "human_defer"
    finally:
        go.write_text("")
        if root is not None and root.poll() is None:
            root.kill()
            root.wait()
        served.close()


def test_a_caller_that_knows_only_human_verdict_still_exits_75():
    """An old caller (``except HumanVerdict``) of a queued defer stops with
    the verdict's exit; nothing runs outside the window."""
    grant = test_window.WindowGrant("targeted", "g1", 1, "daemon", 0.0, None, _owns=False)
    exc = test_window.QueuedDefer({"verdict": "defer", "by": "user"}, grant,
                                  wait=10, workers=1, label="x")
    assert isinstance(exc, test_window.HumanVerdict)
    assert exc.exit_code == test_window.DEFER_EXIT
    grant.release()  # holds nothing: a no-op


def test_a_defer_aware_request_says_it_can_hand_its_place_on(monkeypatch):
    sent = []

    class _Client:
        def post(self, path, body, **kwargs):
            sent.append(dict(body))
            return {"granted": True, "grant_id": "g2", "advisory_n": 1}

    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: _Client())
    monkeypatch.delenv(test_window.WINDOW_GRANT_ENV, raising=False)
    test_window.acquire("targeted", wait=0, defer_aware=True).release()
    test_window.acquire("targeted", wait=0, verdict_aware=True).release()
    assert sent[0]["defer_queued"] is True and sent[0]["defer_aware"] is True
    assert "defer_queued" not in sent[1]


def test_a_queued_defer_answer_is_raised_with_its_place(monkeypatch):
    class _Client:
        def post(self, path, body, **kwargs):
            return {"granted": False, "grant_id": body["request_id"], "deferred": True,
                    "verdict": {"verdict": "defer", "by": "user (web)"}}

    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: _Client())
    monkeypatch.delenv(test_window.WINDOW_GRANT_ENV, raising=False)
    with pytest.raises(test_window.QueuedDefer) as got:
        test_window.acquire("targeted", wait=30, defer_aware=True, workers=2, label="L")
    assert got.value.grant.grant_id and got.value.workers == 2 and got.value.label == "L"
    assert 0 < got.value.wait <= 30


def test_a_daemon_from_before_the_queued_defer_answers_as_before(monkeypatch):
    """Old-daemon compatibility: a daemon that does not know ``defer_queued``
    ignores it, never answers ``deferred``, and a verdict on a waiting run
    stays a plain HumanVerdict (nothing is handed, nothing runs)."""
    seen = []

    class _Old:
        def post(self, path, body, **kwargs):
            seen.append(body)
            return {"granted": False, "grant_id": body["request_id"],
                    "verdict": {"verdict": "skip", "by": "user (web)"}}

    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: _Old())
    monkeypatch.delenv(test_window.WINDOW_GRANT_ENV, raising=False)
    with pytest.raises(test_window.HumanVerdict) as got:
        test_window.acquire("targeted", wait=30, defer_aware=True)
    assert not isinstance(got.value, test_window.QueuedDefer)
    assert got.value.exit_code == 0
    assert seen[0]["defer_queued"] is True
