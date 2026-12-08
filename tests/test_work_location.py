"""The session's selected checkout is stored independently of its run."""

import argparse
import json
from types import SimpleNamespace

import pytest

from claude_launcher import cli_beads, cli_workspace, daemon_client, workspace_check
from claude_launcher.cflow2 import store
from claude_launcher.daemon import paths, work_checkout, work_location


def _record(tmp_path):
    return {"worktree": str(tmp_path / "tree"), "repository": str(tmp_path / "repo"),
            "branch": "s1-feature", "base": "master", "base_hash": "a" * 40,
            "run_cwd": str(tmp_path), "board_cwd": str(tmp_path), "board_db": str(tmp_path / "board.db")}


def test_record_survives_reads_and_corruption_is_not_absence(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "session_dir", lambda session: tmp_path / session)
    (tmp_path / "s1").mkdir()
    assert work_location.read("s1") is None
    work_location.write("s1", _record(tmp_path))
    assert work_location.read("s1") == {**_record(tmp_path), "version": 1}
    (tmp_path / "s1" / "work-location.json").unlink()
    with pytest.raises(work_location.WorkLocationError):
        work_location.read("s1")
    work_location.write("s1", _record(tmp_path))
    (tmp_path / "s1" / "work-location.json").write_text("{", encoding="utf-8")
    with pytest.raises(work_location.WorkLocationError):
        work_location.read("s1")
    (tmp_path / "s1" / "work-location.json").write_bytes(b"\xff")
    with pytest.raises(work_location.WorkLocationError):
        work_location.read("s1")
    invalid = {**_record(tmp_path), "issue": "c-1", "board_db": "", "version": 1}
    (tmp_path / "s1" / "work-location.json").write_text(json.dumps(invalid), encoding="utf-8")
    with pytest.raises(work_location.WorkLocationError):
        work_location.read("s1")
    with pytest.raises(work_location.WorkLocationError):
        work_location.read("../other")
    with pytest.raises(work_location.WorkLocationError):
        work_location.write("s1", {**_record(tmp_path), "issue": "c-1", "board_db": ""})


