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
# line to <root>/builds, touches <root>/started.<pid>, then holds before
# writing its mark into the board -- sleeping argv[2] seconds, or (when
# $CLAUNCH_BT_HOLD names a path) until that file exists, which is how a
# waiter tells its builder it is waiting instead of the builder sleeping a
# guessed 3 s (claunch-cc1j6). $CLAUNCH_BT_WAITER makes this worker touch
# that file from its own wait poll.
WORKER = textwrap.dedent("""
    import os, sys, time
    from pathlib import Path
    import _bd_template as bt
    root = Path(sys.argv[1])
    pause = float(sys.argv[2])
    hold = os.environ.get("CLAUNCH_BT_HOLD")
    waiter = os.environ.get("CLAUNCH_BT_WAITER")
    def build(dest):
        dest.mkdir()
        with open(root / "builds", "a", encoding="utf-8") as f:
            f.write(f"{os.getpid()}\\n")
        (root / f"started.{os.getpid()}").touch()
        if hold:
            deadline = time.monotonic() + 60
            while not Path(hold).exists() and time.monotonic() < deadline:
                time.sleep(0.01)
        else:
            time.sleep(pause)
        (dest / "mark").write_text(str(os.getpid()), encoding="utf-8")
    on_wait = None
    if waiter:
        def on_wait():
            Path(waiter).touch()
    print(bt._obtain(root, build=build, wait=60, on_wait=on_wait), flush=True)
""")


def _worker(root: Path, pause: float, *, hold: str | None = None,
            waiter: str | None = None) -> subprocess.Popen:
    env = {**os.environ}
    if hold:
        env["CLAUNCH_BT_HOLD"] = hold
    if waiter:
        env["CLAUNCH_BT_WAITER"] = waiter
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


def _started(root: Path, seconds: float = 30) -> int:
    """The pid of the worker that has started building under ``root``.

    Read from the ``started.<pid>`` file the build writes, not from
    ``Popen.pid``: on Windows a venv's ``python.exe`` is a launcher that runs
    the base interpreter as its own child, so the process that runs the
    worker -- the one whose pid lands in ``builds``, ``mark`` and the lock's
    owner record -- is not the process ``Popen`` started (measured: Popen pid
    66124, worker ``os.getpid()`` 86316). On POSIX the two are the same."""
    found: list[int] = []

    def seen() -> bool:
        found[:] = [int(p.name.split(".", 1)[1])
                    for p in root.glob("started.*")]
        return bool(found)

    _wait_for(seen, seconds)
    assert len(found) == 1, found
    return found[0]


def _kill(proc: subprocess.Popen, pid: int) -> None:
    """Kill the worker ``proc`` runs as ``pid`` (see ``_started``) and wait
    until the lock's liveness check reads it as gone."""
    proc.kill()  # SIGKILL on POSIX, TerminateProcess on Windows
    proc.wait(timeout=10)
    if pid != proc.pid:  # the launcher's child: kill it too
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    _wait_for(lambda: not bt._owner_alive({"pid": pid}), 10)


def _builds(root: Path) -> list[str]:
    f = root / "builds"
    return f.read_text(encoding="utf-8").split() if f.exists() else []


def test_two_concurrent_workers_build_once(tmp_path):
    """Two workers start together; one build serves both.

    Whichever takes the lock holds its build until the other says it is
    waiting (``on_wait`` runs once per poll), so the wait is a condition,
    not a guessed 1.5 s. What the test pins -- one build, both handed the
    same board, no staging left behind -- is unchanged (claunch-cc1j6).
    """
    hold = tmp_path / "waiter"
    procs = [_worker(tmp_path, 0, hold=str(hold), waiter=str(hold))
             for _ in range(2)]
    outs = [p.communicate(timeout=60) for p in procs]
    for p, (out, err) in zip(procs, outs):
        assert p.returncode == 0, err
        assert Path(out.strip()) == tmp_path / bt.NAME
    assert hold.exists(), "neither worker reached the wait"
    builds = _builds(tmp_path)
    assert len(builds) == 1
    assert (tmp_path / bt.NAME / "mark").read_text(encoding="utf-8") \
        == builds[0]
    assert not (tmp_path / f"{bt.NAME}.build").exists()


