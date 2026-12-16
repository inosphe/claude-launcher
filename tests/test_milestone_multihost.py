"""A milestone's scopes on several hosts (claunch-u5ql1).

Two clones of one bare remote stand for two machines: the scheduler's clone
(the integration branch, D06) and a worker's clone (D09) whose commits the
scheduler has never seen. The worker publishes its result to the remote's
scope branch; the scheduler's integrate fetches that branch and merges only
the exact SHA it was told. Same-clone integrate (a worker on the scheduler's
machine) is the existing tests/test_milestone.py and is not touched.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from claude_launcher import cli_milestone, milestone
from test_milestone import NAME, PLANNER, git, milestone_board

BRANCH = PLANNER["integration_branch"]

#: A candidate test that passes on every host. ``integrate`` runs it with
#: ``shell=True``, which is cmd.exe on Windows: a bare ``true`` resolves only
#: when Git's usr/bin is on PATH, and the sweep runner's PATH does not carry it
#: (sweep 497592a6: both merging tests read ``failed``). test_milestone.py
#: passes the same interpreter-based form through its ``_py("pass")`` helper.
PASS = f'"{sys.executable}" -c "pass"'


def _commit(cwd: Path, name: str, msg: str) -> str:
    (cwd / name).write_text(msg + "\n", encoding="utf-8")
    git(cwd, "add", name)
    git(cwd, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg)
    return git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def hosts(tmp_path):
    """``{bare, sched, wt, worker, planner}``: the scheduler's clone with its
    integration worktree ``wt``, and a separate worker clone."""
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(bare)], check=True)
    sched = tmp_path / "d06"
    subprocess.run(["git", "clone", "-q", str(bare), str(sched)], check=True,
                   capture_output=True)
    git(sched, "checkout", "-q", "-b", "master")
    _commit(sched, "base.txt", "base")
    git(sched, "push", "-q", "origin", "master")
    planner = {**PLANNER, "repo": str(sched)}
    wt = tmp_path / "integration"
    milestone.ensure_worktree(planner, str(wt))
    head = git(wt, "rev-parse", "HEAD")
    # the scheduler publishes its integration branch so another host can start there
    milestone.publish(planner, str(wt), BRANCH, integration=True)
    worker = tmp_path / "d09"
    subprocess.run(["git", "clone", "-q", "-b", BRANCH, str(bare), str(worker)],
                   check=True, capture_output=True)
    git(worker, "checkout", "-q", "-b", "scope/s1")
    return {"bare": bare, "sched": sched, "wt": wt, "worker": worker,
            "planner": planner, "head": head}


def _board():
    return milestone_board(planner=PLANNER)


def test_a_result_from_another_clone_comes_in_by_push_and_exact_fetch(hosts):
    sha = _commit(hosts["worker"], "s1.txt", "scope s1")
    out = milestone.publish(hosts["planner"], str(hosts["worker"]), "scope/s1")
    assert out["ref"] == f"{sha} @ origin/scope/s1"
    assert out["line"] == f"OK {sha} @ origin/scope/s1 (pushed)"
    # the scheduler's clone has never seen the worker's commit
    assert subprocess.run(["git", "-C", str(hosts["wt"]), "cat-file", "-e", f"{sha}^{{commit}}"],
                          capture_output=True).returncode != 0
    b = _board()
    got = milestone.integrate(b, NAME, "s1", worktree=str(hosts["wt"]), branch=BRANCH,
                              worker_sha=sha, base_sha=hosts["head"], test_cmd=PASS,
                              worker_ref="scope/s1", remote="origin")
    assert got["result"] == "merged" and got["worker"] == sha
    assert got["fetched"] == f"OK {sha} @ origin/scope/s1 (exact)"
    merged = [c for c in b.rows["s1"]["comments"] if c.startswith(milestone.MERGED)][0]
    assert f"- fetched: OK {sha} @ origin/scope/s1 (exact)" in merged
    assert git(hosts["wt"], "rev-parse", "HEAD") == got["merge"]


def test_without_the_scope_branch_the_unseen_commit_is_refused_as_before(hosts):
    sha = _commit(hosts["worker"], "s1.txt", "scope s1")
    milestone.publish(hosts["planner"], str(hosts["worker"]), "scope/s1")
    with pytest.raises(milestone.MilestoneError, match="no such commit"):
        milestone.integrate(_board(), NAME, "s1", worktree=str(hosts["wt"]), branch=BRANCH,
                            worker_sha=sha, base_sha=hosts["head"], test_cmd=PASS)


def test_a_tip_that_moved_after_the_report_is_refused_and_nothing_is_written(hosts):
    first = _commit(hosts["worker"], "s1.txt", "scope s1")
    milestone.publish(hosts["planner"], str(hosts["worker"]), "scope/s1")
    later = _commit(hosts["worker"], "s1b.txt", "scope s1 more")
    milestone.publish(hosts["planner"], str(hosts["worker"]), "scope/s1")
    b = _board()
    before = git(hosts["wt"], "rev-parse", "HEAD")
    with pytest.raises(milestone.MilestoneError) as exc:
        milestone.integrate(b, NAME, "s1", worktree=str(hosts["wt"]), branch=BRANCH,
                            worker_sha=first, base_sha=hosts["head"], test_cmd=PASS,
                            worker_ref="scope/s1")
    assert f"NOT FOUND {first} @ origin/scope/s1 (fetched {later})" in str(exc.value)
    assert git(hosts["wt"], "rev-parse", "HEAD") == before
    assert b.rows["s1"]["comments"] == [] and b.rows["s1"]["status"] != "closed"


def test_a_scope_branch_never_pushed_is_refused_by_the_fetch(hosts):
    sha = _commit(hosts["worker"], "s1.txt", "scope s1")
    with pytest.raises(milestone.MilestoneError, match="fetch origin refs/heads/scope/s1 failed"):
        milestone.integrate(_board(), NAME, "s1", worktree=str(hosts["wt"]), branch=BRANCH,
                            worker_sha=sha, base_sha=hosts["head"], test_cmd=PASS,
                            worker_ref="scope/s1")


@pytest.mark.parametrize("ref, sha_kind, why", [
    (BRANCH, "full", "not on this one"),
    ("master", "full", "not on this one"),
    ("HEAD", "full", "not a branch name"),
    ("scope/s1", "short", "full 40-hex"),
])
def test_integrate_refuses_a_ref_or_sha_that_is_not_a_cross_host_reference(
        hosts, ref, sha_kind, why):
    sha = _commit(hosts["worker"], "s1.txt", "scope s1")
    milestone.publish(hosts["planner"], str(hosts["worker"]), "scope/s1")
    with pytest.raises(milestone.MilestoneError, match=why):
        milestone.integrate(_board(), NAME, "s1", worktree=str(hosts["wt"]), branch=BRANCH,
                            worker_sha=sha if sha_kind == "full" else sha[:12],
                            base_sha=hosts["head"], test_cmd=PASS, worker_ref=ref)


@pytest.mark.parametrize("branch, integration, why", [
    ("master", False, "base branch"),
    ("main", False, "base branch"),
    (BRANCH, False, "only the scheduler"),
    ("scope/s1", True, "not the planner's integration_branch"),
    ("HEAD", False, "not a branch name"),
])
def test_publish_never_writes_master_or_someone_elses_branch(hosts, branch, integration, why):
    _commit(hosts["worker"], "s1.txt", "scope s1")
    before = git(hosts["bare"], "for-each-ref", "--format=%(refname) %(objectname)")
    with pytest.raises(milestone.MilestoneError, match=why):
        milestone.publish(hosts["planner"], str(hosts["worker"]), branch,
                          integration=integration)
    assert git(hosts["bare"], "for-each-ref", "--format=%(refname) %(objectname)") == before


def test_a_scope_run_again_replaces_its_own_branch_tip(hosts):
    first = _commit(hosts["worker"], "s1.txt", "scope s1")
    milestone.publish(hosts["planner"], str(hosts["worker"]), "scope/s1")
    git(hosts["worker"], "reset", "-q", "--hard", hosts["head"])
    again = _commit(hosts["worker"], "s1.txt", "scope s1 again")
    out = milestone.publish(hosts["planner"], str(hosts["worker"]), "scope/s1")
    assert out["sha"] == again != first
    assert git(hosts["bare"], "rev-parse", "refs/heads/scope/s1") == again


def test_the_integration_branch_publish_is_fast_forward_only(hosts):
    side = _commit(hosts["wt"], "side.txt", "side")
    milestone.publish(hosts["planner"], str(hosts["wt"]), BRANCH, integration=True)
    git(hosts["wt"], "reset", "-q", "--hard", hosts["head"])
    with pytest.raises(milestone.MilestoneError, match="git push"):
        milestone.publish(hosts["planner"], str(hosts["wt"]), BRANCH, integration=True)
    assert git(hosts["bare"], "rev-parse", f"refs/heads/{BRANCH}") == side


def test_the_cli_publishes_and_integrates_by_worker_ref(hosts, monkeypatch, capsys):
    sha = _commit(hosts["worker"], "s1.txt", "scope s1")
    b = milestone_board(planner={**hosts["planner"], "candidate_test": PASS})
    monkeypatch.setattr(milestone, "CliBoard", lambda root: b)
    import argparse
    parser = argparse.ArgumentParser()
    cli_milestone.register(parser.add_subparsers())
    args = parser.parse_args(["milestone", "publish", "--spec", NAME, "--workdir",
                              str(hosts["worker"]), "--branch", "scope/s1", "--json"])
    assert args.func(args) == 0
    assert f'"ref": "{sha} @ origin/scope/s1"' in capsys.readouterr().out
    # claunch-0d6c2: the worker's scope publish put awaiting-integrate on s1
    assert milestone.LABEL_AWAITING_INTEGRATE in b.rows["s1"]["labels"]
    args = parser.parse_args(["milestone", "integrate", "s1", "--spec", NAME, "--worktree",
                              str(hosts["wt"]), "--worker-sha", sha, "--base-sha",
                              hosts["head"], "--worker-ref", "scope/s1"])
    assert args.func(args) == 0
    assert capsys.readouterr().out.startswith("s1: merged ")
    assert milestone.LABEL_AWAITING_INTEGRATE not in b.rows["s1"]["labels"]


def test_an_assignment_to_another_host_names_its_sub_lead_and_the_host():
    b = _board()
    out = milestone.assign(b, NAME, "s1", "sub-d09", host="yusanghyun-D09", by="sched")
    assert out == {"scope": "s1", "worker": "sub-d09", "host": "yusanghyun-D09"}
    assert b.rows["s1"]["comments"] == [
        f"{milestone.ASSIGNED}: sub-d09 @ yusanghyun-D09 (by sched)"]
    row = {r["id"]: r for r in milestone.scope_rows(b, NAME)}["s1"]
    assert (row["worker"], row["host"], row["state"]) == ("sub-d09", "yusanghyun-D09", "active")


def test_a_same_machine_assignment_is_written_as_before():
    b = _board()
    milestone.assign(b, NAME, "s1", "w1", by="sched")
    assert b.rows["s1"]["comments"] == [f"{milestone.ASSIGNED}: w1 (by sched)"]
    assert {r["id"]: r for r in milestone.scope_rows(b, NAME)}["s1"]["host"] == ""


def test_a_host_name_with_spaces_or_a_leading_dash_is_refused():
    for bad in ("two words", "-x", "a;b"):
        with pytest.raises(milestone.MilestoneError, match="a host name"):
            milestone.assign(_board(), NAME, "s1", "sub", host=bad)
