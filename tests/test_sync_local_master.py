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
    assert slm.main(["--repo", str(leader), "--check"], policy=lambda _r: False,
                    target=lambda _r: None) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["action"] == "ahead" and rep["mode"] == "check"
    assert rep["remote"] == "origin"  # no PR remote readable: origin


def test_main_requires_a_mode(repos):
    with pytest.raises(SystemExit):
        slm.main(["--repo", "."])


# ---------------------------------------------------------------- claunch-z4yqk
# remote_sync: --rebase replays diverged local-only commits keeping merged tips,
# --push-only pushes after a batch, --remotes all adds mirrors.


def diverge_with_a_landed_worker(leader, other):
    """origin moves (other) while local master holds a --no-ff landing of a worker
    branch plus a direct commit: the shape a leader's master has between batches."""
    git(leader, "checkout", "-q", "-b", "worker")
    commit(leader, "w.txt", "s9001")
    tip = git(leader, "rev-parse", "HEAD")
    git(leader, "checkout", "-q", "master")
    git(leader, "merge", "-q", "--no-ff", "-m", "Merge worker", "worker")
    commit(leader, "direct.txt", "s9002")
    commit(other, "theirs.txt")
    git(other, "push", "-q", "origin", "master")
    return tip


def test_git_rebase_merges_would_drop_the_landed_tip(repos):
    # the reason for the replay: plain --rebase-merges re-creates the worker commit
    origin, leader, other = repos
    tip = diverge_with_a_landed_worker(leader, other)
    git(leader, "fetch", "-q", "origin")
    git(leader, "rebase", "-q", "--rebase-merges", "origin/master")
    assert subprocess.run(["git", "-C", str(leader), "merge-base", "--is-ancestor", tip,
                           "master"]).returncode != 0


@pytest.mark.parametrize("on_master", [True, False])
def test_rebase_replays_on_the_remote_and_keeps_the_landed_tip(repos, on_master):
    origin, leader, other = repos
    tip = diverge_with_a_landed_worker(leader, other)
    old = git(leader, "rev-parse", "master")
    if not on_master:
        git(leader, "checkout", "-q", "-b", "feature")
    before = origin_tip(origin)
    code, rep = slm.sync(str(leader), policy=lambda _r: False, rebase=True)
    assert (code, rep["action"], rep["ahead"], rep["behind"]) == (0, "ahead", 3, 1)
    assert rep["rebased"]["from"] == old and rep["rebased"]["onto"] == before
    assert rep["rebased"]["tips"] == [tip] and rep["rebased"]["replayed"] == 2
    new = git(leader, "rev-parse", "master")
    assert git(leader, "merge-base", "master", "origin/master") == before
    assert subprocess.run(["git", "-C", str(leader), "merge-base", "--is-ancestor", tip,
                           new]).returncode == 0
    # the merge keeps its shape and message; the trailers survive
    assert git(leader, "log", "-1", "--format=%P", "master~1").split()[1] == tip
    assert "Claunch-Session: s9002" in git(leader, "log", "-1", "--format=%B", "master")
    assert origin_tip(origin) == before  # --check never pushes
    assert git(leader, "worktree", "list").count("\n") == 0  # temp worktree removed
    head = "master" if on_master else "feature"
    assert git(leader, "rev-parse", "--abbrev-ref", "HEAD") == head
    if on_master:
        assert (leader / "direct.txt").exists() and (leader / "theirs.txt").exists()
    code, rep = slm.sync(str(leader), policy=lambda _r: False, rebase=True, push=True)
    assert (code, rep["action"]) == (0, "pushed")
    assert origin_tip(origin) == new


def test_rebase_refuses_to_rewrite_a_recorded_delayed_sweep_merge(repos):
    origin, leader, other = repos
    diverge_with_a_landed_worker(leader, other)
    merge = git(leader, "rev-parse", "master~1")
    git(leader, "update-ref", f"refs/heads/delayed-sweep/s29/{merge}", merge)
    old = git(leader, "rev-parse", "master")
    code, rep = slm.sync(str(leader), policy=lambda _r: False, rebase=True)
    assert (code, rep["action"], rep["recorded"]) == (1, "recorded", [merge])
    assert git(leader, "rev-parse", "master") == old