def test_a_killed_builder_is_reclaimed_within_seconds(tmp_path):
    owner = _worker(tmp_path, 120)
    owner_pid = _started(tmp_path)
    _kill(owner, owner_pid)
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
    builds = _builds(tmp_path)
    assert len(builds) == 2 and builds[0] == str(owner_pid), builds
    assert builds[1] != builds[0]  # the second worker built it again
    board = Path(out.strip())
    assert board == tmp_path / bt.NAME
    assert (board / "mark").read_text(encoding="utf-8") == builds[1]
    assert not (tmp_path / f"{bt.NAME}.build").exists()
    assert (tmp_path / f"{bt.NAME}.lock").is_dir()  # now the second's


def test_a_live_builder_is_waited_for(tmp_path):
    """The second worker arrives while the builder holds the lock and gets
    that builder's board instead of building again.

    The builder holds until the waiter says it is waiting (``on_wait`` runs
    once per poll) rather than sleeping a guessed 3 s; what the test pins --
    a live builder is waited for, not raced -- is unchanged (claunch-cc1j6).
    """
    waiter = tmp_path / "waiter"
    owner = _worker(tmp_path, 0, hold=str(waiter))
    try:
        owner_pid = _started(tmp_path)
        second = _worker(tmp_path, 0, waiter=str(waiter))
        out, err = second.communicate(timeout=60)
        assert second.returncode == 0, err
        assert waiter.exists(), "the second worker never reached the wait"
        assert _builds(tmp_path) == [str(owner_pid)]
        assert (tmp_path / bt.NAME / "mark").read_text(encoding="utf-8") \
            == str(owner_pid)
    finally:
        waiter.touch()
        owner.kill()
        owner.wait(timeout=10)


def test_the_rename_waits_out_a_file_held_open_under_the_build(tmp_path):
    # Windows refuses to rename a directory while a file under it is open
    # (WinError 32, sweep e68b502d); POSIX renames at once. Either way the
    # board must land once the holder lets go.
    import threading
    staging = tmp_path / f"{bt.NAME}.build"
    staging.mkdir()
    held = open(staging / "held", "w", encoding="utf-8")
    threading.Timer(1.0, held.close).start()
    bt._publish(staging, tmp_path / bt.NAME, seconds=30)
    assert (tmp_path / bt.NAME / "held").is_file()
    assert not staging.exists()


def test_a_rename_refused_past_the_deadline_fails_the_waiters(tmp_path):
    if sys.platform != "win32":
        pytest.skip("only Windows refuses the rename of a held directory")
    staging = tmp_path / f"{bt.NAME}.build"
    staging.mkdir()
    with open(staging / "held", "w", encoding="utf-8"):
        with pytest.raises(PermissionError):
            bt._publish(staging, tmp_path / bt.NAME, seconds=1)
    assert "refused" in (tmp_path / f"{bt.NAME}.failed").read_text(
        encoding="utf-8")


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


# --------------------------------------------------------------------------- #
# Where the boards live (claunch-jkpmf)
# --------------------------------------------------------------------------- #
class _Vfs:
    def __init__(self, free: int):
        self.f_bavail, self.f_frsize = free, 1


@pytest.fixture
def shm(tmp_path, monkeypatch):
    """A stand-in for /dev/shm with plenty of room.

    ``raising=False`` is load-bearing: Windows' frozen ``os`` module has no
    ``statvfs`` at all (measured: ``AttributeError: <module 'os' (frozen)>
    has no attribute 'statvfs'``), and ``shm_usable`` reaches it through
    ``os.statvfs``. A strict ``setattr`` therefore dies in the fixture on
    every test that asks for this directory, which is what the 2026-12-08
    sweep saw as 16 errors (claunch-9rjap.1). Injecting with ``raising=False``
    keeps the platform parameterisation below meaningful on every host -- the
    tests pass an explicit ``platform`` argument, so Windows is a value under
    test here, not a host that cannot run it.
    """
    d = tmp_path / "shm"
    d.mkdir()
    monkeypatch.setattr(bt.os, "statvfs", lambda p: _Vfs(8 << 30), raising=False)
    return d


