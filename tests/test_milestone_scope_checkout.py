"""A worker's scope checkout (claunch-l3pur.1): ``milestone.scope_checkout``
makes it where the integration checkout goes (the create hook, the
repository's volume for a block-cloning hook) and ``milestone.scope_prune``
removes it once the scope is closed and merged -- only this session's, never
with ``--force``, never through a link."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from claude_launcher import milestone
from claude_launcher.cflow2 import frontend

WORKFLOWS = Path(milestone.__file__).parent / "workflows" / "v2"
INTEGRATION = "milestone/shelter-M1"

HOOK = '''\
import os, shutil, subprocess, sys
root, path, branch = (os.environ[k] for k in ("CLAUNCH_WT_ROOT", "CLAUNCH_WT_PATH", "CLAUNCH_WT_BRANCH"))
args = (["worktree", "add", "-b", branch, path] + ([os.environ["CLAUNCH_WT_START"]] if os.environ.get("CLAUNCH_WT_START") else [])
        if os.environ.get("CLAUNCH_WT_NEW_BRANCH") == "1" else ["worktree", "add", path, branch])
subprocess.run(["git", "-C", root] + args, check=True)
shutil.copy(os.path.join(root, "ignored.txt"), os.path.join(path, "ignored.txt"))
'''


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t",
                           "-c", "user.email=t@t", *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(cwd, name):
    (Path(cwd) / name).write_text(name, encoding="utf-8")
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", name)
    return git(cwd, "rev-parse", "HEAD")


class Board:
    def __init__(self, **status):
        self.status = status

    def show(self, issue):
        if issue not in self.status:
            raise milestone.MilestoneError(f"no {issue}")
        return {"id": issue, "status": self.status[issue]}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    from claude_launcher import worktree as worktree_mod

    monkeypatch.delenv(worktree_mod.WORKTREE_DIR_ENV, raising=False)
    main = tmp_path / "repo"
    main.mkdir()
    git(main, "init", "-q", "-b", "master")
    commit(main, "a.txt")
    git(main, "branch", INTEGRATION)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    return {"main": main, "scratch": scratch, "tip": git(main, "rev-parse", INTEGRATION)}


def _hooked(main: Path, cow: bool) -> None:
    (main / ".gitignore").write_text("ignored.txt\nhook.py\n.claunch/\n", encoding="utf-8")
    (main / "ignored.txt").write_text("x", encoding="utf-8")
    (main / "hook.py").write_text(HOOK, encoding="utf-8")
    (main / ".claunch").mkdir(exist_ok=True)
    (main / ".claunch" / "worktree.yaml").write_text(
        "create:\n  command: [" + json.dumps(sys.executable) + ", "
        + json.dumps(str(main / "hook.py")) + "]\n  timeout: 60\n"
        + ("  cow: true\n" if cow else ""), encoding="utf-8")


def _other_volume(monkeypatch, main: Path) -> None:
    monkeypatch.setattr(milestone, "_volume",
                        lambda p: 1 if str(p).startswith(str(main)) else 2)


def _checkout(repo, issue="s1", session="w1", sha=None):
    return milestone.scope_checkout(str(repo["main"]), issue, sha or repo["tip"],
                                    scratch=str(repo["scratch"]), session=session)


def _merge(repo, path):
    """The scheduler's merge: the worker's HEAD lands in the integration branch."""
    head = git(path, "rev-parse", "HEAD")
    git(repo["main"], "branch", "-f", INTEGRATION, head)
    return head


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch):
    monkeypatch.setattr(milestone, "SCOPE_REMOVE_RETRY_SECONDS", 0)


def _prune(repo, board, session="w1", **kw):
    return milestone.scope_prune(str(repo["main"]), board, integration_branch=INTEGRATION,
                                 session=session, **kw)


# --------------------------------------------------------------------------- #
# where the checkout is made
# --------------------------------------------------------------------------- #

def test_without_a_hook_the_checkout_stays_in_the_scratch(repo):
    out = _checkout(repo)
    want = repo["scratch"] / "scope-s1"
    assert out["worktree"] == str(want) and out["created"] and "moved_from" not in out
    assert git(want, "symbolic-ref", "--short", "HEAD") == "scope/s1"
    assert out["head"] == repo["tip"] and out["owner"]["session"] == "w1"


def test_a_plain_hook_makes_it_in_the_scratch(repo, monkeypatch):
    _hooked(repo["main"], cow=False)
    _other_volume(monkeypatch, repo["main"])
    out = _checkout(repo)
    want = repo["scratch"] / "scope-s1"
    assert out["worktree"] == str(want) and (want / "ignored.txt").is_file()


def test_a_cow_hook_moves_it_beside_the_repository_on_another_volume(repo, monkeypatch):
    from claude_launcher import worktree as worktree_mod

    _hooked(repo["main"], cow=True)
    _other_volume(monkeypatch, repo["main"])
    out = _checkout(repo)
    want = worktree_mod.worktrees_dir(repo["main"]) / "scope-s1"
    assert out["worktree"] == str(want)
    assert out["moved_from"] == str(repo["scratch"] / "scope-s1")
    assert (want / "ignored.txt").is_file() and not (repo["scratch"] / "scope-s1").exists()
    assert git(want, "symbolic-ref", "--short", "HEAD") == "scope/s1"


def test_a_cow_hook_on_the_same_volume_keeps_the_scratch(repo):
    _hooked(repo["main"], cow=True)
    out = _checkout(repo)
    assert out["worktree"] == str(repo["scratch"] / "scope-s1")
    assert "moved_from" not in out


def test_an_existing_checkout_is_reused_and_switched(repo, monkeypatch):
    from claude_launcher import worktree as worktree_mod

    _hooked(repo["main"], cow=True)
    _other_volume(monkeypatch, repo["main"])
    first = _checkout(repo)
    commit(first["worktree"], "b.txt")
    tip = commit(repo["main"], "c.txt")
    again = _checkout(repo, session="w2", sha=tip)
    assert again["worktree"] == first["worktree"] and again["created"] is False
    assert git(again["worktree"], "rev-parse", "HEAD") == tip
    assert again["owner"]["session"] == "w2"
    assert str(worktree_mod.worktrees_dir(repo["main"])) in again["worktree"]


def test_a_left_branch_starts_over_at_the_tip(repo):
    git(repo["main"], "branch", "scope/s1", "master")
    tip = commit(repo["main"], "c.txt")
    out = _checkout(repo, sha=tip)
    assert out["created"] and git(out["worktree"], "rev-parse", "HEAD") == tip


def test_a_leftover_directory_inside_the_repository_is_refused(repo, monkeypatch):
    """A directory without its ``.git`` under the main checkout (what a
    ``partial`` prune leaves at ``<worktrees_dir>/scope-<id>``) is not reused:
    git there answers as the main checkout, and ``switch -C`` would move the
    main checkout's branch."""
    from claude_launcher import worktree as worktree_mod

    _hooked(repo["main"], cow=True)
    _other_volume(monkeypatch, repo["main"])
    leftover = worktree_mod.worktrees_dir(repo["main"]) / "scope-s1"
    assert repo["main"] in leftover.parents, "the case is a directory inside the checkout"
    leftover.mkdir(parents=True)
    (leftover / "f.txt").write_text("leftover", encoding="utf-8")
    before = (git(repo["main"], "symbolic-ref", "--short", "HEAD"),
              git(repo["main"], "rev-parse", "HEAD"))
    with pytest.raises(milestone.MilestoneError, match="not in git worktree list"):
        _checkout(repo)
    assert (git(repo["main"], "symbolic-ref", "--short", "HEAD"),
            git(repo["main"], "rev-parse", "HEAD")) == before
    assert git(repo["main"], "branch", "--list", "scope/s1") == ""
    assert not (Path(git(repo["main"], "rev-parse", "--absolute-git-dir"))
                / milestone.SCOPE_OWNER).exists()


