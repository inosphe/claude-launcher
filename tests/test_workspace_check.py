"""The gate behind ``improv-worker``'s ``workspace-check`` step.

A worker round used to go from ``intake`` straight to ``branch-setup``, and
nothing in between asked whether the directory the branch was about to be cut
in is the one the round's work belongs to. On this machine that is not a
theoretical gap: six registered workspaces, dozens of linked worktrees under
one of them, and a session's directory fixed by whoever spawned it. The report
that prompted this (claunch-vc5ma) is that rounds do start in the wrong place,
and that it is noticed at the integration request rather than at the branch.

What these pin is which answer comes back, because the three are acted on
differently and the workflow routes two of them to a person:

* ``0`` every axis that could be measured agrees
* ``1`` a measurable axis disagrees -- the location is wrong
* ``2`` nothing could be measured -- unjudged, which is not the same as
  judged correct, and is the answer a run must not be able to walk past

The axes are pinned separately from the exit code on purpose. Each one can
go unmeasurable by itself in a legitimate round -- an issueless round has no
board record, a session in the main checkout has no worktree to be crowded out
of -- so "this axis said nothing" must not read as "this axis said no", and
the exit code must still come from whichever axes did speak.

The daemon and git are both faked. What the tool does with them is read four
routes and two ``rev-parse`` answers; a real daemon would add a process and a
port, and a real repository would add a checkout, and neither would pin
anything this does not.
"""

from __future__ import annotations

import http.client
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlencode

import pytest

from claude_launcher import cli, daemon_client, workspace_check

ROOT = Path(__file__).resolve().parents[1]


class _FakeClient:
    """The four routes the tool reads, and a record of what it asked for."""

    def __init__(self, routes):
        self.routes = routes
        self.asked = []

    def get(self, path):
        self.asked.append(path)
        answer = self.routes.get(path)
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise workspace_check.daemon_client.DaemonClientError(f"no route {path}")
        return answer


@pytest.fixture
def repos(tmp_path):
    """Two real directories standing in for two checkouts.

    Real ones rather than invented strings: ``_norm`` runs ``realpath``, and on
    this machine a worktree path can carry a junction, so a test that compared
    strings git never produced would pass on a spelling the tool never sees.
    """
    mine = tmp_path / "claude-launcher"
    other = tmp_path / "gds6"
    worktree = mine / ".claude" / "worktrees" / "w1"
    for d in (mine, other, worktree):
        d.mkdir(parents=True)
    return {"mine": mine, "other": other, "worktree": worktree}


@pytest.fixture
def gate(monkeypatch, repos):
    """Install a fake daemon and a fake git; hand back what each answered.

    ``git`` is faked at :func:`workspace_check._git`, which is the one place
    the tool shells out. The map is keyed by directory and answers the two
    ``rev-parse`` questions the tool asks: which repository owns this
    directory, and is this a linked worktree.
    """
    mine, other, worktree = repos["mine"], repos["other"], repos["worktree"]

    #: directory -> (git-dir, git-common-dir). Equal pair = main checkout.
    tree = {
        str(mine): (str(mine / ".git"), str(mine / ".git")),
        str(other): (str(other / ".git"), str(other / ".git")),
        str(worktree): (str(mine / ".git" / "worktrees" / "w1"), str(mine / ".git")),
    }

    def fake_git(cwd, *args):
        pair = tree.get(str(Path(cwd)))
        if pair is None:
            return ""
        return pair[1] if args[-1] == "--git-common-dir" else pair[0]

    monkeypatch.setattr(workspace_check, "_git", fake_git)
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")

    def install(routes, client=True):
        # Every test in a linked worktree now reads the tree records; unless a
        # test names them, the worktree has no ownership record -- the axis
        # passes and says it was not judged (claunch-fnu6g F).
        routes = {workspace_check.TREES_PATH: {"trees": []}, **routes}
        c = _FakeClient(routes) if client else None
        monkeypatch.setattr(workspace_check.daemon_client, "connect", lambda: c)
        return c

    return install


def _issue(path, *, name="claude-launcher", known=True, board=None):
    """The shape ``GET /api/beads/<id>`` answers with, as measured."""
    return {
        "workspace": name,
        "workspace_known": known,
        "workspaces": [{"name": name, "path": str(path)}],
        "issue": {"source_repo_path": str(path) if board is None else board},
    }


def _session(cwd, issue="claunch-aaaaa"):
    return {"name": "s1", "cwd": str(cwd), "issue": issue}


def _sessions(*rows):
    return {"sessions": list(rows)}


def _run(mod, **kw):
    argv = ["workspace_check.py"]
    for key, value in kw.items():
        argv += [f"--{key}", str(value)]
    return mod.main(argv)


def test_every_axis_agreeing_is_the_pass(gate, repos, capsys):
    client = gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    out = capsys.readouterr().out
    assert "MATCH" in out
    assert out.count("[ok  ]") == 3
    # The issue id is not passed in: the tool takes it off the session record,
    # which is where the daemon puts it when it registers a round's issue.
    assert "/api/beads/claunch-aaaaa" in client.asked


def test_explicit_board_is_used_for_issue_lookup(gate, repos, tmp_path):
    from urllib.parse import urlencode

    board = tmp_path / "original board"
    board.mkdir()
    query = urlencode({"cwd": str(board), "strict": "1"})
    client = gate({
        "/api/sessions/s1": _session(repos["mine"]),
        f"/api/beads/claunch-aaaaa?{query}": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(),
    })
    assert _run(workspace_check, cwd=repos["mine"], **{"board-cwd": board}) == 0
    assert f"/api/beads/claunch-aaaaa?{query}" in client.asked


