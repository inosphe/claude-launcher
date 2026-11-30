"""A person's skip / reject on a windowed run (claunch-az237.8).

The daemon side: the verdict is written on the grant before any process is
ended, a waiting run's acquire answers with it, a held run's descendants
are ended while its root lives on to read it, and a root that never reads
it is ended after the grace.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time

import pytest

from claude_launcher.daemon import window as window_mod
from claude_launcher.daemon import window_verdict
from claude_launcher.daemon.window import WindowManager


def _make(tmp_path) -> WindowManager:
    shape = dict(window_mod.DEFAULT_LIMITS, lane_targeted=0, lane_sweep=0)
    return WindowManager(
        None, caps=lambda: (1, 0), limits=lambda: shape,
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
    the background pool (claunch-4tpku); a fresh manager always does on its
    first record, since it has never pruned. The row is in memory at once but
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


# ---- the manager ----------------------------------------------------------- #

def test_a_waiting_run_answers_its_acquire_with_the_verdict(tmp_path):
    async def run():
        w = _make(tmp_path)
        held = await w.acquire("sweep", session="a", pid=os.getpid(), verdict_aware=True)
        waiting = asyncio.create_task(
            w.acquire("sweep", session="b", pid=os.getpid(), wait=10, verdict_aware=True))
        await asyncio.sleep(0.05)
        queued = w.status()["queue"][0]["grant_id"]
        answer = w.judge(queued, "skip", by="user (web)", reason="slow")
        assert answer["state"] == "queued"
        result = await asyncio.wait_for(waiting, 5)
        assert result["granted"] is False
        assert result["verdict"]["verdict"] == "skip"
        assert result["verdict"]["by"] == "user (web)"
        assert result["verdict"]["reason"] == "slow"
        assert w.status()["queue"] == []
        # The first holder is untouched and the judged run never held.
        assert [h["grant_id"] for h in w.status()["holders"]] == [held["grant_id"]]
        row = (await _landed_history(tmp_path, w))[-1]
        assert row["grant_id"] == queued
        assert row["end"] == "human_skip"
        assert row["verdict"]["verdict"] == "skip"

    asyncio.run(run())


def test_a_judged_waiter_is_never_granted(tmp_path):
    async def run():
        w = _make(tmp_path)
        held = await w.acquire("sweep", session="a", pid=os.getpid(), verdict_aware=True)
        waiting = asyncio.create_task(
            w.acquire("sweep", session="b", pid=os.getpid(), wait=10, verdict_aware=True))
        await asyncio.sleep(0.05)
        queued = w.status()["queue"][0]["grant_id"]
        # Judged and freed in the same breath, before its long-poll runs:
        # the queue must not grant it.
        w.judge(queued, "reject")
        w.release(held["grant_id"])
        assert all(h["grant_id"] != queued for h in w.status()["holders"])
        result = await asyncio.wait_for(waiting, 5)
        assert result["verdict"]["verdict"] == "reject"

    asyncio.run(run())


def test_a_held_run_keeps_its_grant_until_its_root_releases(tmp_path):
    async def run():
        w = _make(tmp_path)
        held = await w.acquire("targeted", session="a", pid=os.getpid(), verdict_aware=True, bound=True)
        answer = w.judge(held["grant_id"], "reject", by="user (web)")
        assert answer["state"] == "held"
        assert answer["pid"] == os.getpid()
        assert w.verdict_of(held["grant_id"])["verdict"] == "reject"
        view = w.session_view("a")
        assert view["holding"][0]["verdict"]["verdict"] == "reject"
        assert w.release(held["grant_id"], owner_pid=os.getpid(), protect_live=True)
        row = (await _landed_history(tmp_path, w))[-1]
        assert row["end"] == "human_reject"
        assert row["verdict"]["by"] == "user (web)"
        assert w.verdict_of(held["grant_id"]) is None

    asyncio.run(run())


def test_a_verdict_is_refused_for_bad_input_borrowed_and_twice(tmp_path):
    async def run():
        w = _make(tmp_path)
        held = await w.acquire("targeted", session="a", pid=os.getpid(), verdict_aware=True)
        assert "verdict must be" in w.judge(held["grant_id"], "maybe")["error"]
        assert w.judge("nope", "skip")["error"].startswith("no such")
        assert "state" in w.judge(held["grant_id"], "skip")
        again = w.judge(held["grant_id"], "reject")
        assert "already" in again["error"]
        assert again["verdict"]["verdict"] == "skip"
        other = await w.acquire("targeted", session="b", pid=os.getpid(), verdict_aware=True)
        w._holder(other["grant_id"])["borrowed"] = True
        w._save()
        assert "borrowed" in w.judge(other["grant_id"], "skip")["error"]

    asyncio.run(run())


def test_verdict_end_names_a_forced_ending():
    judged = {"verdict": {"verdict": "skip"}}
    assert window_mod.verdict_end(judged, "released") == "human_skip"
    assert window_mod.verdict_end(judged, "judged") == "human_skip"
    assert window_mod.verdict_end(judged, "evicted") == "human_skip_forced"
    assert window_mod.verdict_end(judged, "reaped") == "human_skip_forced"
    assert window_mod.verdict_end({}, "released") == "released"


def test_a_run_that_does_not_read_a_verdict_is_refused(tmp_path):
    """tools/browser_job.py, a daemon cleanup, a shell's ``window acquire``:
    their requests do not say verdict_aware, so a verdict would end their
    child and reach no result (claunch-az237.8 review). Refused, held or
    waiting, and nothing is written on the grant."""
    async def run():
        w = _make(tmp_path)
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        waiting = asyncio.create_task(
            w.acquire("sweep", session="b", pid=os.getpid(), wait=10))
        await asyncio.sleep(0.05)
        queued = w.status()["queue"][0]["grant_id"]
        for grant_id in (held["grant_id"], queued):
            answer = w.judge(grant_id, "skip")
            assert "does not read a verdict" in answer["error"]
            assert w.verdict_of(grant_id) is None
        view = w.session_view("a")
        assert view["holding"][0]["verdict_aware"] is False
        assert w.session_view("b")["waiting"][0]["verdict_aware"] is False
        # The waiter is still queued and is granted when the window frees.
        w.release(held["grant_id"])
        second = await asyncio.wait_for(waiting, 5)
        assert second["granted"]
        w.release(second["grant_id"])

        signal_root = await w.acquire("targeted", session="c", pid=os.getpid(),
                                      bound=True, verdict_signal=True)
        assert w.session_view("c")["holding"][0]["verdict_aware"] is True
        assert w.judge(signal_root["grant_id"], "reject")["state"] == "held"

    asyncio.run(run())


# ---- the processes ---------------------------------------------------------- #

ROOT = (
    "import subprocess, sys\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "print(child.pid, flush=True)\n"
    "child.wait()\n"
    "print('child ended', flush=True)\n"
    "import time; time.sleep(60)\n"
)


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="needs /proc for the tree")
def test_end_descendants_spares_the_root():
    root = subprocess.Popen([sys.executable, "-c", ROOT], stdout=subprocess.PIPE, text=True)
    try:
        child = int(root.stdout.readline())
        sent = window_verdict.end_descendants(root.pid, grace=2.0)
        assert sent >= 1
        assert root.stdout.readline().strip() == "child ended"
        assert root.poll() is None
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            # A zombie until the root reaps it; the root's wait() did.
            time.sleep(0.1)
        else:
            pytest.fail("the child outlived end_descendants")
    finally:
        root.kill()
        root.wait()


def test_apply_ends_descendants_and_signals_a_verdict_signal_root(tmp_path):
    async def run():
        w = _make(tmp_path)
        held = await w.acquire("targeted", session="a", pid=4242, bound=True,
                               verdict_signal=True)
        ended, signalled = [], []
        answer = await window_verdict.apply(
            w, held["grant_id"], "skip", by="user (web)",
            ender=lambda pid: ended.append(pid) or 3,
            signaller=lambda pid: signalled.append(pid) or True,
        )
        assert answer["state"] == "held"
        assert answer["ended"] == 3 and answer["signalled"] is True
        assert ended == [4242] and signalled == [4242]

        plain = await w.acquire("targeted", session="b", pid=4343, bound=True, verdict_aware=True)
        signalled.clear()
        answer = await window_verdict.apply(
            w, plain["grant_id"], "reject",
            ender=lambda pid: 0, signaller=lambda pid: signalled.append(pid) or True,
        )
        assert answer["signalled"] is False and signalled == []

        waiting = await window_verdict.apply(w, "missing", "skip", ender=lambda pid: 1)
        assert "error" in waiting

    asyncio.run(run())


def test_the_clock_ends_a_root_that_kept_the_window(tmp_path):
    async def run():
        w = _make(tmp_path)
        held = await w.acquire("targeted", session="a", pid=4242, verdict_aware=True)
        fresh = await w.acquire("targeted", session="b", pid=4343, verdict_aware=True)
        w.judge(held["grant_id"], "skip")
        w.judge(fresh["grant_id"], "reject")
        # Only the first verdict is older than the grace.
        w._holder(held["grant_id"])["verdict"]["at"] = "2026-01-01T00:00:00+00:00"
        w._save()
        ended, told = [], []

        class Session:
            exited = False

            async def deliver(self, text):
                told.append(text)

        manager = type("M", (), {"get": lambda self, name: Session()})()
        clock = window_verdict.VerdictClock(w, manager,
                                            ender=lambda pid: ended.append(pid) or 1)
        out = await clock.tick()
        assert [h["grant_id"] for h in out] == [held["grant_id"]]
        assert ended == [4242]
        assert [h["grant_id"] for h in w.status()["holders"]] == [fresh["grant_id"]]
        row = (await _landed_history(tmp_path, w))[-1]
        assert row["grant_id"] == held["grant_id"]
        assert row["end"] == "human_skip_forced"
        assert len(told) == 1 and "No receipt was written" in told[0]
        assert held["grant_id"] in told[0]

    asyncio.run(run())


# ---- the API ---------------------------------------------------------------- #

def test_the_verdict_api_is_a_persons_and_the_root_reads_it(home, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        window = _make(tmp_path)
        app = build_app(manager, "secret", started_at=time.monotonic(), window=window)
        client = TestClient(TestServer(app))
        await client.start_server()
        headers = {"Authorization": "Bearer secret"}
        try:
            plain = await window.acquire("sweep", session="plain", pid=0)
            refused_plain = await client.post(
                "/api/window/verdict",
                json={"grant_id": plain["grant_id"], "verdict": "skip"},
                headers=headers,
            )
            assert refused_plain.status == 409
            assert "does not read a verdict" in (await refused_plain.json())["error"]
            window.release(plain["grant_id"])

            held = await window.acquire("sweep", session="holder", pid=0,
                                        verdict_aware=True)
            refused = await client.post(
                "/api/window/verdict",
                json={"grant_id": held["grant_id"], "verdict": "skip"},
                headers={**headers, "X-Claunch-Actor": "agent:s1"},
            )
            assert refused.status == 403
            assert window.verdict_of(held["grant_id"]) is None

            bad = await client.post(
                "/api/window/verdict",
                json={"grant_id": held["grant_id"], "verdict": "maybe"},
                headers=headers,
            )
            assert bad.status == 400
            missing = await client.post(
                "/api/window/verdict", json={"grant_id": "nope", "verdict": "skip"},
                headers=headers,
            )
            assert missing.status == 404

            given = await client.post(
                "/api/window/verdict",
                json={"grant_id": held["grant_id"], "verdict": "skip", "reason": "flaky"},
                headers=headers,
            )
            assert given.status == 200
            body = await given.json()
            assert body["state"] == "held" and body["verdict"]["reason"] == "flaky"
            # A pid-less grant has no process to end.
            assert body["ended"] == 0

            again = await client.post(
                "/api/window/verdict",
                json={"grant_id": held["grant_id"], "verdict": "reject"},
                headers=headers,
            )
            assert again.status == 409

            read = await (await client.get(
                f"/api/window/verdict?grant_id={held['grant_id']}", headers=headers,
            )).json()
            assert read["verdict"]["verdict"] == "skip"
            assert read["verdict"]["by"].startswith("user")
            none = await (await client.get(
                "/api/window/verdict?grant_id=nope", headers=headers)).json()
            assert none == {"verdict": None}
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())