def test_a_foreign_directory_at_the_path_is_refused(repo):
    other = repo["scratch"] / "scope-s1"
    other.mkdir()
    (other / "x").write_text("x", encoding="utf-8")
    with pytest.raises(milestone.MilestoneError, match="not a worktree"):
        _checkout(repo)


# --------------------------------------------------------------------------- #
# removing it when the scope is done
# --------------------------------------------------------------------------- #

def test_a_closed_and_merged_scope_checkout_is_removed(repo):
    out = _checkout(repo)
    commit(out["worktree"], "b.txt")
    _merge(repo, out["worktree"])
    got = _prune(repo, Board(s1="closed"))
    assert got["removed"] == [out["worktree"]] and got["kept"] == []
    assert not Path(out["worktree"]).exists()
    assert "scope-s1" not in git(repo["main"], "worktree", "list")


def test_a_dry_run_removes_nothing(repo):
    out = _checkout(repo)
    got = _prune(repo, Board(s1="closed"), dry_run=True)
    assert got["removed"] == [out["worktree"]] and Path(out["worktree"]).is_dir()


@pytest.mark.parametrize("status", ["open", "in_progress"])
def test_an_unfinished_scope_stays(repo, status):
    out = _checkout(repo)
    got = _prune(repo, Board(s1=status))
    assert got["removed"] == [] and status in got["kept"][0]["reason"]
    assert Path(out["worktree"]).is_dir()