@pytest.mark.parametrize("platform", ["win32", "darwin", "cygwin", "msys"])
def test_off_linux_the_boards_stay_where_they_were(platform, shm):
    assert bt.shm_usable(platform, {}, shm) == f"platform {platform}"


def test_linux_with_a_writable_roomy_shm_uses_it(shm):
    assert bt.shm_usable("linux", {}, shm) is None


@pytest.mark.parametrize("value", ["0", "false", "no", "off", " OFF "])
def test_the_variable_turns_it_off(value, shm):
    assert bt.shm_usable("linux", {bt.SHM_ENV: value}, shm) is not None


def test_the_variable_set_to_one_leaves_it_on(shm):
    assert bt.shm_usable("linux", {bt.SHM_ENV: "1"}, shm) is None


def test_no_shm_directory_falls_back(tmp_path):
    assert "not a directory" in bt.shm_usable("linux", {}, tmp_path / "none")


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0,
                    reason="needs POSIX permissions and a non-root user")
def test_a_read_only_shm_falls_back(shm):
    shm.chmod(0o500)
    try:
        assert "not writable" in bt.shm_usable("linux", {}, shm)
    finally:
        shm.chmod(0o700)


def test_a_full_shm_falls_back(shm, monkeypatch):
    monkeypatch.setattr(bt.os, "statvfs", lambda p: _Vfs(bt.SHM_MIN_FREE - 1),
                        raising=False)
    assert "bytes free" in bt.shm_usable("linux", {}, shm)


def test_off_shm_board_dir_is_the_old_path(tmp_path_factory, tmp_path,
                                           monkeypatch):
    """Off Linux the path a caller gets is the one it used before."""
    monkeypatch.setattr(bt, "_shm_reason", lambda: "platform win32")
    assert bt.board_dir(tmp_path_factory, "x", fallback=tmp_path / "b") == \
        tmp_path / "b"
    made = bt.board_dir(tmp_path_factory, "bdboard")
    assert made.parent == tmp_path_factory.getbasetemp()
    assert made.name.startswith("bdboard")
    assert bt.board_root(tmp_path_factory) == bt._root(tmp_path_factory)


def test_workers_of_one_run_share_one_directory(shm, tmp_path):
    root = tmp_path / "basetemp"
    root.mkdir()
    a, b = bt.run_dir(root, shm), bt.run_dir(root, shm)
    assert a == b and a.parent == shm and a.name.startswith(bt.SHM_PREFIX)
    owner = json.loads((a / "owner").read_text(encoding="utf-8"))
    assert owner["pid"] == bt._owner_pid()
    assert [p.name for p in shm.iterdir()] == [a.name]  # no staging left
    other = tmp_path / "basetemp2"
    other.mkdir()
    assert bt.run_dir(other, shm) != a


def test_a_dead_runs_directory_is_reclaimed_and_a_live_one_kept(shm):
    dead = shm / f"{bt.SHM_PREFIX}x-dead"
    live = shm / f"{bt.SHM_PREFIX}x-live"
    unknown = shm / f"{bt.SHM_PREFIX}x-unknown"
    stranger = shm / "not-ours"
    for d in (dead, live, unknown, stranger):
        (d / "board").mkdir(parents=True)
    (dead / "owner").write_text(json.dumps({"pid": 2 ** 22 + 4321,
                                            "start": "7"}), encoding="utf-8")
    (live / "owner").write_text(json.dumps(
        {"pid": os.getpid(), "start": bt._proc_start(os.getpid())}),
        encoding="utf-8")
    (stranger / "owner").write_text(json.dumps({"pid": 2 ** 22 + 4321}),
                                    encoding="utf-8")
    assert bt.reclaim_stale(shm, "linux") == [dead]
    assert not dead.exists()
    assert live.is_dir() and unknown.is_dir() and stranger.is_dir()