def test_explicit_board_lookup_failure_cannot_become_a_match(gate, repos):
    client = gate({
        "/api/sessions/s1": _session(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(),
    })
    assert _run(workspace_check, cwd=repos["mine"], **{"board-cwd": repos["mine"]}) == 2
    assert any("strict=1" in path for path in client.asked)


def test_explicit_board_without_issue_can_use_other_axes(gate, repos):
    gate({"/api/sessions/s1": _session(repos["mine"], issue=""),
          workspace_check.ROSTER_PATH: _sessions()})
    assert _run(workspace_check, cwd=repos["mine"], **{"board-cwd": repos["mine"]}) == 0


def test_explicit_no_issue_ignores_session_opening_issue(gate, repos):
    client = gate({"/api/sessions/s1": _session(repos["mine"]),
                   workspace_check.ROSTER_PATH: _sessions()})
    assert workspace_check.main(["workspace_check", "--cwd", str(repos["mine"]),
                                 "--no-issue"]) == 0
    assert not any(path.startswith("/api/beads/") for path in client.asked)


def test_explicit_board_lookup_failure_preserves_measured_mismatch(gate, repos):
    gate({
        "/api/sessions/s1": _session(repos["other"]),
        workspace_check.ROSTER_PATH: _sessions(),
    })
    assert _run(workspace_check, cwd=repos["mine"], **{"board-cwd": repos["mine"]}) == 1


def test_selected_worktree_is_scoped_to_issue_and_requires_occupancy(gate, repos, capsys):
    from urllib.parse import urlencode

    board = repos["other"]
    query = urlencode({"cwd": str(board), "strict": "1"})
    info = {**_session(board), "work_cwd": str(repos["worktree"]),
            "work_cwd_issue": "claunch-aaaaa", "work_board_cwd": str(board),
            "work_board_db": str(board / "board.db")}
    routes = {"/api/sessions/s1": info,
              f"/api/beads/claunch-aaaaa?{query}": {**_issue(board), "db": str(board / "board.db")},
              f"/api/beads/claunch-bbbbb?{query}": {**_issue(board), "db": str(board / "board.db")},
              workspace_check.ROSTER_PATH: _sessions()}
    client = gate(routes)
    assert _run(workspace_check, cwd=repos["worktree"], **{"board-cwd": board}) == 0
    assert "user selected this work location" in capsys.readouterr().out
    assert _run(workspace_check, cwd=repos["worktree"], issue="claunch-bbbbb",
                **{"board-cwd": board}) == 1
    client.routes[f"/api/beads/claunch-aaaaa?{query}"]["db"] = str(board / "other.db")
    assert _run(workspace_check, cwd=repos["worktree"], **{"board-cwd": board}) == 2
    client.routes[f"/api/beads/claunch-aaaaa?{query}"]["db"] = str(board / "board.db")
    other_query = urlencode({"cwd": str(repos["mine"]), "strict": "1"})
    client.routes[f"/api/beads/claunch-aaaaa?{other_query}"] = _issue(board)
    assert _run(workspace_check, cwd=repos["worktree"], **{"board-cwd": repos["mine"]}) == 1
    client.routes[workspace_check.ROSTER_PATH] = _sessions({"name": "s2", "status": "busy", "work_cwd_error": "missing"})
    assert _run(workspace_check, cwd=repos["worktree"], **{"board-cwd": board}) == 2
    del client.routes[workspace_check.ROSTER_PATH]
    assert _run(workspace_check, cwd=repos["worktree"], **{"board-cwd": board}) == 2


def test_invalid_selected_location_cannot_fall_back(gate, repos):
    from urllib.parse import urlencode

    board = repos["mine"]
    query = urlencode({"cwd": str(board), "strict": "1"})
    gate({"/api/sessions/s1": {**_session(board), "work_cwd_error": "branch changed"},
          "/api/beads/claunch-aaaaa": _issue(board),
          f"/api/beads/claunch-aaaaa?{query}": _issue(board),
          workspace_check.ROSTER_PATH: _sessions()})
    assert _run(workspace_check, cwd=board, **{"board-cwd": board}) == 2
    assert _run(workspace_check, cwd=board) == 2


def test_an_issue_in_another_repository_is_a_mismatch(gate, repos, capsys):
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["other"], name="gds6"),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 1
    out = capsys.readouterr().out
    assert "MISMATCH" in out and "issue" in out
    # Both sides named, because the person answering the approval has to see
    # which two directories were compared, not that a comparison failed.
    assert str(repos["other"]).lower() in out.lower()


def test_a_session_that_wandered_out_of_its_repository_is_a_mismatch(gate, repos, capsys):
    """Axis 2 stands on its own, with no issue in the round at all.

    This is the case an issueless round would otherwise have no check for:
    ``--no-issue`` sessions reach ``branch-setup`` by their own route, and the
    board axis has nothing to say about them.
    """
    gate({
        "/api/sessions/s1": _session(repos["mine"], issue=""),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["other"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["other"]) == 1
    out = capsys.readouterr().out
    assert "MISMATCH" in out and "session" in out


def _trees(path, owner="s1", co=()):
    """The shape ``GET /api/trees`` answers with (claunch-fnu6g A)."""
    return {"trees": [{"path": str(path), "owner": owner,
                       "co_writers": [{"session": c, "by": "user", "at": "t"} for c in co]}]}


def _loc(path):
    """A session's location record (``SessionDef.location``)."""
    return {"path": str(path), "source": "created", "at": "t"}


def _access(value, reason="location record (created)"):
    return {"access": value, "source": "default", "reason": reason}


def test_another_writable_session_in_the_same_linked_worktree_is_a_mismatch(gate, repos, capsys):
    """One working tree, one checked-out branch, two writers.

    The second session is placed by its **location record** and is a writer
    because the daemon's access answer says ``rw`` (claunch-fnu6g F). The
    line names the owner and the way in, so the person at the gate can act.
    """
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy",
             "location": _loc(repos["worktree"])},
            {"name": "s2", "cwd": str(repos["worktree"]), "status": "idle",
             "location": _loc(repos["worktree"])},
        ),
        workspace_check.TREES_PATH: _trees(repos["worktree"], owner="s1"),
        "/api/sessions/s2/access": _access("rw", "set by a person"),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 1
    out = capsys.readouterr().out
    assert "MISMATCH" in out and "occupancy" in out and "s2" in out
    assert "neither the owner nor a co-writer" in out
    assert "override" in out and "take over" in out


