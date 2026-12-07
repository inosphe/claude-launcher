"""A cflow2 start the daemon makes is not run on its event loop.

The daemon creates a session's run on its event loop. claunch-5jwx2 moved the
run's chart snapshot to a worker and kept the rest of the start -- the state,
the save (an SQLite commit and an fsynced checkpoint replace) -- on the loop.
On a saturated disk that save was 16 of the samples in 28 loop stalls of 5 s
or more (claunch-lrt95.6), so ``cflow2_web.start_run_async`` now runs the
whole start on the daemon's background pool.

What is pinned here:

- on the async start, neither the snapshot's serialization nor the save runs
  on the loop thread;
- the async start writes the same ``chart.json`` bytes and the same
  structural state as the sync ``start``;
- the spawn path (``onboard.arrange``) goes through the async start;
- the start holds the slot lock to its save: a reader on another thread sees
  no run or the finished one, never a part, and a second start on the same
  scope waits for the first;
- the sync ``start`` is unchanged: the snapshot exists before the Run is
  built, it equals ``chart.to_json()``, and ``started`` is the first event.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from claude_launcher.cflow2 import ir, layers, runtime
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import cflow2_web, onboard

PICK = """\
cflow: 2
name: pick
description: a user choice, then a bounded loop
nodes:
  a: {title: Step A, prompt: do a}
  b: {title: Step B, prompt: do b}
  c: {title: Step C, prompt: do c}
body:
  seq:
    - choose:
        prompt: which way?
        chooser: agent
        options:
          left: {then: a}
          right: {then: b}
    - loop: {while: "true", max: 1, do: c}
"""


@pytest.fixture
def proj(home, tmp_path, monkeypatch):
    d = tmp_path / "proj"
    v2 = d / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "pick.yaml").write_text(PICK, encoding="utf-8")
    monkeypatch.setattr(layers, "package_dir", lambda: tmp_path / "no-package-v2")
    monkeypatch.setattr(cflow2_web, "_LISTS", {})
    monkeypatch.setattr(cflow2_web, "_DEFS", {})
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.chdir(d)
    return d


def _threads_calling_to_json(monkeypatch):
    """Every ``ir.Chart.to_json`` call recorded as its thread id."""
    seen = []
    real = ir.Chart.to_json

    def spy(self):
        seen.append(threading.get_ident())
        return real(self)

    monkeypatch.setattr(ir.Chart, "to_json", spy)
    return seen


def _threads_calling_commit(monkeypatch):
    """Every ``RunStore.commit`` (the save: SQLite and checkpoint) as its thread id."""
    seen = []
    real = RunStore.commit

    def spy(self, *args, **kwargs):
        seen.append(threading.get_ident())
        return real(self, *args, **kwargs)

    monkeypatch.setattr(RunStore, "commit", spy)
    return seen


def _start_async(chart, proj, scope):
    # the loop runs on this (the test's) thread, as the daemon's does
    return asyncio.run(cflow2_web.start_run_async(chart, cwd=str(proj), scope=scope, caps={}))


def test_start_run_async_writes_the_chart_off_the_loop_thread(proj, monkeypatch):
    chart = layers.load("pick", str(proj))
    seen = _threads_calling_to_json(monkeypatch)
    out = _start_async(chart, proj, "w1")
    assert out["status"] == "running"
    assert seen, "the snapshot was never serialized"
    assert threading.get_ident() not in seen, "the chart was serialized on the loop thread"


def test_start_run_async_saves_the_run_off_the_loop_thread(proj, monkeypatch):
    chart = layers.load("pick", str(proj))
    saves = _threads_calling_commit(monkeypatch)
    _start_async(chart, proj, "w1")
    assert saves, "the start never saved the run"
    assert threading.get_ident() not in saves, "the run was saved on the loop thread"


def test_start_run_async_leaves_the_chart_it_was_given_unchanged(proj):
    """The worker serializes the caller's chart: neither side may see it move."""
    chart = layers.load("pick", str(proj))
    before = chart.to_dict()
    _start_async(chart, proj, "w1")
    assert chart.to_dict() == before


def test_start_run_async_and_start_write_the_same_chart_and_state(proj):
    chart = layers.load("pick", str(proj))
    runtime.start(chart, cwd=str(proj), scope="sync-run", caps={})
    _start_async(chart, proj, "async-run")

    sync_chart = RunStore(str(proj), "sync-run").chart_path.read_bytes()
    async_chart = RunStore(str(proj), "async-run").chart_path.read_bytes()
    assert sync_chart == async_chart == chart.to_json().encode("utf-8")

    a = RunStore(str(proj), "sync-run").load_state()
    b = RunStore(str(proj), "async-run").load_state()
    keys = ("workflow", "status", "active", "params", "data", "result", "caps")
    assert {k: a.get(k) for k in keys} == {k: b.get(k) for k in keys}