def test_a_replay_conflict_moves_nothing(repos):
    origin, leader, other = repos
    (other / "base.txt").write_text("theirs")
    git(other, "commit", "-qam", "theirs")
    git(other, "push", "-q", "origin", "master")
    (leader / "base.txt").write_text("mine")
    git(leader, "commit", "-qam", "mine")
    old = git(leader, "rev-parse", "master")
    code, rep = slm.sync(str(leader), policy=lambda _r: False, rebase=True)
    assert (code, rep["action"], rep["at"]) == (1, "replay-conflict", old)
    assert git(leader, "rev-parse", "master") == old
    assert (leader / "base.txt").read_text() == "mine"
    assert git(leader, "worktree", "list").count("\n") == 0


def test_rebase_on_a_dirty_master_checkout_moves_nothing(repos):
    origin, leader, other = repos
    diverge_with_a_landed_worker(leader, other)
    old = git(leader, "rev-parse", "master")
    (leader / "base.txt").write_text("dirty")
    code, rep = slm.sync(str(leader), policy=lambda _r: False, rebase=True)
    assert (code, rep["action"]) == (3, "error")
    assert git(leader, "rev-parse", "master") == old
    assert (leader / "base.txt").read_text() == "dirty"


@pytest.mark.parametrize("pr_only, action", [(True, "managed"), (None, "policy-unknown")])
def test_a_pr_only_or_unknown_repository_is_not_rewritten(repos, pr_only, action):
    origin, leader, other = repos
    diverge_with_a_landed_worker(leader, other)
    old = git(leader, "rev-parse", "master")
    code, rep = slm.sync(str(leader), policy=lambda _r: pr_only, rebase=True)
    assert (code, rep["action"]) == (2, action)
    assert git(leader, "rev-parse", "master") == old


def test_push_only_pushes_the_batch_and_stops_when_the_remote_moved(repos):
    origin, leader, other = repos
    commit(leader, "merged.txt", "s29")
    code, rep = slm.sync(str(leader), policy=lambda _r: False, push_only=True)
    assert (code, rep["action"], rep["mode"]) == (0, "pushed", "push-only")
    assert origin_tip(origin) == git(leader, "rev-parse", "master")
    commit(other, "x.txt")
    git(other, "pull", "-q", "--no-rebase", "origin", "master")
    git(other, "push", "-q", "origin", "master")
    commit(leader, "next.txt", "s29")
    old = git(leader, "rev-parse", "master")
    code, rep = slm.sync(str(leader), policy=lambda _r: False, push_only=True)
    assert (code, rep["action"]) == (1, "remote-moved")
    assert git(leader, "rev-parse", "master") == old  # no pull, no rewrite


@pytest.fixture
def mirrored(repos, tmp_path):
    origin, leader, other = repos
    mirrors = {}
    for name in ("behind", "ahead", "split", "empty"):
        bare = tmp_path / f"{name}.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(bare)], check=True)
        if name != "empty":
            git(leader, "push", "-q", str(bare), "master")
        git(leader, "remote", "add", name, str(bare))
        mirrors[name] = bare
    commit(leader, "local.txt")  # what origin and every mirror lacks
    git(leader, "push", "-q", "origin", "master")
    # ahead: one more commit on top of origin; split: a commit on the old base
    clone = tmp_path / "mirror-work"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True,
                   capture_output=True)
    commit(clone, "mirror-only.txt")
    git(clone, "push", "-q", str(mirrors["ahead"]), "HEAD:refs/heads/master", "--force")
    split = tmp_path / "split-work"
    subprocess.run(["git", "clone", "-q", str(mirrors["split"]), str(split)], check=True,
                   capture_output=True)
    commit(split, "split-only.txt")
    git(split, "push", "-q", "origin", "HEAD:refs/heads/master")
    return origin, leader, mirrors


