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

``--current`` asks about the round's own run (claunch-asfp8): the done-file
name now carries the launch's stamp, and a pointer written *before* the
command names it. A pointer that is missing, names nothing, or predates the
round is 2 -- the old result must never be read as this round's. A pointer
that is this round's leaves 0/1/3 to the rules above, using the ``.pid``
sibling its launch wrote.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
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


# -- --current: this round's run, not a leftover (claunch-asfp8) -------------


def _pointer(tmp_path: Path, done: Path) -> Path:
    """What a launch writes before its command: the done path, and a pid sibling."""
    pointer = tmp_path / "targeted-launch.current"
    pointer.write_text(str(done), encoding="utf-8")
    return pointer


def test_a_pointer_naming_a_written_done_is_finished(tmp_path):
    done = tmp_path / "targeted-launch-20261202T010203.exit"
    done.write_text("1\n", encoding="utf-8")
    pointer = _pointer(tmp_path, done)
    assert gate.main(["--status", "running", "--current", str(pointer)]) == gate.FINISHED == 0


def test_a_pointer_names_the_pid_its_launch_wrote(tmp_path):
    """The probe passes no --pid: the live pid comes from the pointer's sibling."""
    name = "targeted-launch-20261202T010203"
    done = tmp_path / f"{name}.exit"
    (tmp_path / f"{name}.pid").write_text(str(os.getpid()), encoding="utf-8")
    pointer = _pointer(tmp_path, done)
    assert gate.main(["--status", "running", "--current", str(pointer)]) == gate.NOT_YET == 1


def test_a_pointer_whose_pid_died_without_a_done_is_lost(tmp_path):
    name = "targeted-launch-20261202T010203"
    done = tmp_path / f"{name}.exit"
    (tmp_path / f"{name}.pid").write_text(str(_dead_pid()), encoding="utf-8")
    pointer = _pointer(tmp_path, done)
    assert gate.main(["--status", "running", "--current", str(pointer)]) == gate.LOST == 3


def test_no_pointer_cannot_tell(tmp_path, capsys):
    """This round has launched nothing: a stale way to answer is 2, never 0."""
    assert gate.main(["--status", "running",
                      "--current", str(tmp_path / "targeted-launch.current")]) \
        == gate.CANNOT_TELL == 2
    assert "no current-run pointer" in capsys.readouterr().err


def test_a_pointer_older_than_the_round_cannot_tell_even_with_its_done(tmp_path, capsys):
    """The old run's done-file is there, and it is still not this round's."""
    done = tmp_path / "targeted-launch-20261201T010203.exit"
    done.write_text("0\n", encoding="utf-8")
    pointer = _pointer(tmp_path, done)
    old = datetime(2026, 12, 1, 12, 0, 0).timestamp()
    os.utime(pointer, (old, old))
    assert gate.main(["--status", "running", "--current", str(pointer),
                      "--since", "2026-12-02T09:00:00"]) == gate.CANNOT_TELL == 2
    assert "predates this round" in capsys.readouterr().err


def test_the_round_start_defaults_to_the_probe_env(tmp_path, capsys, monkeypatch):
    """A probe cannot interpolate run data, so the gate reads $CFLOW_DATA_ROUND_START."""
    done = tmp_path / "targeted-launch-20261201T010203.exit"
    done.write_text("0\n", encoding="utf-8")
    pointer = _pointer(tmp_path, done)
    old = datetime(2026, 12, 1, 12, 0, 0).timestamp()
    os.utime(pointer, (old, old))
    monkeypatch.setenv(gate.ROUND_START_DATA, json.dumps({"since": "2026-12-02T09:00:00"}))
    assert gate.main(["--status", "running", "--current", str(pointer)]) == gate.CANNOT_TELL
    capsys.readouterr()
    monkeypatch.setenv(gate.ROUND_START_DATA, json.dumps({"since": "2026-12-01T00:00:00"}))
    assert gate.main(["--status", "running", "--current", str(pointer)]) == gate.FINISHED


def test_a_pointer_naming_no_done_path_cannot_tell(tmp_path, capsys):
    pointer = tmp_path / "targeted-launch.current"
    pointer.write_text("", encoding="utf-8")
    assert gate.main(["--status", "running", "--current", str(pointer)]) \
        == gate.CANNOT_TELL == 2
    assert "names no done path" in capsys.readouterr().err


def test_a_record_with_its_own_paths_still_reads_them(tmp_path):
    """pending_tests records carry done/pid from push time; --done/--pid win."""
    done = tmp_path / "targeted-launch-20261201T010203.exit"
    done.write_text("0\n", encoding="utf-8")
    stale_pointer = tmp_path / "targeted-launch.current"
    stale_pointer.write_text(str(tmp_path / "missing.exit"), encoding="utf-8")
    assert gate.main(["--status", "running", "--current", str(stale_pointer),
                      "--done", str(done), "--pid", str(_dead_pid())]) == gate.FINISHED


def test_the_gate_is_registered():
    from claude_launcher import cli_gate

    assert cli_gate.GATES["targeted-done"] == "targeted_done"
    assert (Path(__file__).resolve().parents[1] / "tools" / "targeted_done.py").is_file()