def test_a_start_in_flight_is_whole_or_absent_to_other_threads(proj, monkeypatch):
    """The start holds the slot lock to its save. While the save is held up,
    a reader on another thread sees no run or the finished one, and a second
    start on the same scope waits on the lock until the first is done."""
    chart = layers.load("pick", str(proj))
    in_save = threading.Event()
    release = threading.Event()
    real = RunStore.commit

    def slow_commit(self, *args, **kwargs):
        in_save.set()
        release.wait(5)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(RunStore, "commit", slow_commit)
    first = threading.Thread(target=_start_async, args=(chart, proj, "w1"))
    first.start()
    assert in_save.wait(5), "the start never reached its save"

    seen = []
    second_done = []

    def second():
        try:
            runtime.start(chart, cwd=str(proj), scope="w1", caps={})
            second_done.append(("started", time.monotonic()))
        except Exception as exc:  # noqa: BLE001 -- refused once the first run is live
            second_done.append((type(exc).__name__, time.monotonic()))

    racer = threading.Thread(target=second)
    racer.start()
    for _ in range(5):
        try:
            seen.append(cflow2_web.live_run(str(proj), "w1"))
        except Exception as exc:  # noqa: BLE001
            seen.append(type(exc).__name__)
        time.sleep(0.02)
    assert not second_done, "a second start on the scope did not wait for the slot lock"
    released_at = time.monotonic()
    release.set()
    first.join(5)
    racer.join(5)
    assert all(s is None for s in seen), f"a reader saw a part of the start: {seen}"
    assert second_done and second_done[0][1] >= released_at
    assert second_done[0][0] == "FlowError", second_done
    state = RunStore(str(proj), "w1").load_state()
    assert state["status"] == "running"


def test_sync_start_keeps_its_snapshot_order_and_files(proj, monkeypatch):
    chart = layers.load("pick", str(proj))
    st = RunStore(str(proj), "w1")
    order = []
    real = runtime._new_run_finish

    def spy(*args, **kwargs):
        # the snapshot is written once, before the Run exists
        order.append(("finish", st.chart_path.exists()))
        return real(*args, **kwargs)

    monkeypatch.setattr(runtime, "_new_run_finish", spy)
    out = runtime.start(chart, cwd=str(proj), scope="w1", caps={})
    assert order == [("finish", True)]
    assert out["status"] == "running"
    assert st.chart_path.read_text(encoding="utf-8") == chart.to_json()
    assert st.state_path.is_file() or st.checkpoint_path.exists()
    journal = st.journal()
    assert journal and journal[0]["event"] == "started"
    assert journal[0]["run"] == st.load_state()["run_id"]


def test_the_spawn_path_does_not_serialize_or_save_on_the_loop(proj, monkeypatch):
    plan = onboard.preflight({"workflow": "pick", "workflow_version": 2, "task": "go"},
                             mesh_mgr=None, session_name="w1", cwd=str(proj),
                             harness="claude")
    seen = _threads_calling_to_json(monkeypatch)  # after preflight: only arrange counts

    async def go():
        return await onboard.arrange(plan, name="w1", cwd=str(proj), mesh_mgr=None)

    saves = _threads_calling_commit(monkeypatch)
    report, _opening = asyncio.run(go())
    assert report["workflow"]["ok"] is True
    assert seen, "the run's chart was never serialized"
    assert threading.get_ident() not in seen, "the spawn path serialized on the loop thread"
    assert saves and threading.get_ident() not in saves, "the spawn path saved on the loop thread"


def test_the_spawn_path_writes_the_same_chart_as_the_sync_start(proj):
    plan = onboard.preflight({"workflow": "pick", "workflow_version": 2, "task": "go"},
                             mesh_mgr=None, session_name="w1", cwd=str(proj),
                             harness="claude")
    started = asyncio.run(onboard._start_v2(plan, name="w1", cwd=str(proj)))
    assert started["ok"] is True
    chart = layers.load("pick", str(proj))
    spawned = RunStore(str(proj), "w1").chart_path.read_text(encoding="utf-8")
    runtime.start(chart, cwd=str(proj), scope="w2",
                  caps=runtime.resolve_caps(plan.profile or None))
    assert spawned == RunStore(str(proj), "w2").chart_path.read_text(encoding="utf-8")


def test_a_start_does_not_wait_behind_a_full_background_pool(proj):
    """The clocks' scans share the background pool, and a scan ran up to
    118 s in one daemon (claunch-lrt95.6). The start has its own executor
    (``pools.cflow2_start``), so with every background worker in a scan a
    start still finishes at once."""
    from claude_launcher.daemon import pools

    chart = layers.load("pick", str(proj))
    release = threading.Event()

    async def main():
        loop = asyncio.get_running_loop()
        pools.install(loop, {"thread_pool_background": 2})
        started = [threading.Event(), threading.Event()]
        scans = [
            asyncio.ensure_future(pools.background(lambda e=e: (e.set(), release.wait(10))))
            for e in started
        ]
        for e in started:
            assert await loop.run_in_executor(None, e.wait, 5)
        t0 = time.monotonic()
        out = await cflow2_web.start_run_async(chart, cwd=str(proj), scope="w1", caps={})
        took = time.monotonic() - t0
        release.set()
        await asyncio.gather(*scans)
        return out, took

    try:
        out, took = asyncio.run(main())
    finally:
        release.set()
        pools.shutdown()
    assert out["status"] == "running"
    assert took < 0.5, f"the start waited {took:.2f}s behind a full background pool"