def test_a_co_writer_standing_here_is_still_a_second_writer(gate, repos, capsys):
    """A co-writer grant is permission to write in the tree, not to share it."""
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy",
             "location": _loc(repos["worktree"])},
            {"name": "s2", "cwd": str(repos["worktree"]), "status": "idle",
             "location": _loc(repos["worktree"])},
        ),
        workspace_check.TREES_PATH: _trees(repos["worktree"], owner="s1", co=("s2",)),
        "/api/sessions/s2/access": _access("rw", "co-writer grant"),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 1
    out = capsys.readouterr().out
    assert "[FAIL] occupancy" in out and "s2" in out
    assert "neither the owner nor a co-writer" not in out


def test_the_display_work_cwd_is_not_the_judgement(gate, repos, capsys):
    """``work_cwd`` is an inference (the transcript's last cwd, and a branch
    prefix match); it warns, and it does not place a session here
    (claunch-fnu6g F, claunch-uw23d)."""
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"},
            {"name": "occ-other", "cwd": str(repos["mine"]), "status": "idle",
             "work_cwd": str(repos["worktree"])},
        ),
        workspace_check.TREES_PATH: _trees(repos["worktree"], owner="s1"),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    out = capsys.readouterr().out
    assert "[ok  ] occupancy" in out and "occ-other" not in out


def test_a_session_whose_location_record_is_the_worktree_occupies_it(gate, repos, capsys):
    """The record says where a session works, even when its ``cwd`` says
    otherwise: spawn/branch-setup/migrate write it."""
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"},
            {"name": "occ-other", "cwd": str(repos["mine"]), "status": "idle",
             "location": _loc(repos["worktree"])},
        ),
        workspace_check.TREES_PATH: _trees(repos["worktree"], owner="s1"),
        "/api/sessions/occ-other/access": _access("rw"),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 1
    out = capsys.readouterr().out
    assert "occupancy" in out and "occ-other" in out


def test_an_exited_session_does_not_occupy_a_worktree(gate, repos, capsys):
    """A session that has ended is not standing anywhere.

    Session records outlive their processes -- this machine's list carried 739
    rows when the tool was written, most of them ``exited`` -- so counting
    every row would make every reused worktree a mismatch.
    """
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"},
            {"name": "s0", "cwd": str(repos["worktree"]), "status": "exited",
             "location": _loc(repos["worktree"])},
        ),
        workspace_check.TREES_PATH: _trees(repos["worktree"], owner="s1"),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    assert "MATCH" in capsys.readouterr().out


def test_the_main_checkout_is_not_judged_on_occupancy(gate, repos, capsys):
    """Sessions share the main checkout routinely, and ``branch-setup`` knows.

    That step's own text cuts a worktree when the checkout is shared. Failing
    the round here would stop what the workflow already handles a step later.
    """
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["mine"]), "status": "busy"},
            {"name": "s2", "cwd": str(repos["mine"]), "status": "busy"},
        ),
    })
    assert _run(workspace_check, cwd=repos["mine"]) == 0
    out = capsys.readouterr().out
    assert "MATCH" in out
    assert "[?   ] occupancy" in out


def test_a_reviewer_child_stands_here_read_only(gate, repos, capsys):
    """``reviewer-ensure`` stands its reviewer in the worker's worktree.

    The role used to be an exception written into this axis; it is now the
    access record -- the daemon resolves ``reviewer`` to ``ro``
    (tree_access.default_access), and this axis counts writers only
    (claunch-fnu6g F). The pass still names it, so a reader can tell "nobody
    here" from "only a reader here".
    """
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"},
            {"name": "s2", "cwd": str(repos["worktree"]), "status": "idle",
             "parent": "s1", "location": _loc(repos["worktree"])},
        ),
        workspace_check.TREES_PATH: _trees(repos["worktree"], owner="s1"),
        "/api/sessions/s2/access": _access("ro", "mesh role reviewer"),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    out = capsys.readouterr().out
    assert "MATCH" in out
    assert "[ok  ] occupancy" in out and "s2" in out and "read-only" in out


def test_a_quick_fork_standing_here_is_not_a_writer(gate, repos, capsys):
    """A session's own quick-fork left idle in the tree is ``ro`` by the
    daemon's answer -- ``default_access`` resolves ``quick_fork_of`` to
    ``ro`` -- so it is a reader and the axis passes (claunch-vzqck).

    The answer is asked for, not assumed from the row: the start check reads
    the same ``/access`` answer, and a person can flip one to ``rw``
    (claunch-fnu6g F rework, review of 880e8192a).
    """
    client = gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"},
            {"name": "s2", "cwd": str(repos["worktree"]), "status": "idle",
             "quick_fork_of": "s1", "location": _loc(repos["worktree"])},
        ),
        workspace_check.TREES_PATH: _trees(repos["worktree"], owner="s1"),
        "/api/sessions/s2/access": _access("ro", "quick-fork"),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    out = capsys.readouterr().out
    assert "[ok  ] occupancy" in out and "quick-fork of s1" in out
    assert "/api/sessions/s2/access" in client.asked