def test_a_closed_but_unmerged_scope_stays(repo):
    out = _checkout(repo)
    commit(out["worktree"], "b.txt")
    got = _prune(repo, Board(s1="closed"))
    assert got["removed"] == [] and "is not in" in got["kept"][0]["reason"]


def test_an_unreadable_scope_stays(repo):
    out = _checkout(repo)
    got = _prune(repo, Board())
    assert got["removed"] == [] and "cannot read" in got["kept"][0]["reason"]
    assert Path(out["worktree"]).is_dir()


def test_a_checkout_with_changes_stays_without_force(repo):
    out = _checkout(repo)
    (Path(out["worktree"]) / "a.txt").write_text("changed", encoding="utf-8")
    got = _prune(repo, Board(s1="closed"))
    assert got["removed"] == []
    assert got["kept"][0]["reason"].startswith("git worktree remove:")
    assert (Path(out["worktree"]) / "a.txt").read_text(encoding="utf-8") == "changed"


def test_another_sessions_checkout_stays(repo):
    out = _checkout(repo, session="w2")
    got = _prune(repo, Board(s1="closed"), session="w1")
    assert got["removed"] == [] and "owned by w2" in got["kept"][0]["reason"]
    assert Path(out["worktree"]).is_dir()


def test_a_checkout_without_an_owner_record_stays(repo):
    path = repo["scratch"] / "scope-s1"
    git(repo["main"], "worktree", "add", "-q", "-b", "scope/s1", str(path), repo["tip"])
    got = _prune(repo, Board(s1="closed"))
    assert got["removed"] == [] and "no owner record" in got["kept"][0]["reason"]
    assert path.is_dir()


def test_a_checkout_reused_for_another_scope_stays(repo):
    """A worker that switched its old checkout to another scope's branch:
    the directory's name says s1 but its HEAD is s2's work."""
    out = _checkout(repo)
    git(out["worktree"], "switch", "-q", "-c", "scope/s2")
    got = _prune(repo, Board(s1="closed", s2="closed"))
    assert got["removed"] == [] and "not scope/s1" in got["kept"][0]["reason"]


def _link(target: Path, at: Path) -> None:
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(at))
    else:
        os.symlink(target, at, target_is_directory=True)


