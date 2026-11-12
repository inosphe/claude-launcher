"""tools/sync_local_master.py: level a leader's local master with its remote
before a batch (claunch-0qg16). Real git repositories under tmp_path: a bare
origin, a leader clone, and a second clone that moves origin."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "sync_local_master", Path(__file__).resolve().parents[1] / "tools" / "sync_local_master.py")
slm = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(slm)

ENV = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *ENV, *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(repo, name, session=None, body=""):
    (Path(repo) / name).write_text(name)
    git(repo, "add", name)
    msg = f"add {name}\n\n{body}" if body else f"add {name}"
    if session:
        msg += f"\n\nClaunch-Session: {session}"
    git(repo, "commit", "-m", msg)


@pytest.fixture
def repos(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    leader = tmp_path / "leader"
    other = tmp_path / "other"
    for path in (leader, other):
        subprocess.run(["git", "clone", "-q", str(origin), str(path)], check=True,
                       capture_output=True)
        git(path, "checkout", "-q", "-B", "master")
    commit(leader, "base.txt")
    git(leader, "push", "-q", "origin", "master")
    git(other, "pull", "-q", "origin", "master")
    return origin, leader, other


def run(leader, push=False, pr_only=False):
    return slm.sync(str(leader), policy=lambda _repo: pr_only, push=push)


def origin_tip(origin):
    return git(origin, "rev-parse", "master")


def test_level_repositories_need_nothing(repos):
    _, leader, _ = repos
    code, rep = run(leader)
    assert (code, rep["action"], rep["ahead"], rep["behind"]) == (0, "none", 0, 0)


def test_policy_is_not_read_unless_ahead(repos):
    _, leader, _ = repos

    def boom(_repo):
        raise AssertionError("policy looked up on a level repository")

    assert slm.sync(str(leader), policy=boom)[0] == 0


def test_ahead_check_measures_without_pushing(repos):
    origin, leader, _ = repos
    before = origin_tip(origin)
    commit(leader, "a.txt", "s7083")
    commit(leader, "b.txt", "s7083")
    commit(leader, "c.txt", "s7091")
    commit(leader, "d.txt")
    code, rep = run(leader)
    assert (code, rep["action"], rep["ahead"], rep["behind"]) == (0, "ahead", 4, 0)
    assert rep["sessions"] == {"s7083": 2, "s7091": 1, slm.NO_SESSION: 1}
    assert [c["subject"] for c in rep["commits"]] == [
        "add d.txt", "add c.txt", "add b.txt", "add a.txt"]
    assert set(rep["commits"][0]) == {"hash", "author", "subject"}
    assert origin_tip(origin) == before


def test_ahead_push_is_fast_forward_and_reports_what_it_pushed(repos):
    origin, leader, _ = repos
    commit(leader, "a.txt", "s7083")
    code, rep = run(leader, push=True)
    assert (code, rep["action"], rep["sessions"]) == (0, "pushed", {"s7083": 1})
    assert origin_tip(origin) == git(leader, "rev-parse", "master")
    # a second call is level again: nothing to push, no policy lookup needed
    assert run(leader, push=True)[1]["action"] == "none"


def test_push_does_not_touch_a_checkout_on_another_branch_with_dirty_files(repos):
    origin, leader, _ = repos
    commit(leader, "a.txt", "s7083")
    git(leader, "checkout", "-q", "-b", "feature")
    (leader / "a.txt").write_text("uncommitted edit")
    (leader / "scratch.txt").write_text("untracked")
    code, rep = run(leader, push=True)
    assert (code, rep["action"]) == (0, "pushed")
    assert git(leader, "rev-parse", "--abbrev-ref", "HEAD") == "feature"
    assert (leader / "a.txt").read_text() == "uncommitted edit"
    assert (leader / "scratch.txt").read_text() == "untracked"
    assert origin_tip(origin) == git(leader, "rev-parse", "master")


def test_pr_only_target_is_left_alone(repos):
    origin, leader, _ = repos
    before = origin_tip(origin)
    commit(leader, "a.txt", "s7083")
    code, rep = run(leader, push=True, pr_only=True)
    assert (code, rep["action"], rep["pr_only"]) == (2, "managed", True)
    assert origin_tip(origin) == before


def test_unreadable_policy_holds_the_push(repos):
    origin, leader, _ = repos
    before = origin_tip(origin)
    commit(leader, "a.txt")
    code, rep = run(leader, push=True, pr_only=None)
    assert (code, rep["action"]) == (2, "policy-unknown")
    assert origin_tip(origin) == before


def test_diverged_state_pushes_and_moves_nothing(repos):
    origin, leader, other = repos
    commit(other, "theirs.txt")
    git(other, "push", "-q", "origin", "master")
    commit(leader, "mine.txt", "s7083")
    mine = git(leader, "rev-parse", "master")
    code, rep = run(leader, push=True)
    assert (code, rep["action"], rep["ahead"], rep["behind"]) == (1, "diverged", 1, 1)
    assert git(leader, "rev-parse", "master") == mine
    assert origin_tip(origin) == git(other, "rev-parse", "master")


def test_behind_fast_forwards_the_local_branch_by_ref(repos):
    origin, leader, other = repos
    commit(other, "theirs.txt")
    git(other, "push", "-q", "origin", "master")
    git(leader, "checkout", "-q", "-b", "feature")
    code, rep = run(leader)
    assert (code, rep["action"], rep["behind"]) == (0, "updated", 1)
    assert git(leader, "rev-parse", "master") == origin_tip(origin)
    assert git(leader, "rev-parse", "--abbrev-ref", "HEAD") == "feature"


def test_behind_on_a_clean_master_checkout_fast_forwards_in_place(repos):
    origin, leader, other = repos
    commit(other, "theirs.txt")
    git(other, "push", "-q", "origin", "master")
    code, rep = run(leader)
    assert (code, rep["action"]) == (0, "updated")
    assert git(leader, "rev-parse", "master") == origin_tip(origin)


def test_behind_on_a_dirty_master_checkout_is_a_git_failure_not_a_reset(repos):
    origin, leader, other = repos
    commit(other, "base.txt2")
    git(other, "push", "-q", "origin", "master")
    (leader / "base.txt").write_text("dirty")
    code, rep = run(leader)
    assert (code, rep["action"]) == (3, "error")
    assert (leader / "base.txt").read_text() == "dirty"


def test_a_rejected_push_is_reported_not_forced(repos, monkeypatch):
    origin, leader, other = repos
    commit(leader, "a.txt")
    # origin moves between the measurement and the push: ahead looks fine, push is refused
    real = slm._git

    def racing(repo, *args, check=True):
        if args[:1] == ("push",):
            commit(other, "race.txt")
            git(other, "push", "-q", "origin", "master")
        return real(repo, *args, check=check)

    monkeypatch.setattr(slm, "_git", racing)
    code, rep = run(leader, push=True)
    assert (code, rep["action"]) == (1, "push-rejected")
    assert origin_tip(origin) == git(other, "rev-parse", "master")


def test_main_prints_one_json_object_and_returns_the_exit_code(repos, capsys):
    _, leader, _ = repos
    commit(leader, "a.txt", "s7083")
    assert slm.main(["--repo", str(leader), "--check"], policy=lambda _r: False) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["action"] == "ahead" and rep["mode"] == "check"


def test_main_requires_a_mode(repos):
    with pytest.raises(SystemExit):
        slm.main(["--repo", "."])
