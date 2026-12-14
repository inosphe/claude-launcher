"""The session memory watch (daemon/session_memory.py), the per-platform
process memory reader (daemon/proc_memory.py) and the per-platform hard limit
(daemon/memory_limit.py).

On 2026-12-11 one session's ``node tests/web/threadspane_check.js`` reached
37 GB in 17 seconds, four times, and took the machine down each time. These
cases pin what the watch does about such a process: it measures each
session's tree, ends the tree's largest process other than the harness when
the tree passes its limit or the machine passes its share, tells the session,
and never ends the harness itself. The Settings card is run against stub
nodes by tests/web/sessionmemorysetting_check.js.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import memory_guard, memory_limit, proc_memory
from claude_launcher.daemon import session_memory as sm
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager
from claude_launcher.daemon.proc_memory import ProcMem

MIB = 1024 * 1024
GIB = 1024 * MIB
BEARER = {"Authorization": "Bearer sekrit"}
ROUTE = "/api/session-memory-setting"

CFG = {"watch": True, "limit_mb": 8192, "system_pct": 90.0, "hard_limit_mb": 16384}


def _snap(*rows):
    """``(pid, ppid, gib)`` rows as a snapshot."""
    return {pid: ProcMem(pid, ppid, int(gib * GIB)) for pid, ppid, gib in rows}


# ---- trees ----------------------------------------------------------------- #

def test_a_tree_is_the_harness_and_every_descendant():
    snap = _snap((10, 1, 0.3), (11, 10, 0.1), (12, 11, 2.0), (20, 1, 0.3), (99, 1, 5.0))
    found = {t.session: t for t in sm.trees({"a": 10, "b": 20, "gone": 30}, snap)}
    assert set(found) == {"a", "b"}
    assert set(found["a"].procs) == {10, 11, 12}
    assert found["a"].total == int(0.3 * GIB) + int(0.1 * GIB) + int(2.0 * GIB)
    assert set(found["b"].procs) == {20}


def test_a_process_that_left_its_parent_is_counted_through_the_scope():
    # 12 was reparented to init (setsid + fork): the ppid tree loses it, the
    # session's memory scope still lists it.
    snap = _snap((10, 1, 0.3), (12, 1, 6.0), (13, 12, 1.0))
    tree = sm.trees({"a": 10}, snap, members=lambda root: {10, 12})[0]
    assert set(tree.procs) == {10, 12, 13}


# ---- decide ---------------------------------------------------------------- #

def test_a_tree_over_its_limit_loses_its_largest_process_not_the_harness():
    snap = _snap((10, 1, 0.5), (11, 10, 1.0), (12, 11, 9.0))
    actions = sm.decide(sm.trees({"a": 10}, snap), CFG, used_pct=40.0)
    assert [(a.session, a.pid, a.reason) for a in actions] == [("a", 12, "session_limit")]


def test_a_tree_under_its_limit_is_left_alone():
    snap = _snap((10, 1, 0.5), (12, 10, 7.0))
    assert sm.decide(sm.trees({"a": 10}, snap), CFG, used_pct=40.0) == []


def test_a_tree_over_its_limit_by_its_harness_alone_ends_nothing():
    snap = _snap((10, 1, 8.5), (11, 10, 0.2))
    actions = sm.decide(sm.trees({"a": 10}, snap), CFG, used_pct=40.0)
    assert [(a.pid, a.reason) for a in actions] == [(10, "harness_over_limit")]


def test_machine_pressure_ends_the_largest_process_of_the_largest_tree():
    snap = _snap((10, 1, 0.5), (11, 10, 3.0), (20, 1, 0.5), (21, 20, 5.0), (22, 20, 0.4))
    actions = sm.decide(sm.trees({"a": 10, "b": 20}, snap), CFG, used_pct=93.0)
    assert [(a.session, a.pid, a.reason) for a in actions] == [("b", 21, "system_pressure")]


def test_machine_pressure_does_not_end_a_small_process():
    snap = _snap((10, 1, 0.5), (11, 10, 0.3))
    assert sm.decide(sm.trees({"a": 10}, snap), CFG, used_pct=99.0) == []


def test_machine_pressure_below_its_share_ends_nothing():
    snap = _snap((10, 1, 0.5), (11, 10, 5.0))
    assert sm.decide(sm.trees({"a": 10}, snap), CFG, used_pct=89.9) == []


def test_a_session_at_rest_is_not_acted_on_again():
    snap = _snap((10, 1, 0.5), (12, 10, 9.0))
    assert sm.decide(sm.trees({"a": 10}, snap), CFG, used_pct=99.0, resting={"a"}) == []


def test_one_session_limit_action_is_enough_for_a_pass_under_pressure():
    snap = _snap((10, 1, 0.5), (12, 10, 9.0), (20, 1, 0.5), (21, 20, 4.0))
    actions = sm.decide(sm.trees({"a": 10, "b": 20}, snap), CFG, used_pct=95.0)
    assert [(a.session, a.reason) for a in actions] == [("a", "session_limit")]


# ---- settings -------------------------------------------------------------- #

def _save(**values):
    def _mutate(doc):
        doc.setdefault("daemon", {}).update(
            {f"session_memory_{k}": v for k, v in values.items()})
    store.update(_mutate)


def test_the_defaults(home):
    assert sm.settings() == {"watch": True, "limit_mb": 8192, "system_pct": 90.0,
                             "hard_limit_mb": 16384}
    for key, value in sm.DEFAULTS.items():
        assert store.DAEMON_DEFAULTS[f"session_memory_{key}"] == value


def test_a_hand_edited_value_is_clamped_or_falls_back(home):
    _save(limit_mb=1, system_pct="junk", hard_limit_mb=-5)
    cfg = sm.settings()
    assert cfg["limit_mb"] == sm.LIMIT_MB_RANGE[0]
    assert cfg["system_pct"] == sm.DEFAULTS["system_pct"]
    assert cfg["hard_limit_mb"] == 0


# ---- the watch ------------------------------------------------------------- #

class _Manager:
    def __init__(self, **roots):
        self.sessions = {
            name: SimpleNamespace(sdef=SimpleNamespace(name=name), pid=pid, exited=False,
                                  delivered=[])
            for name, pid in roots.items()
        }

    def list(self):
        return list(self.sessions.values())

    def get(self, name):
        return self.sessions[name]


@pytest.fixture
def table():
    rows = {}
    proc_memory.set_reader(lambda: dict(rows))
    yield rows
    proc_memory.set_reader(None)


def test_a_pass_ends_the_process_records_it_and_rests(home, table, tmp_path):
    table.update(_snap((10, 1, 0.4), (11, 10, 0.1), (12, 11, 12.0)))
    killed = []
    events = tmp_path / "events.jsonl"
    watch = sm.SessionMemoryWatch(_Manager(s1=10), used_pct=lambda: 50.0,
                                  kill=killed.append, events_path=events)
    actions = watch.pass_once()
    deadline = time.monotonic() + 2
    while not killed and time.monotonic() < deadline:
        time.sleep(0.01)
    assert [a.pid for a in actions] == [12] and killed == [12]
    record = json.loads(events.read_text().splitlines()[0])
    assert record["session"] == "s1" and record["pid"] == 12 and record["ended"]
    assert record["reason"] == "session_limit"
    assert watch.view()["recent"][0]["pid"] == 12
    # Still over on the next pass: the session is resting.
    assert watch.pass_once() == []


def test_switched_off_it_measures_and_keeps_the_peak_but_ends_nothing(home, table, tmp_path):
    _save(watch=False)
    table.update(_snap((10, 1, 0.4), (12, 10, 12.0)))
    killed = []
    watch = sm.SessionMemoryWatch(_Manager(s1=10), used_pct=lambda: 99.0,
                                  kill=killed.append, events_path=tmp_path / "e.jsonl")
    assert watch.pass_once() == []
    table.clear()
    table.update(_snap((10, 1, 0.4)))
    watch.pass_once()
    view = watch.view()
    assert killed == []
    assert view["sessions"][0]["bytes"] == int(0.4 * GIB)
    assert view["sessions"][0]["peak_bytes"] == int(0.4 * GIB) + 12 * GIB


def test_the_session_is_told_what_was_ended(home, table, tmp_path):
    table.update(_snap((10, 1, 0.4), (12, 10, 12.0)))
    manager = _Manager(s1=10)

    async def deliver(text):
        manager.sessions["s1"].delivered.append(text)

    manager.sessions["s1"].deliver = deliver

    async def go():
        watch = sm.SessionMemoryWatch(manager, loop=asyncio.get_running_loop(),
                                      used_pct=lambda: 50.0, kill=lambda pid: None,
                                      events_path=tmp_path / "e.jsonl")
        await asyncio.to_thread(watch.pass_once)
        for _ in range(50):
            if manager.sessions["s1"].delivered:
                break
            await asyncio.sleep(0.01)

    asyncio.run(go())
    [text] = manager.sessions["s1"].delivered
    assert "ended pid 12" in text and "per-session limit of 8192 MB" in text


def test_the_harness_over_its_limit_is_reported_once(home, table, tmp_path):
    table.update(_snap((10, 1, 9.0)))
    killed = []
    watch = sm.SessionMemoryWatch(_Manager(s1=10), used_pct=lambda: 50.0,
                                  kill=killed.append, events_path=tmp_path / "e.jsonl")
    watch.pass_once()
    watch.pass_once()
    assert killed == []
    assert [e["reason"] for e in watch.view()["recent"]] == ["harness_over_limit"]


def test_the_thread_runs_passes_until_stopped(home, table, tmp_path):
    table.update(_snap((10, 1, 0.1)))
    watch = sm.SessionMemoryWatch(_Manager(s1=10), poll=0.01, used_pct=lambda: 10.0,
                                  kill=lambda pid: None, events_path=tmp_path / "e.jsonl")
    watch.start()
    deadline = time.monotonic() + 2
    while watch.passes < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    watch.stop()
    assert watch.passes >= 3


# ---- proc_memory ----------------------------------------------------------- #

def _stat(pid, comm, ppid, rss_pages):
    # pid (comm) state ppid pgrp session tty tpgid flags minflt cminflt majflt
    # cmajflt utime stime cutime cstime priority nice threads itreal starttime
    # vsize rss ...
    fields = ["S", str(ppid)] + ["0"] * 19 + [str(rss_pages)] + ["0"] * 20
    return f"{pid} ({comm}) " + " ".join(fields)


def test_the_linux_reader_takes_the_parent_and_rss_from_stat(tmp_path):
    for pid, comm, ppid, pages in ((10, "claude", 1, 1000), (12, "node (x) y", 10, 2000)):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "stat").write_text(_stat(pid, comm, ppid, pages))
    (tmp_path / "self").mkdir()
    snap = proc_memory._read_linux(str(tmp_path))
    page = proc_memory._PAGE
    assert snap[10] == ProcMem(10, 1, 1000 * page)
    assert snap[12] == ProcMem(12, 10, 2000 * page)


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="Linux /proc")
def test_the_linux_reader_sees_this_process():
    me = proc_memory._read_linux()[os.getpid()]
    assert me.ppid == os.getppid() and me.rss > 0


# ---- memory_limit ---------------------------------------------------------- #

def test_without_a_backend_the_argv_is_unchanged(home):
    memory_limit.set_backend(memory_limit.NullBackend())
    argv, env = memory_limit.spawn_argv(["claude", "--x"], {"A": "1"}, "s1")
    assert argv == ["claude", "--x"] and env == {"A": "1"}
    assert memory_limit.backend().status()["available"] is False


def test_a_ready_systemd_backend_starts_the_harness_in_a_limited_scope(home):
    be = memory_limit.SystemdScopeBackend()
    be._status = {"backend": be.name, "available": True, "reason": ""}
    be._exe = "/usr/bin/systemd-run"
    be._env_fill = {"XDG_RUNTIME_DIR": "/run/user/1000"}
    memory_limit.set_backend(be)
    argv, env = memory_limit.spawn_argv(["claude", "--x"], {"A": "1"}, "s1/odd name")
    assert argv[:5] == ["/usr/bin/systemd-run", "--user", "--scope", "--quiet", "--collect"]
    unit = next(a for a in argv if a.startswith("--unit="))
    assert unit.startswith("--unit=claunch-mem-s1_odd_name-")
    assert f"MemoryMax={16384 * MIB}" in argv and "MemorySwapMax=0" in argv
    assert argv[argv.index("--") + 1:] == ["claude", "--x"]
    assert env == {"A": "1", "XDG_RUNTIME_DIR": "/run/user/1000"}


def test_a_systemd_backend_not_yet_probed_does_not_wrap(home):
    memory_limit.set_backend(memory_limit.SystemdScopeBackend())
    argv, _ = memory_limit.spawn_argv(["claude"], {}, "s1")
    assert argv == ["claude"]


def test_a_hard_limit_of_zero_does_not_wrap(home):
    _save(hard_limit_mb=0)
    be = memory_limit.SystemdScopeBackend()
    be._status = {"backend": be.name, "available": True, "reason": ""}
    be._exe = "/usr/bin/systemd-run"
    memory_limit.set_backend(be)
    assert memory_limit.spawn_argv(["claude"], {}, "s1")[0] == ["claude"]


def test_a_failed_probe_says_why(home, monkeypatch):
    be = memory_limit.SystemdScopeBackend()
    monkeypatch.setattr(memory_limit.shutil, "which", lambda name: None)
    status = be.status()
    assert status == {"backend": "systemd-scope", "available": False,
                      "reason": "systemd-run is not installed"}
    assert not be.ready()


def test_the_platform_picks_its_backend(monkeypatch):
    for platform, cls in (("linux", memory_limit.SystemdScopeBackend),
                          ("win32", memory_limit.JobObjectBackend),
                          ("darwin", memory_limit.NullBackend)):
        monkeypatch.setattr(memory_limit.sys, "platform", platform)
        assert type(memory_limit._pick()) is cls


# ---- the API --------------------------------------------------------------- #

def _with_client(body):
    async def go():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(go())


def test_get_and_put(home):
    async def body(client):
        data = await (await client.get(ROUTE, headers=BEARER)).json()
        assert (data["watch"], data["limit_mb"], data["system_pct"], data["hard_limit_mb"]) \
            == (True, 8192, 90.0, 16384)
        assert data["defaults"] == sm.DEFAULTS
        assert data["ranges"]["hard_limit_mb"] == [0, 1024 * 1024]
        assert data["hard_limit"]["backend"] == "none"
        resp = await client.put(ROUTE, headers=BEARER,
                                json={"watch": False, "limit_mb": 4096, "system_pct": 85,
                                      "hard_limit_mb": 0})
        assert resp.status == 200
        data = await resp.json()
        assert (data["watch"], data["limit_mb"], data["system_pct"], data["hard_limit_mb"]) \
            == (False, 4096, 85.0, 0)
        saved = store.load()["daemon"]
        assert saved["session_memory_limit_mb"] == 4096
        assert saved["session_memory_hard_limit_mb"] == 0
        assert data["kill_guard"] is True                     # daemon/kill_guard.py, on by default
        data = await (await client.put(ROUTE, headers=BEARER, json={"kill_guard": False})).json()
        assert data["kill_guard"] is False and store.load()["daemon"]["kill_guard"] is False

    _with_client(body)


@pytest.mark.parametrize("payload", [
    {}, {"watch": "yes"}, {"kill_guard": "no"}, {"limit_mb": 100}, {"limit_mb": 4096.5}, {"system_pct": 101},
    {"hard_limit_mb": -1}, {"limit_mb": True}, {"limit_mb": 8192, "hard_limit_mb": 4096},
])
def test_put_refuses_and_writes_nothing(home, payload):
    async def body(client):
        resp = await client.put(ROUTE, headers=BEARER, json=payload)
        assert resp.status == 400, payload
        assert "session_memory_limit_mb" not in (store.load().get("daemon") or {})

    _with_client(body)


def test_requires_the_bearer_token(home):
    async def body(client):
        assert (await client.get(ROUTE)).status == 401

    _with_client(body)
