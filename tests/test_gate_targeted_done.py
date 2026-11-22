"""``claunch gate targeted-done`` (claunch-uucld).

improv-worker-v2's ``keep-continue`` closes a round without waiting for its
targeted tests; the run keeps going in the shell and the round records it in
the ``pending_tests`` queue. This gate is that queue's watch probe: its exit
code moves the record (finished, lost). A probe that guessed would
either leave a record ``running`` forever (a lost run read as alive) or throw
away a run still working (an alive run read as lost), so the cases below pin
each answer to the state it reads:

* a done-file that is there -> 0, whatever the process does;
* no done-file and a live pid -> 1;
* no done-file and a dead pid -> 3 (lost) -- but a record already ``lost``
  is not reported again, and an unknown pid is 2 (never lost on a guess);
* any other status -> 1 (nothing to watch).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import targeted_done as gate  # noqa: E402  (the tools/ entry, as a gate runs it)


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_a_written_done_file_is_finished(tmp_path):
    done = tmp_path / "targeted-1.exit"
    done.write_text("0\n", encoding="utf-8")
    assert gate.main(["--status", "running", "--done", str(done), "--pid", str(_dead_pid())]) \
        == gate.FINISHED == 0
    # a red run is finished too: the content is the exit code, read by the collector
    done.write_text("1\n", encoding="utf-8")
    assert gate.main(["--status", "running", "--done", str(done)]) == gate.FINISHED


def test_an_empty_done_file_is_not_finished(tmp_path):
    """The wrapper writes <done>.tmp and renames it; an empty file is not a result."""
    done = tmp_path / "targeted-1.exit"
    done.write_text("", encoding="utf-8")
    assert gate.main(["--status", "running", "--done", str(done),
                      "--pid", str(os.getpid())]) == gate.NOT_YET


def test_a_live_process_without_a_done_file_is_still_running(tmp_path):
    assert gate.main(["--status", "running", "--done", str(tmp_path / "none.exit"),
                      "--pid", str(os.getpid())]) == gate.NOT_YET == 1


def test_a_dead_process_without_a_done_file_is_lost(tmp_path):
    assert gate.main(["--status", "running", "--done", str(tmp_path / "none.exit"),
                      "--pid", str(_dead_pid())]) == gate.LOST == 3


def test_a_lost_record_is_not_reported_lost_again(tmp_path):
    assert gate.main(["--status", "lost", "--done", str(tmp_path / "none.exit"),
                      "--pid", str(_dead_pid())]) == gate.NOT_YET


@pytest.mark.parametrize("pid", ["", "0", "nope"])
def test_an_unknown_pid_cannot_tell(tmp_path, pid):
    assert gate.main(["--status", "running", "--done", str(tmp_path / "none.exit"),
                      "--pid", pid]) == gate.CANNOT_TELL == 2


def test_no_done_path_cannot_tell():
    assert gate.main(["--status", "running", "--pid", str(os.getpid())]) == gate.CANNOT_TELL


@pytest.mark.parametrize("status", ["finished", "green", "red", ""])
def test_other_statuses_have_nothing_to_watch(tmp_path, status):
    assert gate.main(["--status", status, "--done", str(tmp_path / "none.exit"),
                      "--pid", str(_dead_pid())]) == gate.NOT_YET


def test_the_gate_is_registered():
    from claude_launcher import cli_gate

    assert cli_gate.GATES["targeted-done"] == "targeted_done"
    assert (Path(__file__).resolve().parents[1] / "tools" / "targeted_done.py").is_file()
