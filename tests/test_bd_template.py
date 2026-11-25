"""The shared bd board's build lock (``tests/_bd_template.py``): one build
for concurrent workers, and a dead builder's lock reclaimed (claunch-4clj6).

The workers here are separate Python processes that call ``_obtain`` with
a stand-in build: these tests are about the lock, and a real ``bd init``
would add 20 to 50 s without exercising anything more of it.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import _bd_template as bt

TESTS = Path(__file__).resolve().parent

# A worker: obtains the board under argv[1] with a build that appends one
# line to <root>/builds, touches <root>/started.<pid>, then sleeps argv[2]
# seconds before writing its mark into the board.
WORKER = textwrap.dedent("""
    import os, sys, time
    from pathlib import Path
    import _bd_template as bt
    root = Path(sys.argv[1])
    pause = float(sys.argv[2])
    def build(dest):
        dest.mkdir()
        with open(root / "builds", "a", encoding="utf-8") as f:
            f.write(f"{os.getpid()}\\n")
        (root / f"started.{os.getpid()}").touch()
        time.sleep(pause)
        (dest / "mark").write_text(str(os.getpid()), encoding="utf-8")
    print(bt._obtain(root, build=build, wait=60), flush=True)
""")


def _worker(root: Path, pause: float) -> subprocess.Popen:
    env = {**os.environ}
    env["PYTHONPATH"] = os.pathsep.join(
        [str(TESTS)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    return subprocess.Popen([sys.executable, "-c", WORKER, str(root),
                             str(pause)], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)


def _wait_for(cond, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not cond():
        if time.monotonic() > deadline:
            pytest.fail(f"condition not met within {seconds} s")
        time.sleep(0.05)


def _builds(root: Path) -> list[str]:
    f = root / "builds"
    return f.read_text(encoding="utf-8").split() if f.exists() else []


def test_two_concurrent_workers_build_once(tmp_path):
    procs = [_worker(tmp_path, 1.5) for _ in range(2)]
    outs = [p.communicate(timeout=60) for p in procs]
    for p, (out, err) in zip(procs, outs):
        assert p.returncode == 0, err
        assert Path(out.strip()) == tmp_path / bt.NAME
    builds = _builds(tmp_path)
    assert len(builds) == 1
    assert (tmp_path / bt.NAME / "mark").read_text(encoding="utf-8") \
        == builds[0]
    assert not (tmp_path / f"{bt.NAME}.build").exists()


def test_a_killed_builder_is_reclaimed_within_seconds(tmp_path):
    owner = _worker(tmp_path, 120)
    _wait_for(lambda: (tmp_path / f"started.{owner.pid}").exists(), 30)
    owner.kill()  # SIGKILL on POSIX, TerminateProcess on Windows
    owner.wait(timeout=10)
    # The dead builder left its lock and a half-made build behind.
    assert (tmp_path / f"{bt.NAME}.lock").is_dir()
    assert (tmp_path / f"{bt.NAME}.build").is_dir()
    assert not (tmp_path / bt.NAME).exists()

    t0 = time.monotonic()
    second = _worker(tmp_path, 0)
    out, err = second.communicate(timeout=60)
    took = time.monotonic() - t0
    assert second.returncode == 0, err
    assert took < 15, took  # WAIT_SECONDS is 600
    assert _builds(tmp_path) == [str(owner.pid), str(second.pid)]
    board = Path(out.strip())
    assert board == tmp_path / bt.NAME
    assert (board / "mark").read_text(encoding="utf-8") == str(second.pid)
    assert not (tmp_path / f"{bt.NAME}.build").exists()
    assert (tmp_path / f"{bt.NAME}.lock").is_dir()  # now the second's


def test_a_live_builder_is_waited_for(tmp_path):
    owner = _worker(tmp_path, 3)
    try:
        _wait_for(lambda: (tmp_path / f"started.{owner.pid}").exists(), 30)
        second = _worker(tmp_path, 0)
        out, err = second.communicate(timeout=60)
        assert second.returncode == 0, err
        assert _builds(tmp_path) == [str(owner.pid)]
        assert (tmp_path / bt.NAME / "mark").read_text(encoding="utf-8") \
            == str(owner.pid)
    finally:
        owner.kill()
        owner.wait(timeout=10)


def test_a_failed_build_fails_the_waiters(tmp_path):
    (tmp_path / f"{bt.NAME}.failed").write_text("bd init exited 1",
                                               encoding="utf-8")
    with pytest.raises(RuntimeError, match="bd init exited 1"):
        bt._obtain(tmp_path, build=lambda dest: pytest.fail("built"))


def test_owner_liveness():
    me = {"pid": os.getpid(), "start": bt._proc_start(os.getpid())}
    assert bt._owner_alive(me)
    assert bt._owner_alive({"pid": os.getpid(), "start": None})
    assert not bt._owner_alive({})
    assert not bt._owner_alive({"pid": "x"})
    # A finished owner, named by its pid and start time while it ran. The
    # start time pins the identity: should the pid be reused by the time we
    # ask, the new process has another start time and still reads as gone
    # (claunch-2gb5o). Without a start time on this system only the pid
    # can be asked, and that is what we ask.
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        start = None
        if me["start"] is not None:
            _wait_for(lambda: bt._proc_start(p.pid) is not None, 10)
            start = bt._proc_start(p.pid)
        assert bt._owner_alive({"pid": p.pid, "start": start})
    finally:
        p.kill()
        p.wait(timeout=30)
    assert not bt._owner_alive({"pid": p.pid, "start": start})


@pytest.mark.skipif(bt._proc_start(os.getpid()) is None,
                    reason="this system records no process start time")
def test_a_reused_pid_is_not_the_owner():
    me = {"pid": os.getpid(), "start": "1"}
    assert bt._proc_start(os.getpid()) != "1"
    assert not bt._owner_alive(me)


def test_a_waiter_does_not_take_a_lock_reclaimed_by_another(tmp_path):
    """Two waiters read the same dead owner; the first reclaims and takes
    the lock. The second's reclaim must not move the new owner's lock."""
    dead = {"pid": 2 ** 22 + 12345, "start": "7"}  # beyond pid_max
    lock = tmp_path / f"{bt.NAME}.lock"
    lock.mkdir()
    (lock / "owner").write_text(json.dumps(dead), encoding="utf-8")
    assert bt._reclaim_if_dead(tmp_path)
    assert bt._take_lock(tmp_path)
    # The second waiter's rename target, from the dead owner it read.
    tomb = tmp_path / f"{bt.NAME}.dead-{dead['pid']}-{dead['start']}"
    assert tomb.is_dir()
    with pytest.raises(OSError):
        lock.rename(tomb)
    owner = json.loads((lock / "owner").read_text(encoding="utf-8"))
    assert owner["pid"] == os.getpid()
    assert not bt._reclaim_if_dead(tmp_path)  # a live owner stays
