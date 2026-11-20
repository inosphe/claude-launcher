"""The machine-wide shared-Dolt supervisor (``claunch beads service``).

What is pinned here, and why each was a real failure or a real trap:

**It is ONE process per machine.** Two daemons on one box must not race for
ownership of the shared server, so the supervisor takes a non-blocking
``flock`` and a second one exits with a sentence instead of waiting. A test
that only asserted "run() returns 0" would pass on an implementation that
took no lock at all; this one holds the lock from a second descriptor and
watches it refuse.

**A FREE port is not a squatted one.** The first version of the module
treated a missing ``dolt-server.pid`` as "somebody else owns 3308" and
refused to start on a fresh machine, where no pid file exists yet. So
``shared_pid_alive`` is asserted FALSE for missing/unreadable/dead/non-numeric
pid files and TRUE only for a live pid, and ``supervise(once=True)`` on a
down port is asserted to actually CALL the starter.

**A failing start is reported, not swallowed.** ``bd dolt start`` can print
why it failed on stderr; an operator with a supervisor that only said
"not answering" would have nothing to act on. The line has to carry the
child's own words.

``bd`` never runs: the port probe and the starter are injected.
"""

from __future__ import annotations

import subprocess

import pytest

from claude_launcher import beads_service


@pytest.fixture()
def shared(tmp_path, monkeypatch):
    """Point the module's state directory at a throwaway path."""
    monkeypatch.setattr(beads_service, "shared_dir", lambda: tmp_path)
    return tmp_path


# --------------------------------------------------------------------------- #
# singleton
# --------------------------------------------------------------------------- #

def test_a_second_supervisor_is_refused(shared):
    fd = beads_service.acquire_singleton()
    try:
        with pytest.raises(beads_service.AlreadyRunning):
            beads_service.acquire_singleton()
    finally:
        import os
        os.close(fd)


def test_the_lock_is_released_with_its_descriptor(shared):
    import os

    fd = beads_service.acquire_singleton()
    os.close(fd)
    # A closed holder must let the next one in, or a crashed supervisor would
    # wedge the machine until reboot.
    again = beads_service.acquire_singleton()
    os.close(again)


# --------------------------------------------------------------------------- #
# shared_pid_alive
# --------------------------------------------------------------------------- #

def test_no_pid_file_is_not_a_live_server(shared):
    assert beads_service.shared_pid_alive() is False


def test_an_unreadable_pid_file_is_not_a_live_server(shared):
    (shared / "dolt-server.pid").write_text("not-a-number\n")
    assert beads_service.shared_pid_alive() is False


def test_a_dead_pid_is_not_a_live_server(shared):
    # PID 1 is alive on every POSIX box, so a pid that cannot exist is the
    # only safe "dead" value; use a very high one and skip if it somehow is.
    import os

    dead = 2 ** 22 + 12345
    try:
        os.kill(dead, 0)
    except ProcessLookupError:
        pass
    except PermissionError:
        pytest.skip("a process with that pid exists")
    else:
        pytest.skip("a process with that pid exists")
    (shared / "dolt-server.pid").write_text(f"{dead}\n")
    assert beads_service.shared_pid_alive() is False


def test_our_own_pid_reads_alive(shared):
    import os

    (shared / "dolt-server.pid").write_text(f"{os.getpid()}\n")
    assert beads_service.shared_pid_alive() is True


# --------------------------------------------------------------------------- #
# supervise(once=True)
# --------------------------------------------------------------------------- #

def test_a_down_port_starts_the_server(shared):
    started = []

    def starter(from_dir):
        started.append(from_dir)
        return subprocess.CompletedProcess(["bd", "dolt", "start"], 0, "ok", "")

    lines = []
    rc = beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: False, starter=starter)
    assert rc == 0
    assert started == [shared], "a down port did not reach the starter"
    assert any("starting the shared server" in ln for ln in lines)


def test_an_answering_port_does_not_start_again(shared):
    started = []

    def starter(from_dir):        # pragma: no cover - must not be called
        started.append(from_dir)
        raise AssertionError("starter ran though the port already answers")

    (shared / "dolt-server.pid").write_text(f"{__import__('os').getpid()}\n")
    lines = []
    beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: True, starter=starter)
    assert started == []
    assert any("answering" in ln for ln in lines)


def test_a_failed_start_reports_the_child_words(shared):
    def starter(from_dir):
        return subprocess.CompletedProcess(
            ["bd", "dolt", "start"], 1, "",
            'Error: operation "serve" not supported by the embedded-dolt backend')

    lines = []
    beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: False, starter=starter)
    joined = "\n".join(lines)
    assert "start failed (1)" in joined
    assert "embedded-dolt backend" in joined, (
        "the child's own refusal is not on the line — an operator cannot act "
        "on a supervisor that only says 'not answering'")


def test_a_start_that_hangs_is_recorded_not_fatal(shared):
    def starter(from_dir):
        raise subprocess.TimeoutExpired(["bd", "dolt", "start"], 1.0)

    lines = []
    rc = beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: False, starter=starter)
    assert rc == 0
    assert any("will retry" in ln for ln in lines)


def test_an_answering_port_with_a_dead_pid_warns(shared):
    lines = []
    beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: True, starter=lambda d: None)
    assert any("another program may own this port" in ln for ln in lines), (
        "the port answers but bd's pid is not running; silence would let a "
        "squatter read as our own server")