def test_a_quick_fork_a_person_made_rw_is_a_writer(gate, repos, capsys):
    """Pins the started-check agreement: ``resolve_access`` puts a person's
    explicit access ahead of the quick-fork default, and the start check reads
    that answer -- so this axis must count the same session as a writer, or the
    two disagree about one session. Before this test the axis short-circuited
    on ``quick_fork_of`` and never asked, so this case passed as ``ok``
    (claunch-fnu6g F rework, review of 880e8192a)."""
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"},
            {"name": "s2", "cwd": str(repos["worktree"]), "status": "idle",
             "quick_fork_of": "s1", "location": _loc(repos["worktree"])},
        ),
        workspace_check.TREES_PATH: _trees(repos["worktree"], owner="s1"),
        "/api/sessions/s2/access": _access("rw", "set by a person"),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 1
    out = capsys.readouterr().out
    assert "[FAIL] occupancy" in out and "s2" in out


def test_no_ownership_record_is_a_pass_that_says_it_was_not_judged(gate, repos, capsys):
    """No tree record (a daemon that has not backfilled, a record not yet
    written): the axis passes, and the line says the occupancy was **not
    judged** -- "passed" and "could not judge" must read differently to the
    person at the gate (claunch-fnu6g F, d-recordless A)."""
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"},
            {"name": "s2", "cwd": str(repos["worktree"]), "status": "idle",
             "location": _loc(repos["worktree"])},
        ),
        workspace_check.TREES_PATH: {"trees": []},
        "/api/sessions/s2/access": _access("rw"),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    out = capsys.readouterr().out
    assert "[ok  ] occupancy" in out and "no ownership record" in out and "s2" in out


def test_an_unreadable_tree_record_cannot_be_judged(gate, repos, capsys):
    """Without the records the axis has no verdict -- ``?`` and exit 2, which
    a run cannot walk past."""
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
        workspace_check.TREES_PATH: workspace_check.daemon_client.DaemonClientError(
            "trees timed out"),
    })
    # One axis going quiet is not the check failing (see the module
    # docstring): the line says it, and the exit code comes from the axes that
    # spoke. ``cli_workspace`` reads ``ok`` directly and still refuses.
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    out = capsys.readouterr().out
    assert "[?   ] occupancy" in out and "cannot read the tree records" in out


def test_an_unreadable_access_record_cannot_be_judged(gate, repos, capsys):
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"},
            {"name": "s2", "cwd": str(repos["worktree"]), "status": "idle",
             "location": _loc(repos["worktree"])},
        ),
        workspace_check.TREES_PATH: _trees(repos["worktree"], owner="s1"),
        "/api/sessions/s2/access": workspace_check.daemon_client.DaemonClientError(
            "access timed out"),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    out = capsys.readouterr().out
    assert "[?   ] occupancy" in out and "cannot read the access record of s2" in out
def _occupancy(monkeypatch, routes, here, *, strict):
    """Call the axis directly -- ``strict_unknown`` is what ``cli_workspace``
    passes before a write, and the gate under test does not."""
    monkeypatch.setattr(workspace_check, "is_linked_worktree", lambda path: True)
    client = _FakeClient({workspace_check.TREES_PATH: {"trees": []}, **routes})
    return workspace_check.occupancy_axis(client, "s1", str(here),
                                          strict_unknown=strict), client


def test_strict_refuses_a_session_it_cannot_place(monkeypatch, repos):
    """Pins the pin's own branch: ``cli_workspace`` answers a write with this
    axis' ``ok``, so a session whose only location evidence is a broken
    ``work_cwd`` must come back as no verdict, not as a clearance. Before the
    F rewrite this was the ``strict_unknown`` path of the work_cwd comparison;
    the rewrite kept the branch and this test is what holds it
    (claunch-fnu6g F)."""
    axis, _ = _occupancy(monkeypatch, {workspace_check.ROSTER_PATH: _sessions(
        {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"},
        {"name": "s2", "cwd": str(repos["other"]), "status": "idle",
         "work_cwd_error": "transcript is gone"},
    )}, repos["worktree"], strict=True)
    assert axis.ok is None
    assert "cannot place s2" in axis.detail and "transcript is gone" in axis.detail


def test_strict_keeps_judging_when_a_location_record_places_the_session(monkeypatch, repos):
    """Pins the boundary of the branch above: a broken ``work_cwd`` next to a
    valid location record is not a reason to stop -- the record does the
    placing, and the session is not here. Without this test the strict branch
    could widen into "any ``work_cwd_error`` blocks", which would refuse
    writes in every worktree that has one stale transcript."""
    axis, client = _occupancy(monkeypatch, {
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"},
            {"name": "s2", "cwd": str(repos["other"]), "status": "idle",
             "location": _loc(repos["other"]), "work_cwd_error": "transcript is gone"},
        ),
        workspace_check.TREES_PATH: _trees(repos["worktree"], owner="s1"),
    }, repos["worktree"], strict=True)
    assert axis.ok is True
    assert "cannot place" not in axis.detail
    assert workspace_check.TREES_PATH in client.asked


def test_strict_refuses_a_recordless_tree_while_a_writer_stands_here(monkeypatch, repos):
    """Pins where the general gate and the pre-write pin part: no owner record,
    and an ``rw`` session placed here by its location record. The general gate
    passes and says it was not judged (d-recordless A, parent condition 1) --
    before this test the pin did the same, letting ``workspace activate``
    through with a writer standing there. The pin now answers no verdict:
    "a writer stands here and no record names an owner" is not a confirmed
    clearance (claunch-fnu6g F rework, review of 880e8192a)."""
    routes = {
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"},
            {"name": "s2", "cwd": str(repos["worktree"]), "status": "idle",
             "location": _loc(repos["worktree"])},
        ),
        "/api/sessions/s2/access": _access("rw"),
    }
    strict_axis, _ = _occupancy(monkeypatch, routes, repos["worktree"], strict=True)
    assert strict_axis.ok is None
    assert "no ownership record" in strict_axis.detail and "s2" in strict_axis.detail
    assert "could not be confirmed" in strict_axis.detail
    loose_axis, _ = _occupancy(monkeypatch, routes, repos["worktree"], strict=False)
    assert loose_axis.ok is True
    assert "no ownership record" in loose_axis.detail and "s2" in loose_axis.detail