def test_activate_requires_user_choice_and_keeps_run_board(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(paths, "session_dir", lambda session: tmp_path / session)
    (tmp_path / "s1").mkdir()
    record = _record(tmp_path)
    state = {"data": {"workspace_move": record}}

    class Run:
        def __init__(self, cwd, scope):
            assert cwd == str(tmp_path) and scope == "s1"

        def load_state(self):
            return state

    monkeypatch.setattr(store, "RunStore", Run)
    monkeypatch.setattr(cli_beads, "resolve", lambda cwd: SimpleNamespace(db=record["board_db"]))
    monkeypatch.setattr(daemon_client, "connect", lambda: object())
    monkeypatch.setattr(workspace_check, "occupancy_axis", lambda *args, **kwargs: SimpleNamespace(ok=True))
    monkeypatch.setattr(work_checkout, "approved_move", lambda state, cwd: None)
    assert cli_workspace._cmd_activate(argparse.Namespace()) == 2
    assert work_location.read("s1") is None
    monkeypatch.setattr(work_checkout, "approved_move", lambda state, cwd: record["worktree"])
    monkeypatch.setattr(work_checkout, "_git", lambda *args: SimpleNamespace(
        returncode=0, stdout="" if "status" in args else record["base_hash"]))
    assert cli_workspace._cmd_activate(argparse.Namespace()) == 0
    assert work_location.read("s1") == {**record, "issue": "", "version": 1}
    assert json.loads((tmp_path / "s1" / "work-location.json").read_text())["run_cwd"] == str(tmp_path)
    monkeypatch.setattr(work_location, "validated", lambda session, cwd: record["worktree"])
    move = {key: record[key] for key in cli_workspace._LOCATION_FIELDS}
    monkeypatch.setenv("CFLOW_DATA_WORKSPACE_MOVE", json.dumps(move))
    assert cli_workspace._cmd_verify_location(argparse.Namespace()) == 0
    monkeypatch.setenv("CFLOW_DATA_WORKSPACE_MOVE", json.dumps({**move, "branch": "wrong"}))
    assert cli_workspace._cmd_verify_location(argparse.Namespace()) == 1


def test_invalid_saved_location_refuses_landing_gates(tmp_path, monkeypatch):
    from claude_launcher.cflow import checkout
    from claude_launcher.gates import landed_check, landing_target

    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.setattr(paths, "session_dir", lambda session: tmp_path / session)
    (tmp_path / "s1").mkdir()
    work_location.write("s1", _record(tmp_path))
    with pytest.raises(work_location.WorkLocationError):
        checkout.own_checkout()
    assert landed_check.main([]) == landed_check.CANNOT_TELL
    assert landing_target.main([]) == landing_target.CANNOT_TELL


def test_landing_helpers_do_not_swallow_real_home_guard(monkeypatch):
    from claude_launcher.config import RealHomeInTest
    from claude_launcher.cflow import checkout
    from claude_launcher.gates import landed_check, landing_target

    def rejected(*args, **kwargs):
        raise RealHomeInTest("isolated home required")

    monkeypatch.setattr(checkout, "own_checkout", rejected)
    with pytest.raises(RealHomeInTest):
        landed_check._resolve_repo(None)
    with pytest.raises(RealHomeInTest):
        landing_target._own_checkout()


def test_local_landing_policy_checks_selected_repository(tmp_path, monkeypatch):
    from claude_launcher import local_sync

    record = _record(tmp_path)
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.setattr(work_location, "read", lambda session: record)
    monkeypatch.setattr(work_location, "validated", lambda session, cwd: record["worktree"])
    seen = []
    monkeypatch.setattr(local_sync, "allow_local", lambda repo: seen.append(repo))
    assert local_sync.main(["allow-local"]) == 0
    assert seen == [record["worktree"]]
    def invalid(*args):
        raise work_location.WorkLocationError("checkout unavailable")
    monkeypatch.setattr(work_location, "validated", invalid)
    assert local_sync.main(["allow-local"]) == 1
    assert seen == [record["worktree"]]


def test_verify_location_reads_a_missing_field_as_null(tmp_path, monkeypatch):
    """claunch-r96ba: workspace-restore's returns make every field optional,
    so `{}` binds as workspace_move; with no saved location that is the same
    as the seven nulls `claunch workspace location` prints."""
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(paths, "session_dir", lambda session: tmp_path / session)
    (tmp_path / "s1").mkdir()
    assert work_location.read("s1") is None
    verify = lambda: cli_workspace._cmd_verify_location(argparse.Namespace())  # noqa: E731
    for reported in ({}, {"worktree": None}, {key: None for key in cli_workspace._LOCATION_FIELDS}):
        monkeypatch.setenv("CFLOW_DATA_WORKSPACE_MOVE", json.dumps(reported))
        assert verify() == 0, reported
    monkeypatch.setenv("CFLOW_DATA_WORKSPACE_MOVE", json.dumps({"worktree": str(tmp_path / "other")}))
    assert verify() == 1
    for bad in ("null", "[]", "\"x\"", "{"):
        monkeypatch.setenv("CFLOW_DATA_WORKSPACE_MOVE", bad)
        assert verify() == 2, bad


def test_verify_location_reads_an_empty_or_unset_move_as_no_data(tmp_path, monkeypatch):
    """claunch-ktkja: a run taken over through end-decision new-task never
    binds workspace_move, so the variable is empty or absent. With no saved
    location that is the same as `{}`; with one it is a mismatch."""
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(paths, "session_dir", lambda session: tmp_path / session)
    (tmp_path / "s1").mkdir()
    verify = lambda: cli_workspace._cmd_verify_location(argparse.Namespace())  # noqa: E731
    monkeypatch.delenv("CFLOW_DATA_WORKSPACE_MOVE", raising=False)
    assert verify() == 0
    for blank in ("", "  ", "\n"):
        monkeypatch.setenv("CFLOW_DATA_WORKSPACE_MOVE", blank)
        assert verify() == 0, repr(blank)
    record = _record(tmp_path)
    work_location.write("s1", {**record, "issue": ""})
    monkeypatch.setattr(work_location, "validated", lambda session, cwd: record["worktree"])
    monkeypatch.setattr(cli_beads, "resolve", lambda cwd: SimpleNamespace(db=record["board_db"]))
    monkeypatch.delenv("CFLOW_DATA_WORKSPACE_MOVE", raising=False)
    assert verify() == 1
    monkeypatch.setenv("CFLOW_DATA_WORKSPACE_MOVE", "")
    assert verify() == 1


def test_verify_location_with_a_saved_location_still_refuses_a_partial_report(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(paths, "session_dir", lambda session: tmp_path / session)
    (tmp_path / "s1").mkdir()
    record = _record(tmp_path)
    work_location.write("s1", {**record, "issue": ""})
    monkeypatch.setattr(work_location, "validated", lambda session, cwd: record["worktree"])
    monkeypatch.setattr(cli_beads, "resolve", lambda cwd: SimpleNamespace(db=record["board_db"]))
    move = {key: record[key] for key in cli_workspace._LOCATION_FIELDS}
    verify = lambda: cli_workspace._cmd_verify_location(argparse.Namespace())  # noqa: E731
    monkeypatch.setenv("CFLOW_DATA_WORKSPACE_MOVE", json.dumps(move))
    assert verify() == 0
    monkeypatch.setenv("CFLOW_DATA_WORKSPACE_MOVE", json.dumps({}))
    assert verify() == 1
    monkeypatch.setenv("CFLOW_DATA_WORKSPACE_MOVE", json.dumps({**move, "worktree": str(tmp_path / "other")}))
    assert verify() == 1
    partial = {key: value for key, value in move.items() if key != "run_cwd"}
    monkeypatch.setenv("CFLOW_DATA_WORKSPACE_MOVE", json.dumps(partial))
    assert verify() == 1


def test_verify_location_reads_the_key_the_step_names(tmp_path, monkeypatch):
    """claunch-jj0ts: improv-worker-v2 checks each restore attempt in
    workspace_restore (``--data workspace_restore``) and leaves workspace_move
    alone until the check passes."""
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(paths, "session_dir", lambda session: tmp_path / session)
    (tmp_path / "s1").mkdir()
    record = _record(tmp_path)
    work_location.write("s1", {**record, "issue": ""})
    monkeypatch.setattr(work_location, "validated", lambda session, cwd: record["worktree"])
    monkeypatch.setattr(cli_beads, "resolve", lambda cwd: SimpleNamespace(db=record["board_db"]))
    move = {key: record[key] for key in cli_workspace._LOCATION_FIELDS}
    nulls = {key: None for key in cli_workspace._LOCATION_FIELDS}
    monkeypatch.setenv("CFLOW_DATA_WORKSPACE_MOVE", json.dumps(nulls))
    monkeypatch.setenv("CFLOW_DATA_WORKSPACE_RESTORE", json.dumps(move))
    parser = argparse.ArgumentParser()
    cli_workspace.register(parser.add_subparsers())
    args = parser.parse_args(["workspace", "verify-location", "--data", "workspace_restore"])
    assert args.func(args) == 0
    assert parser.parse_args(["workspace", "verify-location"]).data == "workspace_move"
    # the default key is still workspace_move: its nulls do not match the saved location
    assert cli_workspace._cmd_verify_location(argparse.Namespace()) == 1
    assert cli_workspace._cmd_verify_location(argparse.Namespace(data="workspace_move")) == 1


def test_verify_location_names_the_key_it_read_in_a_format_error(tmp_path, monkeypatch, capsys):
    """claunch-jj0ts.1: the format error names the --data key, not always
    workspace_move; the exit code stays 2."""
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(paths, "session_dir", lambda session: tmp_path / session)
    (tmp_path / "s1").mkdir()
    monkeypatch.setenv("CFLOW_DATA_WORKSPACE_RESTORE", "[]")
    assert cli_workspace._cmd_verify_location(argparse.Namespace(data="workspace_restore")) == 2
    assert "run data workspace_restore is not an object" in capsys.readouterr().err
    monkeypatch.setenv("CFLOW_DATA_WORKSPACE_MOVE", "[]")
    assert cli_workspace._cmd_verify_location(argparse.Namespace()) == 2
    assert "run data workspace_move is not an object" in capsys.readouterr().err