def test_a_checkout_holding_a_link_stays_and_names_it(repo, tmp_path):
    out = _checkout(repo)
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "keep.bin").write_text("x", encoding="utf-8")
    sub = Path(out["worktree"]) / "Engine"
    sub.mkdir()
    _link(shared, sub / "Binaries")
    got = _prune(repo, Board(s1="closed"))
    assert got["removed"] == []
    assert got["kept"][0]["reason"] == f"holds a link or junction: {sub / 'Binaries'}"
    assert (shared / "keep.bin").is_file() and Path(out["worktree"]).is_dir()


def test_a_checkout_that_cannot_be_scanned_stays_and_the_rest_go_on(repo, monkeypatch):
    """A locked or vanishing directory under one checkout (scandir raising)
    keeps that checkout as undecidable; the other candidates are still judged."""
    one = _checkout(repo, issue="s1")
    two = _checkout(repo, issue="s2")
    commit(two["worktree"], "b.txt")
    _merge(repo, two["worktree"])
    real = os.scandir

    def scandir(path="."):
        if "scope-s1" in str(path):
            raise PermissionError(13, "Access is denied", str(path))
        return real(path)

    monkeypatch.setattr(milestone.os, "scandir", scandir)
    got = _prune(repo, Board(s1="closed", s2="closed"))
    assert got["removed"] == [two["worktree"]]
    assert [k["scope"] for k in got["kept"]] == ["s1"]
    assert got["kept"][0]["reason"].startswith("cannot scan for links:")
    assert Path(one["worktree"]).is_dir() and not Path(two["worktree"]).exists()


def _failing_remove(monkeypatch, outcomes, effect=None):
    """``git worktree remove`` answers from ``outcomes`` in turn (``None``:
    run the real git); every other git call is real. Returns the argv of each
    remove asked for."""
    real = milestone._git
    asked = []

    def fake(cwd, *args, check=True):
        if "remove" in args and "worktree" in args:
            asked.append(args)
            answer = outcomes.pop(0)
            if answer is None:
                return real(cwd, *args, check=check)
            if effect:
                effect(args[-1])
            return subprocess.CompletedProcess(["git", *args], 128, "", answer)
        return real(cwd, *args, check=check)

    monkeypatch.setattr(milestone, "_git", fake)
    return asked


def _unregister(path):
    """What git leaves when it stops at a path too long: the ``.git`` file
    and the admin entry are gone, the files are not."""
    admin = git(path, "rev-parse", "--absolute-git-dir")
    (Path(path) / ".git").unlink()
    shutil.rmtree(admin)


def test_remove_runs_with_long_paths_on(repo, monkeypatch):
    out = _checkout(repo)
    asked = _failing_remove(monkeypatch, [None])
    got = _prune(repo, Board(s1="closed"))
    assert got["removed"] == [out["worktree"]] and got["partial"] == []
    assert asked[0][:2] == ("-c", "core.longpaths=true")
    assert "--force" not in asked[0]


def test_files_left_after_git_unregistered_the_checkout_are_partial(repo, monkeypatch):
    out = _checkout(repo)
    asked = _failing_remove(monkeypatch, ["error: cannot remove: Filename too long"],
                            effect=_unregister)
    got = _prune(repo, Board(s1="closed"))
    assert len(asked) == 1, "an unregistered checkout is not retried"
    assert got["removed"] == [] and got["kept"] == []
    [part] = got["partial"]
    assert part["worktree"] == part["left"] == out["worktree"] and part["scope"] == "s1"
    assert "Filename too long" in part["reason"]
    assert (Path(out["worktree"]) / "a.txt").is_file(), "the files are not touched"
    assert "scope-s1" not in git(repo["main"], "worktree", "list")


def test_a_held_file_is_retried_once_and_then_removed(repo, monkeypatch):
    out = _checkout(repo)
    asked = _failing_remove(monkeypatch, ["error: Permission denied", None])
    got = _prune(repo, Board(s1="closed"))
    assert len(asked) == 2
    assert got["removed"] == [out["worktree"]] and got["kept"] == got["partial"] == []
    assert not Path(out["worktree"]).exists()


