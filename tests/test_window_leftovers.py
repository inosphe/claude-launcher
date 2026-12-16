"""A memory reclaim that leaves processes alive (claunch-brdp5).

The window must not look empty while they run: the history line and status
say what was left, new sweeps and heavy runs wait, and a person can clear
the record. A pid counts only while it is still the same process (birth
time, claunch-iw67w): a reused pid or an unreadable birth time never blocks.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time

import pytest

from claude_launcher import cli_window
from claude_launcher.daemon import memory_guard
from claude_launcher.daemon.window import WindowManager, clean_result

GIB = 1024 ** 3


def _use(pct: float) -> None:
    total = 100 * GIB
    memory_guard.set_reader(lambda: (total, int(total * (100 - pct) / 100)))


@pytest.fixture(autouse=True)
def _admit_at_80(monkeypatch):
    monkeypatch.setattr(memory_guard, "admit_pct", lambda: 80.0)


@pytest.fixture
def sleeper():
    """A real process that stays alive (the reclaim leaves it behind)."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


def _manager(tmp_path, manager=None):
    return WindowManager(manager, state_path=tmp_path / "window.json", cores=32)


async def _reclaim_leaving(w, sleeper_pid):
    """A targeted holder is reclaimed at 92% by an ender that leaves
    ``sleeper_pid`` alive; returns the grant id."""
    _use(50)
    grant = await w.acquire("targeted", session=None, pid=os.getpid(), label="t1")
    assert grant["granted"]
    _use(92)
    clock = memory_guard.MemoryGuardClock(w, ender=lambda pid: (1, [sleeper_pid]))
    ended = await clock.tick()
    assert [h["grant_id"] for h in ended] == [grant["grant_id"]]
    return grant["grant_id"]


def test_a_reclaim_leftover_is_recorded_in_history_and_status(tmp_path, sleeper):
    w = _manager(tmp_path)

    async def run():
        gid = await _reclaim_leaving(w, sleeper.pid)
        status = w.status()
        assert status["holders"] == []
        assert len(status["leftovers"]) == 1
        view = status["leftovers"][0]
        assert view["grant_id"] == gid and view["pids"] == [sleeper.pid]
        proc = view["processes"][0]
        assert proc["pid"] == sleeper.pid
        assert proc["name"].lower().startswith("python")
        assert "sleep(120)" in proc["cmdline"]
        line = w.history(limit=5)["entries"][0]
        assert line["grant_id"] == gid and line["end"] == "memory"
        assert line["left"] == [sleeper.pid]

    asyncio.run(run())


def test_a_live_leftover_blocks_sweep_and_heavy_but_not_targeted(tmp_path, sleeper):
    w = _manager(tmp_path)

    async def run():
        gid = await _reclaim_leaving(w, sleeper.pid)
        _use(50)
        for cls in ("sweep", "heavy"):
            refused = await w.acquire(cls, session="s2", pid=os.getpid())
            assert refused["granted"] is False and refused["reason"] == "leftover"
            assert str(sleeper.pid) in refused["error"]
            assert "python" in refused["error"].lower()
            assert "sleep(120)" in refused["error"]
            assert f"claunch window leftovers --clear {gid}" in refused["error"]
        targeted = await w.acquire("targeted", session="s2", pid=os.getpid())
        assert targeted["granted"] is True
        w.release(targeted["grant_id"])

    asyncio.run(run())


def test_once_the_leftover_process_ends_new_sweeps_enter(tmp_path, sleeper):
    w = _manager(tmp_path)

    async def run():
        await _reclaim_leaving(w, sleeper.pid)
        _use(50)
        assert (await w.acquire("sweep", session="s2", pid=os.getpid()))["granted"] is False
        sleeper.kill()
        sleeper.wait(timeout=10)
        assert w.leftovers() == []
        sweep = await w.acquire("sweep", session="s2", pid=os.getpid())
        assert sweep["granted"] is True
        w.release(sweep["grant_id"])

    asyncio.run(run())


def _table_with(sleeper_pid, born_value):
    """memory_guard._table with the sleeper's birth time replaced."""
    orig_table = memory_guard._table

    def table():
        kids, born = orig_table()
        born = dict(born)
        born[sleeper_pid] = born_value(born.get(sleeper_pid))
        return kids, born

    return table