def test_all_remotes_pull_a_fast_forward_mirror_and_push_the_published_tip(mirrored):
    origin, leader, mirrors = mirrored
    published = origin_tip(origin)
    code, rep = slm.sync(str(leader), policy=lambda _r: False, rebase=True, remotes="all")
    rows = {r["remote"]: r for r in rep["mirrors"]}
    assert code == 0 and rep["action"] == "ahead"  # the mirror's commit waits for the gate
    assert rows["ahead"]["action"] == "pulled"
    assert rows["behind"]["action"] == "pushed" and rows["behind"]["to"] == published
    assert git(mirrors["behind"], "rev-parse", "master") == published
    assert rows["split"]["action"] == "diverged"
    assert rows["empty"]["action"] == "no-base"
    assert origin_tip(origin) == published
    code, rep = slm.sync(str(leader), policy=lambda _r: False, rebase=True, remotes="all",
                         push=True)
    rows = {r["remote"]: r for r in rep["mirrors"]}
    assert (code, rep["action"]) == (0, "pushed")
    tip = git(leader, "rev-parse", "master")
    assert origin_tip(origin) == tip
    assert git(mirrors["behind"], "rev-parse", "master") == tip
    assert rows["split"]["action"] == "diverged"  # never forced


def test_pr_remotes_leave_mirrors_alone(mirrored):
    origin, leader, mirrors = mirrored
    before = git(mirrors["behind"], "rev-parse", "master")
    code, rep = slm.sync(str(leader), policy=lambda _r: False, rebase=True)
    assert code == 0 and "mirrors" not in rep
    assert git(mirrors["behind"], "rev-parse", "master") == before


def test_main_resolves_the_pr_remote_and_passes_the_flags(repos, capsys):
    origin, leader, other = repos
    git(leader, "remote", "rename", "origin", "upstream")
    diverge_with_a_landed_worker(leader, other)
    args = ["--repo", str(leader), "--check", "--rebase", "--remotes", "pr"]
    assert slm.main(args, policy=lambda _r: False, target=lambda _r: "upstream") == 0
    rep = json.loads(capsys.readouterr().out)
    assert (rep["remote"], rep["action"], rep["remotes"]) == ("upstream", "ahead", "pr")
    assert "rebased" in rep


# claunch-286d5: a repository with no remote configured has nothing to sync.

@pytest.fixture
def lonely(tmp_path):
    repo = tmp_path / "lonely"
    subprocess.run(["git", "init", "-q", "-b", "master", str(repo)], check=True)
    commit(repo, "base.txt")
    return repo


@pytest.mark.parametrize("remotes", ["pr", "all"])
@pytest.mark.parametrize("flags", [dict(rebase=True), dict(push=True, rebase=True),
                                   dict(push_only=True)])
def test_a_repository_without_the_remote_reports_no_remote(lonely, remotes, flags):
    before = git(lonely, "rev-parse", "master")

    def boom(_repo):
        raise AssertionError("policy looked up with no remote")

    code, rep = slm.sync(str(lonely), policy=boom, remotes=remotes, **flags)
    assert (code, rep["action"], rep["configured"]) == (0, "no-remote", [])
    assert "mirrors" not in rep
    assert git(lonely, "rev-parse", "master") == before


def test_a_remote_by_another_name_is_still_no_remote(lonely, tmp_path):
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(mirror)], check=True)
    git(lonely, "remote", "add", "mirror", str(mirror))
    code, rep = slm.sync(str(lonely), remote="origin", policy=lambda _r: False,
                         remotes="all", push=True)
    assert (code, rep["action"], rep["configured"]) == (0, "no-remote", ["mirror"])
    assert "mirrors" not in rep
    assert subprocess.run(["git", "-C", str(mirror), "rev-parse", "--verify", "-q", "master"],
                          capture_output=True).returncode != 0  # nothing was pushed


def test_a_configured_but_unreachable_remote_is_still_a_git_failure(lonely, tmp_path):
    git(lonely, "remote", "add", "origin", str(tmp_path / "missing.git"))
    code, rep = slm.sync(str(lonely), policy=lambda _r: False, rebase=True)
    assert (code, rep["action"]) == (slm.EXIT_GIT, "error")


def test_no_remote_reason_names_the_flag_when_another_remote_exists(lonely, tmp_path):
    code, rep = slm.sync(str(lonely), remote="origin", policy=lambda _r: False)
    assert "--remote <name>" not in rep["reason"]
    git(lonely, "remote", "add", "upstream", str(tmp_path / "up.git"))
    code, rep = slm.sync(str(lonely), remote="origin", policy=lambda _r: False)
    assert (code, rep["action"]) == (0, "no-remote")
    assert "--remote <name>" in rep["reason"]