def test_a_checkout_still_held_after_the_retry_stays_with_gits_answer(repo, monkeypatch):
    out = _checkout(repo)
    asked = _failing_remove(monkeypatch, ["error: Permission denied (1)",
                                          "error: Permission denied (2)"])
    got = _prune(repo, Board(s1="closed"))
    assert len(asked) == 2, "one retry only"
    assert got["removed"] == [] and got["partial"] == []
    assert got["kept"][0]["reason"] == "git worktree remove: error: Permission denied (2)"
    assert Path(out["worktree"]).is_dir()


def test_files_beside_the_checkout_are_kept(repo):
    out = _checkout(repo)
    report = repo["scratch"] / "scope-report-s1.md"
    report.write_text("r", encoding="utf-8")
    _prune(repo, Board(s1="closed"))
    assert not Path(out["worktree"]).exists() and report.is_file()


# --------------------------------------------------------------------------- #
# the canonical workflows call the commands
# --------------------------------------------------------------------------- #

def _text(name):
    return (WORKFLOWS / f"{name}.yaml").read_text(encoding="utf-8")


def test_the_scope_run_makes_its_checkout_through_scope_checkout():
    rebase = str(frontend.compile_file(WORKFLOWS / "milestone-scope-v2.yaml")
                 .nodes["rebase"].props.get("prompt"))
    assert "claunch milestone scope-checkout" in rebase
    assert "worktree add -B" not in _text("milestone-scope-v2")


def test_the_worker_prunes_after_each_scope_and_before_it_stops():
    nodes = frontend.compile_file(WORKFLOWS / "milestone-worker-v2.yaml").nodes
    for node in ("report", "await-scope"):
        assert "claunch milestone scope-prune" in str(nodes[node].props.get("prompt"))
    assert "--force" not in _text("milestone-worker-v2").replace("--force 없음", "") \
        .replace("`--force` 로 다시 지우지 않는다", "")


def test_the_commands_take_the_repo_and_branch_from_the_planner(repo, monkeypatch, capsys):
    import argparse

    from claude_launcher import cli_milestone

    board = Board(s1="closed")
    planner = {"repo": str(repo["main"]), "integration_branch": INTEGRATION,
               "base_branch": "master"}
    monkeypatch.setattr(cli_milestone, "_board", lambda _args: board)
    monkeypatch.setattr(milestone, "find_epic", lambda _b, _spec: {"id": "E"})
    monkeypatch.setattr(milestone, "planner_of", lambda _b, _epic: planner)
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(repo["scratch"]))

    def run(*argv, code=0):
        p = argparse.ArgumentParser()
        cli_milestone.register(p.add_subparsers())
        args = p.parse_args(["milestone", *argv, "--spec", "shelter-M1", "--json"])
        assert args.func(args) == code
        return json.loads(capsys.readouterr().out)

    out = run("scope-checkout", "--scope", "s1", "--sha", repo["tip"])
    assert out["worktree"] == str(repo["scratch"] / "scope-s1")
    assert out["owner"]["session"] == "w1"
    commit(out["worktree"], "b.txt")
    _merge(repo, out["worktree"])
    got = run("scope-prune")
    assert got["removed"] == [out["worktree"]] and got["kept"] == []

    # what is left behind shows in the exit code: 4 kept, 5 partial
    s2 = run("scope-checkout", "--scope", "s2", "--sha", repo["tip"])["worktree"]
    board.status["s2"] = "open"
    assert run("scope-prune", code=4)["kept"][0]["worktree"] == s2
    board.status["s2"] = "closed"
    _failing_remove(monkeypatch, ["error: Filename too long"], effect=_unregister)
    assert run("scope-prune", code=5)["partial"][0]["left"] == s2