def test_a_killed_pytests_directory_is_reclaimed(shm, tmp_path):
    """The owner record names a real process that then dies."""
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        d = shm / f"{bt.SHM_PREFIX}x-killed"
        d.mkdir()
        (d / "owner").write_text(json.dumps(
            {"pid": p.pid, "start": bt._proc_start(p.pid)}), encoding="utf-8")
        assert bt.reclaim_stale(shm, "linux") == []
    finally:
        p.kill()
        p.wait(timeout=30)
    _wait_for(lambda: not bt._owner_alive({"pid": p.pid}), 10)
    assert bt.reclaim_stale(shm, "linux") == [d]


def test_release_removes_only_what_is_under_a_run_directory(shm, tmp_path):
    run = shm / f"{bt.SHM_PREFIX}x-run"
    board = run / "board-1"
    board.mkdir(parents=True)
    outside = tmp_path / "board"
    outside.mkdir()
    bt.release(outside, shm)
    bt.release(run, shm)          # the run's own directory is finish_run's
    bt.release(shm, shm)
    assert outside.is_dir() and run.is_dir()
    bt.release(board, shm)
    assert not board.exists() and run.is_dir()


def test_finish_run_removes_the_runs_directory(shm, tmp_path):
    root = tmp_path / "basetemp"
    root.mkdir()
    d = bt.run_dir(root, shm)
    (d / "board").mkdir()
    bt.finish_run(root, shm, "linux")
    assert not d.exists()
    bt.finish_run(root, shm, "linux")  # nothing left: no error


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_off_linux_finish_and_reclaim_do_nothing_without_getuid(
        platform, shm, tmp_path, monkeypatch):
    """Windows has no os.getuid; a pytest there outside a session
    (CLAUNCH_SESSION unset) must finish without touching /dev/shm logic."""
    monkeypatch.delattr(bt.os, "getuid", raising=False)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    dead = shm / f"{bt.SHM_PREFIX}x-dead"
    dead.mkdir()
    (dead / "owner").write_text(json.dumps({"pid": 2 ** 22 + 4321,
                                            "start": "7"}), encoding="utf-8")
    root = tmp_path / "basetemp"
    root.mkdir()
    bt.finish_run(root, shm, platform)
    assert bt.reclaim_stale(shm, platform) == []
    assert dead.is_dir()


def test_a_run_name_without_getuid_or_session_still_forms(tmp_path,
                                                          monkeypatch):
    monkeypatch.delattr(bt.os, "getuid", raising=False)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.setenv("USERNAME", "alice")
    name = bt._run_name(tmp_path)
    assert name.startswith(f"{bt.SHM_PREFIX}user-alice-")


def test_reclaim_runs_on_linux_even_when_the_boards_stay_off_shm(
        shm, monkeypatch):
    """CLAUNCH_TEST_BD_SHM=0 moves this run's boards back, but a killed
    earlier run's directory is still cleared."""
    monkeypatch.setenv(bt.SHM_ENV, "0")
    dead = shm / f"{bt.SHM_PREFIX}x-dead"
    dead.mkdir()
    (dead / "owner").write_text(json.dumps({"pid": 2 ** 22 + 4321,
                                            "start": "7"}), encoding="utf-8")
    assert bt.reclaim_stale(shm, "linux") == [dead]


def test_windows_session_hooks_run_without_getuid(tmp_path, monkeypatch):
    """The conftest hooks' own calls -- reclaim_stale() at sessionstart and
    _finish_bd_boards(config) at sessionfinish, with their default
    arguments -- on a platform that reports win32 and has no os.getuid,
    outside a session."""
    import conftest
    monkeypatch.setattr(bt.sys, "platform", "win32")
    monkeypatch.delattr(bt.os, "getuid", raising=False)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    root = tmp_path / "basetemp"
    root.mkdir()

    class _Factory:
        _basetemp = root

    class _Config:
        _tmp_path_factory = _Factory()

    assert bt.reclaim_stale() == []
    conftest._finish_bd_boards(_Config())
    assert root.is_dir()
