"""Orphaned ``dolt sql-server`` / ``bd db-proxy-child`` processes (claunch-ox16a).

The classification tests hand :func:`dolt_orphans.scan` a fake ``/proc`` tree,
so no real process is read or signalled. The termination tests start
stand-ins: a sleeping Python whose argv[0] is ``dolt`` (``Popen``'s
``executable`` keeps the interpreter while argv[0] says ``dolt``), started in
its own session the way bd starts the real server, and killed at teardown
whatever happened.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from claude_launcher import beads_service, dolt_orphans

HZ = dolt_orphans._ticks()
UID = os.getuid() if hasattr(os, "getuid") else 0
UPTIME = 100_000.0


# --------------------------------------------------------------------------- #
# a fake /proc
# --------------------------------------------------------------------------- #

def _proc(tmp_path: Path) -> Path:
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "uptime").write_text(f"{UPTIME:.2f} 1.00\n")
    return proc


def _add(proc: Path, pid: int, argv, *, age: float = 2 * dolt_orphans.MIN_AGE,
         uid: int = UID, cwd: str = None, session: str = "",
         state: str = "S") -> None:
    d = proc / str(pid)
    d.mkdir()
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    start = int((UPTIME - age) * HZ)
    rest = [state] + ["0"] * 18 + [str(start)] + ["0"] * 10
    (d / "stat").write_text(f"{pid} (x) " + " ".join(rest) + "\n")
    (d / "status").write_text(f"Name:\tx\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
    env = b"PATH=/bin\0" + (f"CLAUNCH_SESSION={session}\0".encode() if session else b"")
    (d / "environ").write_bytes(env)
    if cwd is not None:
        try:
            os.symlink(cwd, d / "cwd")
        except OSError:  # Windows without the symlink privilege (WinError 1314)
            pytest.skip("symlink privilege unavailable")


def _shared(tmp_path: Path, pid=None) -> Path:
    shared = tmp_path / "home" / ".beads" / "shared-server"
    shared.mkdir(parents=True)
    (shared / dolt_orphans.CONFIG_NAME).write_text("listener:\n  port: 1\n")
    if pid is not None:
        (shared / dolt_orphans.PID_NAME).write_text(f"{pid}\n")
    return shared


def _server(cfg) -> list:
    return ["/home/u/.local/bin/dolt", "sql-server", "--config", str(cfg)]


def _kinds(found):
    return {o.pid: o.kind for o in found}


# --------------------------------------------------------------------------- #
# duplicate
# --------------------------------------------------------------------------- #

def test_a_second_server_on_the_shared_config_is_a_duplicate(tmp_path):
    proc = _proc(tmp_path)
    shared = _shared(tmp_path, pid=100)
    cfg = shared / dolt_orphans.CONFIG_NAME
    _add(proc, 100, _server(cfg))
    _add(proc, 200, _server(cfg), session="s7073-g")
    found = dolt_orphans.scan(shared, proc_root=proc)
    assert _kinds(found) == {200: dolt_orphans.DUPLICATE}, (
        "the pid file's own server must never be listed, the other one must")
    assert found[0].session == "s7073-g"


def test_the_config_equals_form_is_read_too(tmp_path):
    proc = _proc(tmp_path)
    shared = _shared(tmp_path, pid=100)
    cfg = shared / dolt_orphans.CONFIG_NAME
    _add(proc, 100, _server(cfg))
    _add(proc, 200, ["dolt", "sql-server", f"--config={cfg}"])
    assert _kinds(dolt_orphans.scan(shared, proc_root=proc)) == {
        200: dolt_orphans.DUPLICATE}


@pytest.mark.parametrize("pidfile", ["none", "dead", "not-a-server"])
def test_without_a_live_canonical_server_nothing_is_a_duplicate(tmp_path, pidfile):
    """Which of two servers is the board's cannot be told; neither is listed."""
    proc = _proc(tmp_path)
    shared = _shared(tmp_path, pid=None if pidfile == "none" else 100)
    cfg = shared / dolt_orphans.CONFIG_NAME
    if pidfile == "not-a-server":
        _add(proc, 100, ["/usr/bin/python3", "-c", "pass"])
    _add(proc, 200, _server(cfg))
    _add(proc, 300, _server(cfg))
    assert dolt_orphans.scan(shared, proc_root=proc) == []


