"""The boot wait of the two-daemon mesh test (claunch-bog3f.1).

``test_multi_daemon_mesh`` itself needs a relay binary; its boot wait does not,
so its two failure paths are pinned here where they always run.
"""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

import test_multi_daemon_mesh as mesh


def test_a_daemon_that_exits_fails_the_wait_at_once_with_its_log(tmp_path, monkeypatch):
    log = tmp_path / "daemon-a.log"
    log.write_text("Traceback ...\nImportError: boom\n", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    proc.wait(timeout=30)
    monkeypatch.setattr(mesh, "DAEMON_BOOT_TIMEOUT", 60.0)

    started = time.monotonic()
    with pytest.raises(AssertionError) as err:
        mesh._wait_daemon_up(tmp_path, "a", proc, log)

    assert time.monotonic() - started < 5.0      # did not sit out the budget
    msg = str(err.value)
    assert "exited with code 3" in msg
    assert "ImportError: boom" in msg


def test_a_daemon_that_never_serves_fails_after_the_budget(tmp_path, monkeypatch):
    log = tmp_path / "daemon-a.log"
    log.write_text("still booting\n", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    monkeypatch.setattr(mesh, "DAEMON_BOOT_TIMEOUT", 0.5)
    try:
        with pytest.raises(AssertionError) as err:
            mesh._wait_daemon_up(tmp_path, "a", proc, log)
    finally:
        proc.kill()
        proc.wait(timeout=10)

    msg = str(err.value)
    assert "still running" in msg and "still booting" in msg


def test_the_boot_budget_is_separate_from_and_above_the_step_waits():
    import inspect

    step_default = inspect.signature(mesh._wait).parameters["timeout"].default
    assert mesh.DAEMON_BOOT_TIMEOUT > step_default