def _add_leftover(w, pid, birth, grant_id="g-rec"):
    """Store a leftover record the way the state file would hold it."""
    w._leftovers.append({"grant_id": grant_id, "session": "s1", "cls": "targeted",
                         "at": "t", "pids": [[pid, birth]]})
    w._save()


def test_a_reused_pid_does_not_block(tmp_path, sleeper, monkeypatch):
    # The reclaim recorded the sleeper's own birth time; the process now on
    # that pid has another one, so it is not the leftover and does not block.
    w = _manager(tmp_path)

    async def run():
        await _reclaim_leaving(w, sleeper.pid)
        _use(50)
        monkeypatch.setattr(memory_guard, "_table",
                            _table_with(sleeper.pid, lambda b: (b or 0) + 1))
        assert w.status()["leftovers"] == []
        sweep = await w.acquire("sweep", session="s2", pid=os.getpid())
        assert sweep["granted"] is True
        w.release(sweep["grant_id"])

    asyncio.run(run())


def test_an_unreadable_birth_now_does_not_block(tmp_path, sleeper, monkeypatch):
    # A new record: the birth time was readable at the reclaim and is
    # unreadable now -- unconfirmed is not alive, so it does not block.
    w = _manager(tmp_path)
    orig = memory_guard._table()[1].get(sleeper.pid)
    assert orig is not None
    _add_leftover(w, sleeper.pid, orig)
    _use(50)

    async def run():
        monkeypatch.setattr(memory_guard, "_table", _table_with(sleeper.pid, lambda b: None))
        assert w.status()["leftovers"] == []
        sweep = await w.acquire("sweep", session="s2", pid=os.getpid())
        assert sweep["granted"] is True
        w.release(sweep["grant_id"])

    asyncio.run(run())


def test_a_record_whose_birth_was_unreadable_never_blocks(tmp_path, sleeper, monkeypatch):
    # A new record recorded with birth None (the reclaim could not read it),
    # read as None again now: None == None is still not the same confirmed
    # process, so the record never blocks even though the pid is alive.
    w = _manager(tmp_path)
    assert memory_guard._table()[1].get(sleeper.pid) is not None
    _add_leftover(w, sleeper.pid, None, grant_id="g-none")
    _use(50)
    monkeypatch.setattr(memory_guard, "_table", _table_with(sleeper.pid, lambda b: None))

    async def run():
        assert w.status()["leftovers"] == []
        sweep = await w.acquire("sweep", session="s2", pid=os.getpid())
        assert sweep["granted"] is True
        w.release(sweep["grant_id"])

    asyncio.run(run())


def test_an_unreadable_table_keeps_the_leftovers_blocking(tmp_path, sleeper, monkeypatch):
    # (a) one failed process-table read must not erase the block.
    w = _manager(tmp_path)
    orig = memory_guard._table()[1].get(sleeper.pid)
    orig_table = memory_guard._table

    async def run():
        await _reclaim_leaving(w, sleeper.pid)
        _use(50)

        def broken():
            raise OSError("snapshot failed")

        monkeypatch.setattr(memory_guard, "_table", broken)
        views = w.status()["leftovers"]
        assert [v["pids"] for v in views] == [[sleeper.pid]]
        refused = await w.acquire("sweep", session="s2", pid=os.getpid())
        assert refused["granted"] is False and refused["reason"] == "leftover"
        assert [v["pids"] for v in refused["leftovers"]] == [[sleeper.pid]]
        # The record survived the failed reading.
        monkeypatch.setattr(memory_guard, "_table", orig_table)
        assert [v["pids"] for v in w.status()["leftovers"]] == [[sleeper.pid]]

    asyncio.run(run())
    assert orig is not None


def test_leftovers_persist_across_a_new_manager_and_clear_lets_work_in(tmp_path, sleeper):
    w = _manager(tmp_path)

    async def first():
        return await _reclaim_leaving(w, sleeper.pid)

    gid = asyncio.run(first())
    w2 = _manager(tmp_path)
    assert [v["pids"] for v in w2.status()["leftovers"]] == [[sleeper.pid]]

    async def second():
        _use(50)
        refused = await w2.acquire("sweep", session="s2", pid=os.getpid())
        assert refused["granted"] is False and refused["reason"] == "leftover"
        assert w2.clear_leftover(gid) == 1
        assert w2.status()["leftovers"] == []
        sweep = await w2.acquire("sweep", session="s2", pid=os.getpid())
        assert sweep["granted"] is True
        w2.release(sweep["grant_id"])
        assert w2.clear_leftover(gid) == 0

    asyncio.run(second())
    # The history line keeps the record after the active one is cleared.
    line = next(e for e in w2.history(limit=20)["entries"] if e["grant_id"] == gid)
    assert line["left"] == [sleeper.pid]