def test_a_young_duplicate_is_left_alone(tmp_path):
    proc = _proc(tmp_path)
    shared = _shared(tmp_path, pid=100)
    cfg = shared / dolt_orphans.CONFIG_NAME
    _add(proc, 100, _server(cfg))
    _add(proc, 200, _server(cfg), age=dolt_orphans.MIN_AGE - 60)
    assert dolt_orphans.scan(shared, proc_root=proc) == []
    assert _kinds(dolt_orphans.scan(shared, proc_root=proc, min_age=0)) == {
        200: dolt_orphans.DUPLICATE}


def test_another_users_process_is_not_listed(tmp_path):
    proc = _proc(tmp_path)
    shared = _shared(tmp_path, pid=100)
    cfg = shared / dolt_orphans.CONFIG_NAME
    _add(proc, 100, _server(cfg))
    _add(proc, 200, _server(cfg), uid=UID + 1)
    # Name the owner: without os.getuid (Windows) scan() has no default uid
    # and would not filter on the owner at all.
    assert dolt_orphans.scan(shared, proc_root=proc, uid=UID) == []


def test_a_zombie_is_not_listed(tmp_path):
    proc = _proc(tmp_path)
    shared = _shared(tmp_path, pid=100)
    cfg = shared / dolt_orphans.CONFIG_NAME
    _add(proc, 100, _server(cfg))
    _add(proc, 200, _server(cfg), state="Z")
    assert dolt_orphans.scan(shared, proc_root=proc) == []


# --------------------------------------------------------------------------- #
# config_gone / cwd_gone
# --------------------------------------------------------------------------- #

def test_a_server_whose_config_was_deleted_is_config_gone(tmp_path):
    proc = _proc(tmp_path)
    shared = _shared(tmp_path)
    kept = tmp_path / "kept" / dolt_orphans.CONFIG_NAME
    kept.parent.mkdir()
    kept.write_text("x")
    _add(proc, 200, _server(tmp_path / "scratch" / "probe" / dolt_orphans.CONFIG_NAME))
    _add(proc, 201, _server(kept))
    assert _kinds(dolt_orphans.scan(shared, proc_root=proc)) == {
        200: dolt_orphans.CONFIG_GONE}


def test_a_proxy_child_whose_root_was_deleted_is_config_gone(tmp_path):
    proc = _proc(tmp_path)
    shared = _shared(tmp_path)
    live = tmp_path / "live-root"
    live.mkdir()
    _add(proc, 300, ["/home/u/.local/bin/bd", "db-proxy-child", "--root",
                     str(tmp_path / "gone-root"), "--port", "0"])
    _add(proc, 301, ["/home/u/.local/bin/bd", "db-proxy-child", "--root",
                     str(live), "--port", "0"])
    _add(proc, 302, ["/home/u/.local/bin/bd", "list", "--root",
                     str(tmp_path / "gone-root")])
    assert _kinds(dolt_orphans.scan(shared, proc_root=proc)) == {
        300: dolt_orphans.CONFIG_GONE}


def test_a_configless_server_in_a_deleted_directory_is_cwd_gone(tmp_path):
    proc = _proc(tmp_path)
    shared = _shared(tmp_path)
    _add(proc, 400, ["dolt", "sql-server", "--host", "127.0.0.1", "--port", "47641"],
         cwd=str(tmp_path / "gkq4y" / "dolt") + " (deleted)")
    _add(proc, 401, ["dolt", "sql-server", "-H", "127.0.0.1", "-P", "48575"],
         cwd=str(tmp_path))
    assert _kinds(dolt_orphans.scan(shared, proc_root=proc)) == {
        400: dolt_orphans.CWD_GONE}


