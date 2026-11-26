"""A PTY host's ``stop()`` ends its serve loop now, not at the next accept timeout.

claunch-h0xse: the serve loop waits in ``accept`` with a POLL_INTERVAL (0.5 s)
timeout and reads the stop flag only between accepts, so every shutdown or
SIGTERM waited out the rest of that interval -- 0.05-0.55 s per host, median
0.35 s over 20 measured. ``stop()`` now connects once to the host's own socket;
the loop sees the flag before serving the connection. The timeout loop is
unchanged and still ends the wait when that connect cannot be made.

Each case serves a host in a thread of this process with the poll stretched
past what the test allows, so only the wake-up can end the wait in time.
"""

from __future__ import annotations

import socket
import sys
import threading
import time

import pytest

from claude_launcher.daemon.ptyhost import pid_path, server

# The host listens on an AF_UNIX socket, which Windows' socket module does
# not offer: the same skip as test_ptyhost.py and test_ptyhost_adopt.py
# (claunch-5xqhd.3.4.2.1.2.1).
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the PTY host is POSIX only")

#: The stretched poll. Without the wake-up, a stop would take up to this long.
SLOW_POLL = 5.0


def _serving(directory, monkeypatch, poll: float):
    monkeypatch.setattr(server, "POLL_INTERVAL", poll)
    host = server.Host(directory, idle_exit=600.0)
    served = []
    monkeypatch.setattr(host, "_client_loop", lambda conn: served.append(conn))
    done = threading.Event()
    result = {}

    def run():
        result["code"] = host.serve()
        done.set()

    threading.Thread(target=run, name="test-ptyhost-serve", daemon=True).start()
    deadline = time.monotonic() + 10
    while not pid_path(directory).exists():
        assert time.monotonic() < deadline, "the host did not start listening"
        time.sleep(0.01)
    return host, done, served, result


def test_stop_ends_the_serve_loop_inside_one_poll(tmp_path, monkeypatch):
    host, done, served, result = _serving(tmp_path / "h", monkeypatch, SLOW_POLL)
    started = time.monotonic()
    host.stop("test")
    assert done.wait(SLOW_POLL * 2), "the serve loop did not end"
    elapsed = time.monotonic() - started
    assert result["code"] == 0
    # The wake-up connection ended the accept; it was not served as a client.
    assert served == []
    assert elapsed < SLOW_POLL / 2, elapsed
    assert not pid_path(tmp_path / "h").exists()


def test_a_stop_whose_wake_up_fails_ends_at_the_timeout(tmp_path, monkeypatch):
    host, done, served, result = _serving(tmp_path / "h", monkeypatch, 0.3)

    def refused(self, address):
        raise ConnectionRefusedError("no wake-up")

    monkeypatch.setattr(socket.socket, "connect", refused)
    started = time.monotonic()
    host.stop("test")          # no exception out of the failed connect
    assert done.wait(10), "the serve loop did not end"
    assert result["code"] == 0
    assert served == []
    assert time.monotonic() - started < 10