def test_the_holder_session_is_told_once_that_its_leftover_blocks(tmp_path, sleeper):
    delivered = []

    class _Session:
        exited = False

        async def deliver(self, text):
            delivered.append(text)
            return True

    class _Manager:
        def get(self, name):
            assert name == "s1"
            return _Session()

    w = _manager(tmp_path, _Manager())

    async def run():
        _use(50)
        grant = await w.acquire("targeted", session="s1", pid=os.getpid(), label="t1")
        _use(92)
        clock = memory_guard.MemoryGuardClock(w, ender=lambda pid: (1, [sleeper.pid]))
        await clock.tick()
        _use(50)
        for _ in range(2):
            refused = await w.acquire("sweep", session="s2", pid=os.getpid())
            assert refused["granted"] is False and refused["reason"] == "leftover"
        assert len(delivered) == 1
        text = delivered[0]
        assert str(sleeper.pid) in text and "sleep(120)" in text
        assert f"claunch window leftovers --clear {grant['grant_id']}" in text

    asyncio.run(run())


def test_clean_result_keeps_the_left_by_command_fields():
    cleaned = clean_result({"outcome": "error", "exit_code": 86,
                            "left_by_command": [11, 12], "ended_by_job": True,
                            "still_alive": [11], "unknown": 1})
    assert cleaned == {"outcome": "error", "exit_code": 86,
                       "left_by_command": [11, 12], "ended_by_job": True,
                       "still_alive": [11]}


def test_status_prints_leftovers_and_does_not_call_the_window_free(monkeypatch, capsys):
    view = {"grant_id": "g1", "cls": "targeted", "session": "s1", "at": "t",
            "pids": [4321], "processes": [
                {"pid": 4321, "name": "MSBuild.exe", "cmdline": "MSBuild.exe /nr:true"}]}

    class _Read:
        def get(self, path):
            assert path == "/api/window"
            return {"holders": [], "queue": [], "caps": {"sweep": 1, "targeted": 3},
                    "advisory_n_now": 4, "max_wait": 1800, "limits": {},
                    "leftovers": [view]}

    monkeypatch.setattr(cli_window, "_client", lambda: _Read())
    assert cli_window._cmd_status(cli_args()) == 0
    out = capsys.readouterr().out
    assert "leftover: g1 targeted:s1" in out and "pid 4321 MSBuild.exe" in out
    assert "MSBuild.exe /nr:true" in out
    assert "\n  free" not in out


def cli_args(**kw):
    import argparse

    base = {"clear": "", "json": False}
    base.update(kw)
    return argparse.Namespace(**base)


def test_leftovers_command_lists_and_clears(monkeypatch, capsys):
    view = {"grant_id": "g1", "cls": "targeted", "session": "s1", "at": "t",
            "pids": [4321], "processes": [
                {"pid": 4321, "name": "MSBuild.exe", "cmdline": "MSBuild.exe /nr:true"}]}
    posted = []

    class _Client:
        def __init__(self, leftovers):
            self.leftovers = leftovers

        def get(self, path):
            return {"leftovers": self.leftovers}

        def post(self, path, body):
            posted.append((path, body))
            self.leftovers = []
            return {"cleared": 1, "leftovers": []}

    client = _Client([view])
    monkeypatch.setattr(cli_window, "_client", lambda: client)
    assert cli_window._cmd_leftovers(cli_args()) == 0
    out = capsys.readouterr().out
    assert "leftover: g1 targeted:s1" in out and "pid 4321 MSBuild.exe" in out
    assert cli_window._cmd_leftovers(cli_args(clear="g1")) == 0
    assert posted == [("/api/window/leftovers/clear", {"grant_id": "g1"})]
    out = capsys.readouterr().out
    assert "cleared 1 leftover record(s)" in out and "none" in out