def test_other_programs_are_never_listed(tmp_path):
    proc = _proc(tmp_path)
    shared = _shared(tmp_path, pid=100)
    cfg = shared / dolt_orphans.CONFIG_NAME
    _add(proc, 100, _server(cfg))
    _add(proc, 500, ["/usr/bin/grep", "sql-server", "--config", str(cfg)])
    _add(proc, 501, ["vim", "sql-server", "--config", "/nowhere/x.yaml"])
    assert dolt_orphans.scan(shared, proc_root=proc) == []


def test_no_proc_finds_nothing(tmp_path):
    assert dolt_orphans.scan(_shared(tmp_path), proc_root=tmp_path / "nope") == []


# --------------------------------------------------------------------------- #
# terminate, on real stand-ins
# --------------------------------------------------------------------------- #

needs_proc = pytest.mark.skipif(
    not Path("/proc").is_dir() or not hasattr(os, "fork"),
    reason="stand-ins are found through /proc")

LAUNCH = (
    "import subprocess, sys\n"
    "p = subprocess.Popen(['dolt', '-c', 'import time; time.sleep(600)',\n"
    "                      'sql-server', '--config', sys.argv[1]],\n"
    "                     executable=sys.executable, start_new_session=True,\n"
    "                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\n"
    "                     stderr=subprocess.DEVNULL)\n"
    "print(p.pid, flush=True)\n"
)


def _alive(pid: int) -> bool:
    return dolt_orphans._start(Path("/proc"), pid) is not None