def test_an_unreadable_issue_does_not_sink_a_round_the_other_axes_pass(gate, repos, capsys):
    """One axis going quiet is not the same as the check failing.

    The exit code comes from the axes that spoke. What the output must still
    carry is that the board axis said nothing, so a reader can tell a
    three-axis pass from a one-axis pass.
    """
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": workspace_check.daemon_client.DaemonClientError(
            "br show claunch-aaaaa --json failed (3): ISSUE_NOT_FOUND"
        ),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    out = capsys.readouterr().out
    assert "[?   ] issue" in out and "ISSUE_NOT_FOUND" in out


def test_an_issue_that_contradicts_itself_is_unmeasurable_rather_than_decided(gate, repos, capsys):
    """Two sources, no winner.

    The workspace name and the board that minted the issue normally point at
    the same directory. When they do not, the record itself is wrong, and
    picking one of them would turn a thing a person has to read into a
    verdict nobody checked.
    """
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"], board=str(repos["other"])),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    out = capsys.readouterr().out
    assert "[?   ] issue" in out and "contradicts itself" in out


def test_the_long_path_prefix_is_taken_off_before_comparing(gate, repos, capsys):
    """``br`` records ``source_repo_path`` through ``\\\\?\\``.

    Measured on this machine: ``\\\\?\\F:\\works\\claude-launcher``. Git and
    the daemon both answer without the prefix, so leaving it on makes every
    round a mismatch against its own repository.
    """
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(
            repos["mine"], known=False, board="\\\\?\\" + str(repos["mine"])
        ),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    assert "[ok  ] issue" in capsys.readouterr().out


#: ``source_repo_path`` in the shape another machine's ``br`` writes it --
#: 1351 of 3087 rows on the claunch board carry ``\\?\F:\works\claude-launcher``
#: (claunch-workspace-check-issue-axis-fails-on-foreign-sour-tgvri, 11-13
#: comment). That real path IS a directory on the Windows host that minted
#: those rows, where the suite also runs, so the constant keeps the shape
#: (long-path prefix, drive letter) but names a directory no host has.
FOREIGN_BOARD = "\\\\?\\F:\\no-such-machine-tgvri\\claude-launcher"


def _foreign(board: str) -> str:
    """Skip, not fail, on a host where ``board`` happens to be a directory.

    The tests below are about a path that is *not* a directory here; on a host
    where it is one, they would measure the other branch of ``_local_dir``.
    """
    bare = board[len("\\\\?\\"):] if board.startswith("\\\\?\\") else board
    if os.path.isabs(bare) and os.path.isdir(bare):
        pytest.skip(f"{bare} is a directory on this host")
    return board


@pytest.mark.parametrize("board", [
    FOREIGN_BOARD,
    # A POSIX-shaped path that is no directory on this machine: the same
    # question on the other side of the shared board.
    "/no/such/machine/works/claunch",
])
def test_issue_axis_foreign_source_path_is_unmeasurable(gate, repos, capsys, board):
    """A board path that is not a directory here is no evidence about here.

    Before the fix the Windows spelling went through ``realpath`` as a
    relative path, got glued onto the working directory, and the axis
    FAILed every round on 44% of the board while the other two axes said ok
    (claunch-workspace-check-issue-axis-fails-on-foreign-sour-tgvri).
    """
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"], name="elsewhere", known=False, board=_foreign(board)),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    out = capsys.readouterr().out
    assert "[?   ] issue" in out and "not a directory on this machine" in out
    assert "[FAIL]" not in out and "MATCH" in out
    assert out.count("[ok  ]") == 2


def test_issue_axis_foreign_source_path_defers_to_the_registered_workspace(gate, repos, capsys):
    """With a registered workspace beside a foreign board path, the workspace decides.

    The foreign path is dropped as a candidate, so it neither contradicts the
    workspace nor makes the axis unmeasurable.
    """
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"], board=_foreign(FOREIGN_BOARD)),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    assert "[ok  ] issue" in capsys.readouterr().out


def test_issue_axis_local_source_path_mismatch_still_fails(gate, repos, capsys):
    """The regression side: a board path that *is* a directory here is compared.

    ``other`` exists on this machine and is a different repository, so the
    axis still says no and the check exits 1.
    """
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["other"], name="gds6", known=False),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 1
    out = capsys.readouterr().out
    assert "[FAIL] issue" in out and "MISMATCH:" in out


def test_issue_axis_foreign_source_path_with_nothing_else_is_exit_2(gate, repos, capsys):
    """All three unmeasurable stays ``2``: the foreign path adds no verdict.

    No session record and the main checkout (occupancy not judged), with the
    only issue evidence a foreign board path.
    """
    gate({
        "/api/sessions/s1": workspace_check.daemon_client.DaemonClientError("no record"),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"], name="elsewhere", known=False,
                                           board=_foreign(FOREIGN_BOARD)),
        workspace_check.ROSTER_PATH: _sessions(),
    })
    assert _run(workspace_check, cwd=repos["mine"], issue="claunch-aaaaa") == 2
    out = capsys.readouterr().out
    assert "[?   ] issue" in out and "not a directory on this machine" in out
    assert "[?   ] session" in out and "[?   ] occupancy" in out
    assert "cannot tell" in out


