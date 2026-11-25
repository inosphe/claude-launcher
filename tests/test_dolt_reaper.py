"""The test dolt-server reaper outlives the pytest that started it (claunch-7qowo).

Every test here uses a stand-in for ``dolt sql-server``: a sleeping Python
whose argv carries ``sql-server --config <shared>/dolt-server-config.yaml``,
the shape :func:`_dolt_reaper.is_server_of` matches. It is started the way
``bd`` starts the real one -- through a short-lived parent, so it ends up
reparented away from the process that asked for it and no descendant sweep
of that process reaches it.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import _dolt_reaper
from _dolt_reaper import ServerReaper

pytestmark = pytest.mark.skipif(
    not Path("/proc").is_dir() or not hasattr(os, "fork"),
    reason="the reaper finds servers through /proc and detaches with fork")

HERE = Path(__file__).resolve().parent


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            state = fh.read().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


def _wait_gone(pid: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return not _alive(pid)


#: Starts the stand-in through a parent that exits at once, as bd does, and
#: prints the stand-in's pid.
LAUNCH = textwrap.dedent("""
    import subprocess, sys
    cfg = sys.argv[1]
    p = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(600)",
         "sql-server", "--config", cfg],
        start_new_session=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(p.pid, flush=True)
""")


def _start_server(shared: Path) -> int:
    out = subprocess.run(
        [sys.executable, "-c", LAUNCH, str(shared / _dolt_reaper.CONFIG_NAME)],
        capture_output=True, text=True, timeout=30, check=True).stdout
    pid = int(out.strip())
    deadline = time.monotonic() + 10
    while not _dolt_reaper.is_server_of(_dolt_reaper._argv(pid), shared):
        assert time.monotonic() < deadline, f"stand-in {pid} never showed its argv"
        time.sleep(0.05)
    return pid


@pytest.fixture
def stand_ins():
    """Every stand-in a test started is killed at the end, whatever happened."""
    pids: list[int] = []
    yield pids
    for pid in pids:
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)


def _shared(tmp_path: Path, name: str) -> Path:
    d = tmp_path / name / ".beads" / "shared-server"
    d.mkdir(parents=True)
    return d


def test_the_match_needs_both_sql_server_and_this_config(tmp_path):
    shared = _shared(tmp_path, "a")
    cfg = str(shared / _dolt_reaper.CONFIG_NAME)
    assert _dolt_reaper.is_server_of(["dolt", "sql-server", "--config", cfg],
                                     shared)
    assert _dolt_reaper.is_server_of(["dolt", "sql-server", f"--config={cfg}"],
                                     shared)
    # Another config, or the same path on something that is not a server.
    assert not _dolt_reaper.is_server_of(
        ["dolt", "sql-server", "--config", cfg + ".other"], shared)
    assert not _dolt_reaper.is_server_of(["cat", cfg], shared)


def test_close_kills_this_configs_server_and_only_it(tmp_path, stand_ins):
    mine, other = _shared(tmp_path, "mine"), _shared(tmp_path, "other")
    reaper = ServerReaper(mine).start()
    pid = _start_server(mine)
    foreign = _start_server(other)
    stand_ins += [pid, foreign]

    assert reaper.close() == [pid]
    assert _wait_gone(pid)
    assert _alive(foreign), "a server on another config was killed"


def test_a_server_restarted_mid_test_is_found_without_the_pid_file(
        tmp_path, stand_ins):
    """bd can restart the server and rewrite the pid file; argv still matches."""
    shared = _shared(tmp_path, "s")
    reaper = ServerReaper(shared).start()
    first, second = _start_server(shared), _start_server(shared)
    stand_ins += [first, second]
    (shared / _dolt_reaper.PID_NAME).write_text(f"{second}\n")

    assert sorted(reaper.close()) == sorted([first, second])
    assert _wait_gone(first) and _wait_gone(second)


#: The pytest stand-in: arms a reaper, starts a server, says both pids, and
#: waits to be killed -- so no teardown of its own ever runs.
OWNER = textwrap.dedent("""
    import subprocess, sys, time
    sys.path.insert(0, sys.argv[1])
    from pathlib import Path
    from _dolt_reaper import ServerReaper
    shared = Path(sys.argv[2])
    reaper = ServerReaper(shared).start()
    out = subprocess.run([sys.executable, "-c", sys.argv[3],
                          str(shared / "dolt-server-config.yaml")],
                         capture_output=True, text=True, check=True).stdout
    print(out.strip(), flush=True)
    time.sleep(600)
""")


def _owner(shared: Path) -> tuple[subprocess.Popen, int]:
    owner = subprocess.Popen(
        [sys.executable, "-c", OWNER, str(HERE), str(shared), LAUNCH],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    server = int(owner.stdout.readline().strip())
    return owner, server


def test_the_server_dies_when_its_pytest_is_sigkilled(tmp_path, stand_ins):
    """The case that left 17 servers behind: no teardown runs at all."""
    shared = _shared(tmp_path, "killed")
    owner, server = _owner(shared)
    stand_ins.append(server)
    assert _alive(server)

    owner.kill()
    owner.wait(timeout=10)
    assert _wait_gone(server), (
        f"server {server} outlived the SIGKILLed process that started it")


def test_the_watcher_survives_a_window_cancels_descendant_sweep(
        tmp_path, stand_ins):
    """A cancelled window ends the runner's descendants first, then the runner.

    A watcher still parented under pytest would be in that sweep and die
    before it could read EOF; detached, it is not in the tree.
    """
    from claude_launcher.daemon import window_verdict

    shared = _shared(tmp_path, "swept")
    owner, server = _owner(shared)
    stand_ins.append(server)

    window_verdict.end_descendants(owner.pid, grace=2.0)
    assert _alive(server), "the stand-in was in the sweep: the test proves nothing"
    owner.kill()
    owner.wait(timeout=10)
    assert _wait_gone(server), (
        f"server {server} outlived a descendant sweep plus SIGKILL")