def _gone(pid: int, within: float = 10.0) -> bool:
    """The process ended. A signalled process stays in /proc as a zombie
    until its (adoptive) parent reaps it, which under a loaded machine takes
    a moment; a zombie has no argv."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not _alive(pid) or not dolt_orphans._argv(Path("/proc"), pid):
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def stand_ins():
    pids: list = []
    yield pids
    for pid in pids:
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)


def _start_stand_in(cfg: Path, pids: list) -> int:
    out = subprocess.run([sys.executable, "-c", LAUNCH, str(cfg)],
                         capture_output=True, text=True, timeout=30,
                         check=True).stdout
    pid = int(out.strip())
    pids.append(pid)
    deadline = time.monotonic() + 10
    while str(cfg) not in dolt_orphans._argv(Path("/proc"), pid):
        assert time.monotonic() < deadline, f"stand-in {pid} never showed its argv"
        time.sleep(0.05)
    return pid


@needs_proc
def test_terminate_ends_a_config_gone_stand_in(tmp_path, stand_ins):
    shared = _shared(tmp_path)
    gone = tmp_path / "deleted-scratch" / dolt_orphans.CONFIG_NAME
    pid = _start_stand_in(gone, stand_ins)
    found = [o for o in dolt_orphans.scan(shared, min_age=0) if o.pid == pid]
    assert [o.kind for o in found] == [dolt_orphans.CONFIG_GONE]
    assert dolt_orphans.terminate(found, grace=10) == [pid]
    assert _gone(pid)


def test_terminate_skips_a_pid_that_is_another_process_now(tmp_path):
    proc = _proc(tmp_path)
    _add(proc, 200, _server("/x/cfg.yaml"))
    stale = dolt_orphans.Orphan(pid=200, kind=dolt_orphans.CONFIG_GONE, age=1e5,
                                start=1, argv=tuple(_server("/x/cfg.yaml")))
    sent = []
    assert dolt_orphans.terminate([stale], proc_root=proc,
                                  kill=lambda p, s: sent.append((p, s))) == []
    assert sent == [], "a reused pid was signalled"


@needs_proc
def test_the_service_sweep_ends_only_the_duplicate(tmp_path, monkeypatch, stand_ins):
    shared = _shared(tmp_path)
    monkeypatch.setattr(beads_service, "shared_dir", lambda: shared)
    cfg = shared / dolt_orphans.CONFIG_NAME
    canonical = _start_stand_in(cfg, stand_ins)
    (shared / dolt_orphans.PID_NAME).write_text(f"{canonical}\n")
    duplicate = _start_stand_in(cfg, stand_ins)
    lines = beads_service.sweep_duplicates(min_age=0)
    deadline = time.monotonic() + 10
    while _alive(duplicate) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _gone(duplicate)
    assert _alive(canonical), "the pid file's server was ended"
    assert any(f"ended 1 duplicate" in ln and str(duplicate) in ln for ln in lines)


# --------------------------------------------------------------------------- #
# the supervisor runs the sweep
# --------------------------------------------------------------------------- #

class _Stop(Exception):
    pass


def _supervise_passes(shared, n, sweeper, verdict_ok=True):
    """Run ``n`` passes of the resident loop and return the log lines."""
    lines, waits = [], []

    def wait(_):
        waits.append(1)
        if len(waits) >= n:
            raise _Stop

    clock = iter(range(0, 100_000, int(beads_service.SWEEP_SECONDS) + 1))
    with pytest.raises(_Stop):
        beads_service.supervise(
            shared, out=lines.append, port_probe=lambda: True,
            pid_alive=lambda: verdict_ok, starter=lambda d: None,
            sweeper=sweeper, wait=wait, clock=lambda: next(clock))
    return lines


def test_the_supervisor_sweeps_and_says_a_line_once(tmp_path):
    calls = []

    def sweeper():
        calls.append(1)
        return ["beads service: ended 1 duplicate dolt sql-server process(es) x"]

    lines = _supervise_passes(tmp_path, 3, sweeper)
    assert len(calls) == 3, "each pass past SWEEP_SECONDS must sweep"
    assert sum("ended 1 duplicate" in ln for ln in lines) == 1, (
        "the same sweep line was repeated every pass")


def test_the_supervisor_does_not_sweep_beside_a_foreign_owner(tmp_path):
    calls = []
    _supervise_passes(tmp_path, 2, lambda: calls.append(1) or [], verdict_ok=False)
    assert calls == [], "a sweep ran while the pid file names no live server"


def test_a_failing_sweep_does_not_stop_the_supervisor(tmp_path):
    def sweeper():
        raise RuntimeError("boom")

    lines = _supervise_passes(tmp_path, 2, sweeper)
    assert any("duplicate sweep failed: boom" in ln for ln in lines)


def test_the_supervisor_does_not_sweep_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(beads_service, "sweep_duplicates",
                        lambda **k: pytest.fail("swept without a sweeper"))
    beads_service.supervise(tmp_path, once=True, out=lambda ln: None,
                            port_probe=lambda: True, pid_alive=lambda: True,
                            starter=lambda d: None)


# --------------------------------------------------------------------------- #
# claunch beads dolt-orphans
# --------------------------------------------------------------------------- #

def test_the_command_lists_and_only_kills_with_kill(tmp_path, monkeypatch):
    o = dolt_orphans.Orphan(pid=4242, kind=dolt_orphans.DUPLICATE, age=7200.0,
                            start=1, argv=("dolt", "sql-server"), session="s1")
    monkeypatch.setattr(dolt_orphans, "shared_dir", lambda: tmp_path)
    monkeypatch.setattr(dolt_orphans, "scan", lambda d, min_age: [o])
    ended = []
    monkeypatch.setattr(dolt_orphans, "terminate",
                        lambda found: ended.extend(x.pid for x in found) or
                        [x.pid for x in found])
    out = []
    assert dolt_orphans.command([], out=out.append) == 0
    assert ended == [] and any("4242" in ln and "duplicate" in ln for ln in out)
    out = []
    assert dolt_orphans.command(["--kill", "--json"], out=out.append) == 0
    assert ended == [4242]
    doc = json.loads(out[-1])
    assert doc["ended"] == [4242] and doc["orphans"][0]["session"] == "s1"


def test_the_beads_verb_reaches_the_command(monkeypatch):
    from claude_launcher import cli_beads
    import argparse

    seen = []
    monkeypatch.setattr(dolt_orphans, "command", lambda a: seen.append(a) or 0)
    assert cli_beads._cmd(argparse.Namespace(args=["dolt-orphans", "--json"])) == 0
    assert seen == [["--json"]]