def _minted_by_embedded_board(db, *, workspace="", known=False, registered_at=None, board=""):
    """An issue the embedded board minted: a db path, and what it declares.

    This is every issue this machine's board carries -- ``br`` records no
    ``source_repo_path`` here and the description has no workspace frontmatter
    -- and it is what the two real rounds in claunch-iv1ad looked like from
    the gate's side.
    """
    payload = _issue(registered_at or "", name=workspace, known=known, board=board)
    payload["workspaces"] = (
        [{"name": workspace, "path": str(registered_at)}] if registered_at and workspace else []
    )
    payload["db"] = db
    return payload


def test_issue_axis_derives_the_repository_from_the_board_database(gate, repos, capsys):
    """The board's own path says which repository the round belongs to.

    The round stands in a linked worktree of ``mine`` while the board answers
    with ``mine/.beads/beads.db`` -- the shape this repository really has.
    Compared after normalisation the two are the same repository, so the axis
    measures instead of leaving the round to a person (claunch-iv1ad).
    """
    assert workspace_check.is_linked_worktree(str(repos["worktree"])) is True
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _minted_by_embedded_board(
            str(repos["mine"] / ".beads" / "beads.db")),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    out = capsys.readouterr().out
    assert "[ok  ] issue" in out
    # The reader has to know the value was derived, not declared: both
    # declared sources were empty.
    assert "derived from the board database" in out


def test_issue_axis_does_not_derive_while_a_declared_source_is_present(gate, repos, capsys):
    """A declared workspace keeps the axis as it was, derivation aside.

    The path above ``.beads`` names ``mine``, but the issue declares the
    ``gds6`` workspace, registered at ``other``. A second, contradicting
    source must not be allowed to settle that: the axis stays a mismatch
    (claunch-iv1ad, parent condition b).
    """
    gate({
        "/api/sessions/s1": _session(repos["other"]),
        "/api/beads/claunch-aaaaa": _minted_by_embedded_board(
            str(repos["mine"] / ".beads" / "beads.db"),
            workspace="gds6", known=True, registered_at=repos["other"]),
        workspace_check.ROSTER_PATH: _sessions(),
    })
    assert _run(workspace_check, cwd=repos["mine"]) == 1
    out = capsys.readouterr().out
    assert "[FAIL] issue" in out
    assert "derived from the board database" not in out


def test_issue_axis_does_not_derive_from_a_directory_that_is_not_a_repository(gate, repos, capsys):
    """A ``.beads`` above nothing is not evidence of a repository.

    A nested board (``<repo>/sub/.beads``) and a board a person pointed at
    some other directory both put a ``.beads`` somewhere a repository is not.
    Deriving there would report a wrong repository as ``ok``, so the axis
    stays unmeasured and ``--board-cwd`` with an issue still exits 2
    (claunch-iv1ad completion criterion 2).
    """
    sub = repos["mine"] / "sub"
    (sub / ".beads").mkdir(parents=True)
    query = urlencode({"cwd": str(repos["mine"]), "strict": "1"})
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _minted_by_embedded_board(str(sub / ".beads" / "beads.db")),
        f"/api/beads/claunch-aaaaa?{query}": _minted_by_embedded_board(str(sub / ".beads" / "beads.db")),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["worktree"], **{"board-cwd": repos["mine"]}) == 2
    out = capsys.readouterr().out
    assert "[?   ] issue" in out and "nothing to compare against" in out
    assert "cannot tell" in out
    # Without the board argument the same unmeasured axis leaves the verdict
    # to the two axes that did speak.
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    assert "MATCH" in capsys.readouterr().out


def test_issue_axis_derived_repository_still_mismatches_elsewhere(gate, repos, capsys):
    """A derived repository is compared, not assumed: elsewhere is a failure."""
    gate({
        "/api/sessions/s1": _session(repos["other"]),
        "/api/beads/claunch-aaaaa": _minted_by_embedded_board(
            str(repos["mine"] / ".beads" / "beads.db")),
        workspace_check.ROSTER_PATH: _sessions(),
    })
    assert _run(workspace_check, cwd=repos["other"]) == 1
    out = capsys.readouterr().out
    assert "[FAIL] issue" in out and "derived from the board database" in out


def test_an_unregistered_workspace_name_falls_back_to_the_board(gate, repos, capsys):
    """``workspace_known: false`` means the name resolves to no path here.

    A name that cannot be turned into a directory is not evidence about a
    directory, so the axis uses the one source that is still a path.
    """
    gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"], name="elsewhere", known=False),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    assert "the board that minted it" in capsys.readouterr().out


def test_nothing_measurable_cannot_tell(gate, repos, capsys):
    """No issue, no session record, no repository: the location is unjudged.

    ``2`` rather than ``0`` is the whole point of the code existing. The
    workflow sends it to the same human approval a mismatch goes to, because
    a location nobody could measure is not a location anybody approved.
    """
    gate({
        "/api/sessions/": workspace_check.daemon_client.DaemonClientError("no name"),
        workspace_check.ROSTER_PATH: _sessions(),
    })
    assert workspace_check.main(
        ["workspace_check.py", "--session", "", "--issue", "", "--cwd", str(repos["mine"].parent)]
    ) == 2
    out = capsys.readouterr().out
    assert "cannot tell" in out
    assert "not the same as judged correct" in out


def test_an_unreachable_daemon_cannot_tell(gate, repos, capsys):
    """Every axis but git's part of it is read off the daemon.

    Without it there is no issue, no session record and no session list, so
    the tool has no opinion -- and says so rather than passing the round on
    the strength of the one thing it could still see.
    """
    gate({}, client=False)
    assert _run(workspace_check, cwd=repos["worktree"]) == 2
    assert "cannot tell" in capsys.readouterr().out


def test_the_check_never_starts_a_daemon(gate, repos, monkeypatch):
    """``connect``, not ``ensure_running`` -- the rule ``keepalive_check`` set.

    A gate that starts a daemon changes the machine in order to answer a
    question about it, and a daemon that was not running had no session list
    worth reading anyway.
    """
    gate({}, client=False)

    def boom(*a, **k):
        raise AssertionError("the check started a daemon")

    monkeypatch.setattr(workspace_check.daemon_client, "ensure_running", boom)
    assert _run(workspace_check, cwd=repos["worktree"]) == 2


