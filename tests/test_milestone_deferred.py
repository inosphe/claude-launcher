"""``milestone integrate``'s deferred build (claunch-8nhve): a merge queues
the epic's ``build_command`` on the delayed sweep queue, and a failed one
holds the branch's merges (``hold_merges``) until a fix's build passes or a
person clears it."""
from __future__ import annotations

import pytest

from claude_launcher import delayed_sweep, milestone
from test_milestone import (BOTH_PASS, NAME, PLANNER, _py, commit, git,  # noqa: F401
                            milestone_board, repo)

BUILD = _py("print('ubt')")


@pytest.fixture
def q(tmp_path):
    return delayed_sweep.Queue(tmp_path / "q" / "jobs.sqlite3")


def board(**planner):
    b = milestone_board(planner={**PLANNER, "deferred_build": True, "build_command": BUILD,
                                 **planner})
    milestone.assign(b, NAME, "s1", "w1")
    return b


def run(b, repo, q, scope="s1", worker=None, **kw):
    return milestone.integrate(
        b, NAME, scope, worktree=str(repo["wt"]), branch="milestone/shelter-M1",
        worker_sha=worker or repo["worker"], base_sha=repo["base"], test_cmd=BOTH_PASS
        if scope == "s1" else _py("pass"), scratch=str(repo["scratch"]),
        owner=kw.pop("owner", "sched"), _queue=q, **kw)


def second_worker(b, repo):
    """A second scope with a result of its own, branched from the base."""
    git(repo["main"], "checkout", "-q", "-b", "worker2", repo["base"])
    sha = commit(repo["main"], "d.txt", "worker2 adds d")
    git(repo["main"], "checkout", "-q", "master")
    milestone.assign(b, NAME, "s2", "w2")
    return sha


def test_a_merge_queues_the_epic_build_command_and_names_the_job(repo, q):
    b = board()
    out = run(b, repo, q)
    assert out["result"] == "merged"
    [job] = q.command_jobs(repo["wt"])
    assert job["sha"] == out["merge"] and job["command"] == BUILD
    assert job["owner"] == "sched" and job["issue"] == "s1" and job["kind"] == "command"
    assert job["timeout"] == milestone.DEFERRED_BUILD_TIMEOUT
    assert out["deferred_build"] == {"job": job["id"]}
    assert f"- deferred build: {job['id']}" in b.rows["s1"]["comments"][-1]


def test_no_deferred_build_unless_the_planner_opts_in(repo, q):
    b = board(deferred_build=False)
    out = run(b, repo, q)
    assert out["result"] == "merged" and "deferred_build" not in out
    assert q.command_jobs(repo["wt"]) == []
    assert "deferred build" not in b.rows["s1"]["comments"][-1]


@pytest.mark.parametrize("planner,owner,why", [
    ({"build_command": ""}, "sched", "no build_command"),
    ({}, "", "no CLAUNCH_SESSION"),
])
def test_a_build_that_cannot_be_queued_leaves_the_merge_and_says_why(repo, q, planner, owner, why):
    b = board(**planner)
    out = run(b, repo, q, owner=owner)
    assert out["result"] == "merged" and why in out["deferred_build"]["error"]
    assert f"- deferred build: not queued: " in b.rows["s1"]["comments"][-1]
    assert q.command_jobs(repo["wt"]) == []


def _fail_first(b, repo, q):
    run(b, repo, q)
    [job] = q.command_jobs(repo["wt"])
    q.finish(job["id"], "failed", "/logs/command.log", "exit 2")
    return job


def test_a_failed_build_holds_the_next_merge_with_its_job_commit_and_log(repo, q):
    b = board()
    job = _fail_first(b, repo, q)
    worker = second_worker(b, repo)
    head = git(repo["wt"], "rev-parse", "HEAD")
    out = run(b, repo, q, scope="s2", worker=worker)
    assert out["result"] == "held" and out["stage"] == "deferred-failed" and out["uncounted"]
    for text in (job["id"], job["sha"][:12], "/logs/command.log", "--fixes", "deferred-clear"):
        assert text in out["why"]
    assert git(repo["wt"], "rev-parse", "HEAD") == head
    assert b.rows["s2"]["status"] != "closed"


def test_a_fix_merges_through_and_its_passing_build_clears_the_hold(repo, q):
    b = board()
    job = _fail_first(b, repo, q)
    worker = second_worker(b, repo)
    out = run(b, repo, q, scope="s2", worker=worker, fixes=[job["id"]])
    assert out["result"] == "merged" and out["fixes"] == [job["id"]]
    assert f"- fixes: {job['id']}" in b.rows["s2"]["comments"][-1]
    fix = out["deferred_build"]["job"]
    head = git(repo["wt"], "rev-parse", "HEAD")
    assert q.unresolved_failures(repo["wt"], head)
    q.finish(fix, "passed", "/logs/ok.log")
    assert q.unresolved_failures(repo["wt"], head) == []


def test_fixes_naming_no_deferred_build_job_is_refused(repo, q):
    b = board()
    _fail_first(b, repo, q)
    worker = second_worker(b, repo)
    with pytest.raises(milestone.MilestoneError, match="--fixes nope"):
        run(b, repo, q, scope="s2", worker=worker, fixes=["nope"])


def test_hold_merges_off_merges_past_a_failure(repo, q):
    b = board(hold_merges=False)
    _fail_first(b, repo, q)
    worker = second_worker(b, repo)
    assert run(b, repo, q, scope="s2", worker=worker)["result"] == "merged"


def test_the_hold_default_is_the_constant(repo, q, monkeypatch):
    monkeypatch.setattr(milestone, "HOLD_MERGES_DEFAULT", False)
    b = board()
    assert milestone.deferred_config(b, NAME)["hold"] is False
    monkeypatch.setattr(milestone, "HOLD_MERGES_DEFAULT", True)
    assert milestone.deferred_config(b, NAME)["hold"] is True


def test_a_person_clears_a_failure_on_the_record(repo, q):
    b = board()
    job = _fail_first(b, repo, q)
    with pytest.raises(milestone.MilestoneError, match="--why"):
        milestone.deferred_clear(b, NAME, job["id"], by="user", why=" ", queue=q)
    with pytest.raises(milestone.MilestoneError, match="--by"):
        milestone.deferred_clear(b, NAME, job["id"], by="", why="flaky build agent", queue=q)
    out = milestone.deferred_clear(b, NAME, job["id"], by="user", why="flaky build agent",
                                   queue=q)
    assert out["cleared"] and q.get(job["id"])["status"] == "cancelled"
    note = b.rows["s1"]["comments"][-1]
    assert note.startswith(f"{milestone.DEFERRED_CLEARED} @ {job['sha']}")
    assert "by user: flaky build agent" in note
    worker = second_worker(b, repo)
    assert run(b, repo, q, scope="s2", worker=worker)["result"] == "merged"


def test_the_deferred_flags_are_planner_fields_that_are_true_or_false(repo):
    b = board()
    with pytest.raises(milestone.MilestoneError, match="true or false"):
        milestone.set_planner(b, NAME, {"hold_merges": "maybe"}, by="user")
    out = milestone.set_planner(b, NAME, {"hold_merges": "false",
                                          "deferred_build_checkout": "D:/ue/build"}, by="user")
    assert {c["key"] for c in out["changed"]} == {"hold_merges", "deferred_build_checkout"}
    cfg = milestone.deferred_config(b, NAME)
    assert cfg["hold"] is False and cfg["checkout"] == "D:/ue/build"
