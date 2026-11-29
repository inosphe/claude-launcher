"""The chart snapshot of a start is not written on the event loop (claunch-5jwx2).

The daemon creates a session's run on its event loop, and the run's chart
snapshot -- serialize the IR, then the fsynced atomic replace of
``chart.json`` -- ran there with it. A 14.19 s stall was sampled with
``store.write_chart`` at the bottom of the stack (the cause of that stall is
still unmeasured; this change does not claim it). ``runtime.start_async`` is
the same transaction as ``runtime.start`` with only that snapshot written on
a worker thread: everything that applies the start to run state stays on the
caller's thread.

What is pinned here:

- ``start_async`` serializes on a thread that is not the one running the loop,
  and builds the run's state on the loop thread;
- ``start_async`` and ``start`` write the same ``chart.json`` bytes and the
  same structural state;
- the spawn path (``onboard.arrange``) goes through the async start, so a big
  chart is not serialized on the spawning loop;
- the sync ``start`` is unchanged: the snapshot exists before the Run is
  built, it equals ``chart.to_json()``, and ``started`` is the first event.
"""

from __future__ import annotations

import asyncio
import threading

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


def test_start_async_writes_the_chart_off_the_loop_thread(proj, monkeypatch):
    chart = layers.load("pick", str(proj))
    seen = _threads_calling_to_json(monkeypatch)

    async def go():
        # the loop runs on this (the test's) thread, as the daemon's does
        return await runtime.start_async(chart, cwd=str(proj), scope="w1", caps={})

    out = asyncio.run(go())
    assert out["status"] == "running"
    assert seen, "the snapshot was never serialized"
    assert threading.get_ident() not in seen, "the chart was serialized on the loop thread"


def test_start_async_keeps_state_work_on_the_loop_thread(proj, monkeypatch):
    chart = layers.load("pick", str(proj))
    threads = []
    real = runtime._new_run_finish

    def spy(*args, **kwargs):
        threads.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(runtime, "_new_run_finish", spy)
    asyncio.run(runtime.start_async(chart, cwd=str(proj), scope="w1", caps={}))
    assert threads == [threading.get_ident()]


def test_start_async_leaves_the_chart_it_was_given_unchanged(proj):
    """The worker serializes the caller's chart: neither side may see it move."""
    chart = layers.load("pick", str(proj))
    before = chart.to_dict()
    asyncio.run(runtime.start_async(chart, cwd=str(proj), scope="w1", caps={}))
    assert chart.to_dict() == before


def test_start_async_and_start_write_the_same_chart_and_state(proj):
    chart = layers.load("pick", str(proj))
    runtime.start(chart, cwd=str(proj), scope="sync-run", caps={})
    asyncio.run(runtime.start_async(chart, cwd=str(proj), scope="async-run", caps={}))

    sync_chart = RunStore(str(proj), "sync-run").chart_path.read_bytes()
    async_chart = RunStore(str(proj), "async-run").chart_path.read_bytes()
    assert sync_chart == async_chart == chart.to_json().encode("utf-8")

    a = RunStore(str(proj), "sync-run").load_state()
    b = RunStore(str(proj), "async-run").load_state()
    keys = ("workflow", "status", "active", "params", "data", "result", "caps")
    assert {k: a.get(k) for k in keys} == {k: b.get(k) for k in keys}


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


def test_the_spawn_path_does_not_serialize_the_chart_on_the_loop(proj, monkeypatch):
    plan = onboard.preflight({"workflow": "pick", "workflow_version": 2, "task": "go"},
                             mesh_mgr=None, session_name="w1", cwd=str(proj),
                             harness="claude")
    seen = _threads_calling_to_json(monkeypatch)  # after preflight: only arrange counts

    async def go():
        return await onboard.arrange(plan, name="w1", cwd=str(proj), mesh_mgr=None)

    report, _opening = asyncio.run(go())
    assert report["workflow"]["ok"] is True
    assert seen, "the run's chart was never serialized"
    assert threading.get_ident() not in seen, "the spawn path serialized on the loop thread"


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
