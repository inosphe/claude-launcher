"""A shared-server board is created only with a ``claunch beads service``
supervisor running: started automatically when none is, refused when it
cannot be started (claunch-r59y7).

2026-11-25: a board was switched to shared-server mode at 01:59 with no
supervisor running. The Dolt server ``bd init`` had started died after 02:10
(cause unknown); nothing restarted it, and the next daemon start exited 4.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from claude_launcher import beads_db, beads_service, cli_beads
# The real function, captured before conftest's autouse fixture replaces it.
from claude_launcher.beads_service import ensure_supervisor as real_ensure


# --------------------------------------------------------------------------- #
# ensure_supervisor
# --------------------------------------------------------------------------- #

def test_a_held_lock_starts_nothing(tmp_path):
    def boom(*a, **k):
        raise AssertionError("must not detach while a supervisor holds the lock")

    assert real_ensure(tmp_path, lock_held=lambda: True, detacher=boom,
                       out=lambda line: None) is None


def test_no_supervisor_starts_one_from_the_board(tmp_path):
    calls = []

    def detacher(from_dir, args, *, out, spawn_wait):
        calls.append((from_dir, args.poll, spawn_wait))
        return 0

    lines = []
    assert real_ensure(tmp_path, lock_held=lambda: False, detacher=detacher,
                       out=lines.append) is None
    assert calls == [(Path(tmp_path), beads_service.POLL_SECONDS,
                      beads_service.ENSURE_WAIT)]
    assert any("starting one" in line for line in lines)


def test_a_supervisor_that_does_not_come_up_is_a_refusal(tmp_path, monkeypatch):
    monkeypatch.setattr(beads_service, "_recorded_pid", lambda: None)
    why = real_ensure(tmp_path, lock_held=lambda: False,
                      detacher=lambda *a, **k: 1, out=lambda line: None)
    assert why is not None
    assert "did not come up" in why
    assert f"claunch beads service --from {tmp_path}" in why


def test_a_rival_that_won_the_race_is_not_a_refusal(tmp_path, monkeypatch):
    # detach() answers 1 when another invocation's child took the lock first;
    # that child is a running supervisor.
    monkeypatch.setattr(beads_service, "_recorded_pid", lambda: 4242)
    monkeypatch.setattr(beads_service, "_pid_is_alive", lambda pid: pid == 4242)
    assert real_ensure(tmp_path, lock_held=lambda: False,
                       detacher=lambda *a, **k: 1, out=lambda line: None) is None


def test_detach_reports_a_live_child_through_the_pid_check(tmp_path, monkeypatch):
    # The Windows false negative: _pid_is_alive answered False for a live
    # supervisor, so detach() said "did not come up" (2026-11-25 11:47).
    monkeypatch.setattr(beads_service, "pid_path", lambda: tmp_path / "svc.pid")
    monkeypatch.setattr(beads_service, "log_path", lambda: tmp_path / "svc.log")

    def spawn(argv, log):
        (tmp_path / "svc.pid").write_text("777")
        return object()

    code = beads_service.detach(
        tmp_path, argparse.Namespace(poll=30.0), out=lambda line: None,
        spawn=spawn, lock_held=lambda: False,
        pid_alive=lambda pid: pid == 777, wait=lambda s: None)
    assert code == 0


def test_pid_is_alive_answers_true_for_this_process():
    import os

    assert beads_service._pid_is_alive(os.getpid())


# --------------------------------------------------------------------------- #
# the creation paths
# --------------------------------------------------------------------------- #

def _refusing(monkeypatch):
    asked = []

    def refuse(root, **k):
        asked.append(Path(root))
        return "no supervisor (test)"

    monkeypatch.setattr(beads_service, "ensure_supervisor", refuse)
    return asked


def test_create_board_refuses_before_anything_is_written(tmp_path, monkeypatch):
    asked = _refusing(monkeypatch)
    root = tmp_path / "ws"
    ref = beads_db.BoardRef(name="ws", db=str(root / ".beads" / "beads.db"),
                            root=str(root))
    ran = []
    with pytest.raises(cli_beads.BeadsError, match="no supervisor"):
        cli_beads.create_board(ref, lambda argv, cwd: ran.append(argv) or (0, "", ""))
    assert ran == []
    assert asked == [root]
    assert not root.exists()


def test_create_board_runs_init_once_the_supervisor_is_there(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(beads_service, "ensure_supervisor",
                        lambda root, **k: asked.append(Path(root)))
    root = tmp_path / "ws"
    ref = beads_db.BoardRef(name="ws", db=str(root / ".beads" / "beads.db"),
                            root=str(root))
    ran = []
    cli_beads.create_board(ref, lambda argv, cwd: ran.append(list(argv)) or (0, "", ""),
                           declare=False)
    assert asked == [root]
    assert ran and cli_beads.creates_shared_board(ran[0])


@pytest.mark.parametrize("argv, expected", [
    (["bd", "--db", "x", "init", "--prefix", "p", "--shared-server"], True),
    (["bd", "--db", "x", "--actor", "s1", "init", "--shared-server"], True),
    (["bd", "--db", "x", "init", "--shared-server=true"], True),
    (["bd", "--db", "x", "init", "--prefix", "p"], False),
    (["bd", "--db", "x", "create", "--title", "init", "--shared-server"], False),
    (["bd", "--db", "x", "list"], False),
])
def test_creates_shared_board(argv, expected):
    assert cli_beads.creates_shared_board(argv) is expected


def test_require_supervisor_turns_a_refusal_into_a_beads_error(tmp_path, monkeypatch):
    _refusing(monkeypatch)
    with pytest.raises(cli_beads.BeadsError, match="not creating a shared-server board"):
        cli_beads.require_supervisor(tmp_path)
