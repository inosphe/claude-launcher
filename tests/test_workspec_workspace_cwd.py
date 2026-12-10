"""A spec that names a workspace starts its sessions where that workspace's
board is (claunch-1yeul).

The observed case (s7321, s7322): the Fleet milestone preset launched with
Workspace = shelter-zero, a registered workspace at
``gds6/data/workspaces/shelter-zero`` -- inside the gds6 repository, not its
root. The scheduler (a top-level session) started in a worktree of claunch,
and the worker (a child) in a worktree of gds6. From neither did
``claunch beads`` (and so ``claunch milestone epic``) reach the workspace's
board.

These tests build the spawn bodies with the real import (``workspec_import``
over the real Fleet preset) and then settle each session's directory with the
same functions the daemon runs on those bodies: ``spawn.resolve_workspace``
and ``spawn.make_worktree`` for a child (``/api/sessions/<p>/children``), and
``worktree.resolve`` on ``cwd`` for a top-level session (``/api/sessions``,
``daemon/api._create_session``). The board is then the one
``cli_beads.resolve`` picks from that directory -- the rule every
``claunch beads`` call, and ``milestone.CliBoard``, goes through.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from claude_launcher import cli_beads, fleet, spawn, workspaces
from claude_launcher import worktree as worktree_mod
from claude_launcher import workspec_import as wi
from claude_launcher.daemon import spawn_delegation as sd
from test_workspec_import import FakeBackend

MILESTONE = fleet.load(fleet.BUILTIN[fleet.MILESTONE_NAME])


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    run = lambda *a: subprocess.run(["git", *a], cwd=path, check=True,
                                    capture_output=True)
    run("init", "-q", "-b", "main")
    run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
        "--allow-empty", "-m", "init")
    return path


def _launch(ws_name: str) -> dict:
    return {"task": "", "workspace": ws_name,
            "inputs": {"spec": "sz-shelter-zero-r1", "candidate_test": "./gradlew test"},
            "default_profile": "sr", "name": "fleet-milestone-t"}


def _settle(body: dict, parent: str, name: str) -> str:
    """The directory the daemon gives the session this body creates."""
    if parent is None:
        cwd = body.get("cwd") or ""
        if "worktree" in body:
            tree = worktree_mod.resolve(cwd, str(body["worktree"]))
            cwd = str(tree.path)
        return cwd
    child = {"cwd": spawn.resolve_workspace(str(body["workspace"]))}
    if "worktree" in body:
        child["worktree"] = worktree_mod.validate_name(str(body["worktree"]))
    return spawn.make_worktree(child, body, parent=parent, name=name)["cwd"]


def _sessions(ws_name: str) -> dict:
    """handle -> (parent, body) for a Fleet milestone launch on ``ws_name``.

    The launch starts the scheduler only (claunch-rlta1). Its first worker,
    ``w1``, is the body the scheduler's delegated spawn creates: the
    delegation row ``fleet_api.launch`` writes, put through
    ``spawn_delegation.child_body`` -- placed as the import would have."""
    out = fleet.expand(MILESTONE, _launch(ws_name))
    spec = out["spec"]
    base = wi.board_dir(spec)
    fb = FakeBackend()
    wi.execute(spec, fb, profile="sr", base_dir=base)
    found = {c[2]["name"].removeprefix(c[2]["mesh"] + "-"): (c[1], c[2])
             for c in fb.calls if c[0] == "spawn"}
    (d,) = [r for r in out["delegations"] if r["group"] == "w"]
    row = {**d, "id": "dl-t", "holder": found["sched"][1]["name"],
           "worktree": sd.worktree_template(spec["name"], wi.worktree_keeps_board(spec, base))}
    name = f"{d['mesh']}-w1"
    found["w1"] = (row["holder"], sd.child_body(row, {"workflow": d["workflow"]}, name=name))
    return found


def _board_of(cwd: str):
    ref = cli_beads.resolve(cwd)
    return ref.workspace if ref is not None else None


def test_a_workspace_inside_another_repository_keeps_its_board(home, tmp_path):
    """The real case: the workspace is a directory of a repository that is
    not its root. Every session runs in the workspace and reads its board."""
    outer = _git_repo(tmp_path / "gds6")
    ws_dir = outer / "data" / "workspaces" / "shelter-zero"
    (ws_dir / ".beads").mkdir(parents=True)
    workspaces.add(str(ws_dir), name="shelter-zero")

    sessions = _sessions("shelter-zero")
    assert set(sessions) >= {"sched", "w1"}
    for handle, (parent, body) in sessions.items():
        assert "worktree" not in body, handle
        cwd = _settle(body, parent, f"s-{handle}")
        assert Path(cwd).resolve() == ws_dir.resolve(), handle
        assert _board_of(cwd) == "shelter-zero", handle
    # Nothing was cut in the enclosing repository.
    assert not (outer / ".claude" / "worktrees").exists()


def test_a_workspace_outside_any_repository_is_not_given_a_worktree(home,
                                                                     tmp_path):
    ws_dir = tmp_path / "plain-ws"
    (ws_dir / ".beads").mkdir(parents=True)
    workspaces.add(str(ws_dir), name="plain-ws")

    for handle, (parent, body) in _sessions("plain-ws").items():
        assert "worktree" not in body, handle
        cwd = _settle(body, parent, f"s-{handle}")
        assert Path(cwd).resolve() == ws_dir.resolve(), handle
        assert _board_of(cwd) == "plain-ws", handle


def test_a_workspace_at_a_repository_root_still_gets_worktrees(home, tmp_path):
    """A worktree of the workspace's own repository reads the root's board,
    so the isolation a fleet needs stays."""
    ws_dir = _git_repo(tmp_path / "repo-ws")
    (ws_dir / ".beads").mkdir()
    workspaces.add(str(ws_dir), name="repo-ws")

    sessions = _sessions("repo-ws")
    for handle, (parent, body) in sessions.items():
        assert body["worktree"] == f"spec-fleet-milestone-t-{handle}", handle
        cwd = _settle(body, parent, f"s-{handle}")
        assert Path(cwd).resolve().parent == \
            (ws_dir / ".claude" / "worktrees").resolve(), handle
        assert _board_of(cwd) == "repo-ws", handle


def test_a_top_level_session_is_sent_to_the_workspace(home, tmp_path):
    """``POST /api/sessions`` reads no ``workspace`` key; the body carries
    the directory as ``cwd``. A child keeps ``workspace`` alone, which the
    children endpoint resolves (and gates) itself."""
    ws_dir = tmp_path / "plain-ws"
    ws_dir.mkdir()
    workspaces.add(str(ws_dir), name="plain-ws")
    sessions = _sessions("plain-ws")
    parent, sched = sessions["sched"]
    assert parent is None
    assert Path(sched["cwd"]).resolve() == ws_dir.resolve()
    assert sched["workspace"] == "plain-ws"
    _, w1 = sessions["w1"]
    assert "cwd" not in w1 and w1["workspace"] == "plain-ws"