def test_a_directory_git_does_not_claim_is_reported_rather_than_guessed(gate, repos, capsys):
    """Outside a repository there is nothing to compare, and the line says so."""
    gate({
        "/api/sessions/s1": _session(repos["mine"], issue=""),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["mine"].parent) == 2
    out = capsys.readouterr().out
    assert "git does not claim this directory" in out


def test_an_explicit_issue_wins_over_the_session_record(gate, repos):
    """``--issue`` is how a round with a different main issue is checked.

    The session record carries the issue the daemon registered at creation; a
    revisit round's main issue is the next one off the queue, and ``intake``
    is where that is decided. The gate has to be able to be told.
    """
    client = gate({
        "/api/sessions/s1": _session(repos["mine"], issue="claunch-aaaaa"),
        "/api/beads/claunch-bbbbb": _issue(repos["mine"]),
        workspace_check.ROSTER_PATH: _sessions({"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["worktree"], issue="claunch-bbbbb") == 0
    assert "/api/beads/claunch-aaaaa" not in client.asked


@pytest.mark.parametrize("command", ["workspace", "ws"])
@pytest.mark.parametrize("verdict", [0, 1, 2])
def test_cli_checks_an_external_workspace(command, verdict, gate, repos, monkeypatch, capsys):
    """The installed command keeps verdicts and needs no tools/ in the target."""
    target = repos["mine"]
    assert not (target / "tools" / "workspace_check.py").exists()
    client = gate({
        "/api/sessions/explicit-session": _session(repos["mine"]),
        "/api/beads/explicit-issue": _issue(repos["other"] if verdict == 1 else target),
    }, client=verdict != 2)
    monkeypatch.chdir(repos["other"])

    def cannot_start(*args, **kwargs):
        raise AssertionError("a location check must not start a daemon")

    monkeypatch.setattr(workspace_check.daemon_client, "ensure_running", cannot_start)
    code = cli.main([
        command, "check", "--cwd", str(target),
        "--session", "explicit-session", "--issue", "explicit-issue",
    ])
    assert code == verdict
    out = capsys.readouterr().out
    assert f"standing in: {workspace_check._norm(str(target))}" in out
    assert {0: "MATCH:", 1: "MISMATCH:", 2: "cannot tell:"}[verdict] in out
    if client:
        assert "/api/beads/explicit-issue" in client.asked
        assert "/api/sessions/explicit-session" in client.asked


def test_cli_defaults_to_session_environment_and_current_directory(gate, repos, monkeypatch):
    client = gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/beads/claunch-aaaaa": _issue(repos["mine"]),
    })
    monkeypatch.chdir(repos["mine"])
    assert cli.main(["workspace", "check"]) == 0
    assert "/api/beads/claunch-aaaaa" in client.asked


def test_cli_help_runs_outside_the_launcher_checkout(tmp_path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    proc = subprocess.run(
        [sys.executable, "-m", "claude_launcher.cli", "workspace", "check", "--help"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    for option in ("--session", "--issue", "--cwd", "--board-cwd"):
        assert option in proc.stdout


# --------------------------------------------------------------------------- #
# --from-run: the arguments a v2 probe cannot spell (claunch-1uvx5.5)
# --------------------------------------------------------------------------- #
def _ns(*argv):
    import argparse

    ap = argparse.ArgumentParser()
    workspace_check.add_arguments(ap)
    return ap.parse_args(list(argv))


def test_from_run_reads_the_location_and_the_claim():
    import json

    args = _ns("--from-run")
    env = {workspace_check.RUN_MOVE_ENV: json.dumps({"worktree": "/w", "board_cwd": "/b"}),
           workspace_check.RUN_CLAIM_ENV: json.dumps({"issue": "claunch-aaaaa"})}
    assert workspace_check.apply_run_data(args, env) is None
    assert (args.cwd, args.board_cwd, args.issue, args.no_issue) == (
        "/w", "/b", "claunch-aaaaa", False)


def test_from_run_without_a_move_or_an_issue_is_here_and_no_issue():
    import json

    args = _ns("--from-run")
    env = {workspace_check.RUN_MOVE_ENV: json.dumps({"worktree": None}),
           workspace_check.RUN_CLAIM_ENV: json.dumps({"issue": None})}
    assert workspace_check.apply_run_data(args, env) is None
    assert (args.cwd, args.board_cwd, args.issue, args.no_issue) == ("", "", "", True)


def test_from_run_leaves_explicit_arguments_alone():
    import json

    args = _ns("--from-run", "--cwd", "/mine", "--issue", "claunch-bbbbb")
    env = {workspace_check.RUN_MOVE_ENV: json.dumps({"worktree": "/w", "board_cwd": "/b"}),
           workspace_check.RUN_CLAIM_ENV: json.dumps({"issue": "claunch-aaaaa"})}
    assert workspace_check.apply_run_data(args, env) is None
    assert (args.cwd, args.board_cwd, args.issue) == ("/mine", "", "claunch-bbbbb")


def test_from_run_with_unreadable_data_cannot_tell(monkeypatch, capsys):
    monkeypatch.setenv(workspace_check.RUN_MOVE_ENV, "{not json")
    assert workspace_check.check(_ns("--from-run")) == 2
    assert "cannot tell: --from-run" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# An issue id that is not a path segment (claunch-1wjgd)
# --------------------------------------------------------------------------- #

@pytest.fixture
def live_daemon():
    """A real socket that answers 404 to every read and records the paths.

    The crash this pins happened inside ``urllib`` before the request left the
    process: ``http.client._validate_path`` rejects any path matching
    ``[\\x00-\\x20\\x7f]`` with ``InvalidURL``, which is not a
    ``DaemonClientError`` and so escaped the gate. Only the real transport
    reproduces that, which is why this fixture spends a port.
    """
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            body = b'{"error": "no such issue"}'
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = daemon_client.DaemonClient(
        f"http://127.0.0.1:{server.server_address[1]}", "test-token")
    try:
        yield seen, client
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    "issue_id",
    [
        "claunch-09gbf — status in_progress, external-ref claunch",
        "claunch-09gbf\nstatus in_progress",
        "claunch-09gbf\x00status",
    ],
    ids=["space", "newline", "nul"],
)
def test_an_issue_id_that_is_not_a_path_segment_cannot_crash_the_check(
        gate, monkeypatch, repos, capsys, live_daemon, issue_id):
    """The measured failure: a round put a description in ``data.claim.issue``.

    ``--from-run`` reads that value verbatim, the gate built
    ``/api/beads/<that text>``, and ``urllib`` raised ``InvalidURL`` -- an
    exception the axis does not catch -- so the probe died with a traceback
    instead of reporting "cannot tell" (claunch-1wjgd).
    """
    seen, client = live_daemon
    gate({}, client=False)
    monkeypatch.setattr(workspace_check.daemon_client, "connect", lambda: client)

    assert _run(workspace_check, cwd=repos["worktree"], issue=issue_id) == 2

    captured = capsys.readouterr()
    assert "[?   ] issue" in captured.out
    assert "cannot read" in captured.out
    assert "Traceback" not in captured.out + captured.err
    # The id went out as one path segment: percent-encoded, never raw.
    assert any(path.endswith("/api/beads/" + quote(issue_id, safe="")) for path in seen), seen


def test_an_empty_issue_id_is_unmeasurable_not_a_crash(gate, repos, capsys):
    """An empty id is the one case the axis already answered -- keep it that way."""
    gate({
        "/api/sessions/s1": _session(repos["mine"], issue=""),
        workspace_check.ROSTER_PATH: _sessions(
            {"name": "s1", "cwd": str(repos["worktree"]), "status": "busy"}),
    })
    assert _run(workspace_check, cwd=repos["worktree"]) == 0
    out = capsys.readouterr().out
    assert "[?   ] issue" in out and "no issue id" in out


def test_a_normal_issue_id_still_reaches_the_daemon_as_written(gate, repos):
    """The regression half: encoding must not change an id the board accepts.

    Dots and hyphens are safe in a path segment, so ``quote(safe="")`` must
    leave them alone -- the daemon's route sees exactly the id it saw before.
    """
    client = gate({"/api/beads/claunch-3j2lj.1": _issue(repos["mine"])})
    here = str(repos["mine"])
    axis = workspace_check.issue_axis(
        client, "claunch-3j2lj.1", workspace_check.repo_of(here))
    assert axis.ok is True
    assert client.asked == ["/api/beads/claunch-3j2lj.1"]


# --------------------------------------------------------------------------- #
# A session name that is not a path segment (claunch-1wjgd.1)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "session",
    ["a b", "a\nb", "a\x00b"],
    ids=["space", "newline", "nul"],
)
def test_a_session_name_that_is_not_a_path_segment_cannot_crash_the_check(
        gate, monkeypatch, repos, capsys, live_daemon, session):
    """``--session`` reaches the same unencoded path the issue axis did.

    ``--session`` is a user flag (``$CLAUNCH_SESSION`` too), so a value with a
    space or a control character is caller error -- but the gate's job is to
    report that it could not measure, not to die with ``InvalidURL``. Three
    routes build ``/api/sessions/<name>``: the issue fallback and the saved
    work-location read in ``main``, and ``session_axis`` (claunch-1wjgd.1).
    """
    seen, client = live_daemon
    gate({}, client=False)
    monkeypatch.setattr(workspace_check.daemon_client, "connect", lambda: client)

    assert _run(workspace_check, cwd=repos["worktree"], session=session) == 2

    captured = capsys.readouterr()
    assert "[?   ] session" in captured.out
    assert "cannot read" in captured.out
    assert "Traceback" not in captured.out + captured.err
    encoded = "/api/sessions/" + quote(session, safe="")
    assert any(path == encoded for path in seen), seen


def test_the_session_axis_sends_the_name_as_one_path_segment(gate, repos):
    """Axis level: the encoded route is what reaches the daemon, and it judges."""
    name = "s1 has a space"
    route = "/api/sessions/" + quote(name, safe="")
    client = gate({route: _session(repos["mine"])})
    here = str(repos["mine"])
    axis = workspace_check.session_axis(client, name, workspace_check.repo_of(here))
    assert axis.ok is True
    assert client.asked == [route]


def test_the_access_axis_sends_the_name_as_one_path_segment(gate):
    """``ACCESS_PATH.format(name=...)`` builds the same path -- encode it too."""
    name = "s1 has a space"
    route = "/api/sessions/" + quote(name, safe="") + "/access"
    client = gate({route: {"access": "rw", "reason": "explicit grant",
                           "source": "explicit"}})
    assert workspace_check._access_of(client, name) == (True, "explicit grant")
    assert client.asked == [route]


def test_a_normal_session_name_still_reaches_the_daemon_as_written(gate, repos):
    """The regression half for sessions: ordinary names are unchanged."""
    client = gate({
        "/api/sessions/s1": _session(repos["mine"]),
        "/api/sessions/s1/access": {"access": "ro", "reason": "default access",
                                    "source": "default"},
    })
    here = str(repos["mine"])
    axis = workspace_check.session_axis(client, "s1", workspace_check.repo_of(here))
    assert axis.ok is True
    assert workspace_check._access_of(client, "s1")[0] is False
    assert client.asked == ["/api/sessions/s1", "/api/sessions/s1/access"]
