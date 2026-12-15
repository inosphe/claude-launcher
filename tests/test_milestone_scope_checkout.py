"""A worker's scope checkout (claunch-l3pur.1): ``milestone.scope_checkout``
makes it through ``worktree.create`` at ``<worktrees_dir>/sc`` (claunch-t9ska.3)
or reuses the one git has registered, and ``milestone.scope_prune``
removes it once the scope is closed and merged -- only this session's, never
with ``--force``, never through a link."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from claude_launcher import milestone, worktree_remove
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
    monkeypatch.setattr(worktree_remove, "RETRY_SECONDS", 0)


def _prune(repo, board, session="w1", **kw):
    return milestone.scope_prune(str(repo["main"]), board, integration_branch=INTEGRATION,
                                 session=session, **kw)


# --------------------------------------------------------------------------- #
# where the checkout is made: worktree.create, <worktrees_dir>/sc (claunch-t9ska.3)
# --------------------------------------------------------------------------- #

def _sc(repo) -> Path:
    from claude_launcher import worktree as worktree_mod

    return worktree_mod.worktrees_dir(repo["main"]) / "sc" / "scope-s1"


def _record(path) -> dict:
    from claude_launcher import worktree as worktree_mod

    return worktree_mod._read_record(Path(path))


def test_the_checkout_is_made_under_the_worktrees_dir(repo):
    out = _checkout(repo)
    want = _sc(repo)
    assert out["worktree"] == str(want) and out["created"]
    assert git(want, "symbolic-ref", "--short", "HEAD") == "scope/s1"
    assert out["head"] == repo["tip"] and out["owner"]["session"] == "w1"
    record = _record(want)
    assert (record["purpose"], record["owner"], record["scope"]) == ("scope", "w1", "s1")
    assert not (repo["scratch"] / "scope-s1").exists()
    assert git(repo["main"], "branch", "--list", "scope-s1") == ""


def test_a_hook_makes_it_there_too(repo):
    _hooked(repo["main"], cow=True)
    out = _checkout(repo)
    assert out["worktree"] == str(_sc(repo)) and (_sc(repo) / "ignored.txt").is_file()
    assert _record(out["worktree"])["purpose"] == "scope"


def test_an_existing_checkout_is_reused_and_switched(repo):
    first = _checkout(repo)
    commit(first["worktree"], "b.txt")
    tip = commit(repo["main"], "c.txt")
    again = _checkout(repo, session="w2", sha=tip)
    assert again["worktree"] == first["worktree"] and again["created"] is False
    assert git(again["worktree"], "rev-parse", "HEAD") == tip
    assert again["owner"]["session"] == "w2" and _record(again["worktree"])["owner"] == "w2"


def test_a_scope_made_in_the_old_scratch_place_is_reused_there(repo):
    """A live milestone's scope from before claunch-t9ska.3: registered at
    ``<scratch>/scope-<id>`` with the legacy owner file. It is reused where it
    is; nothing new is made under the worktrees dir."""
    old = repo["scratch"] / "scope-s1"
    git(repo["main"], "worktree", "add", "-q", "-b", "scope/s1", str(old), repo["tip"])
    admin = Path(git(old, "rev-parse", "--absolute-git-dir"))
    (admin / milestone.SCOPE_OWNER).write_text(json.dumps({"session": "w1", "scope": "s1"}),
                                               encoding="utf-8")
    tip = commit(repo["main"], "c.txt")
    out = _checkout(repo, sha=tip)
    assert out["worktree"] == str(old) and out["created"] is False
    assert git(old, "rev-parse", "HEAD") == tip and not _sc(repo).exists()
    # and the old place prunes through the same rules
    _merge(repo, str(old))
    got = _prune(repo, Board(s1="closed"))
    assert got["removed"] == [str(old)] and not old.exists()


def test_a_scope_found_by_its_branch_wherever_it_was_moved(repo, tmp_path):
    moved = tmp_path / "elsewhere" / "w2-s1"
    git(repo["main"], "worktree", "add", "-q", "-b", "scope/s1", str(moved), repo["tip"])
    out = _checkout(repo)
    assert out["worktree"] == str(moved) and out["created"] is False
    assert not _sc(repo).exists()


def test_a_left_branch_starts_over_at_the_tip(repo):
    git(repo["main"], "branch", "scope/s1", "master")
    tip = commit(repo["main"], "c.txt")
    out = _checkout(repo, sha=tip)
    assert out["created"] and git(out["worktree"], "rev-parse", "HEAD") == tip


def test_a_leftover_directory_inside_the_repository_is_refused(repo):
    """A directory without its ``.git`` under the main checkout (what a
    ``partial`` prune leaves at ``<worktrees_dir>/sc/scope-<id>``) is not
    reused: git there answers as the main checkout, and ``switch -C`` would
    move the main checkout's branch."""
    leftover = _sc(repo)
    assert repo["main"] in leftover.parents, "the case is a directory inside the checkout"
    leftover.mkdir(parents=True)
    (leftover / "f.txt").write_text("leftover", encoding="utf-8")
    before = (git(repo["main"], "symbolic-ref", "--short", "HEAD"),
              git(repo["main"], "rev-parse", "HEAD"))
    with pytest.raises(milestone.MilestoneError, match="not a worktree"):
        _checkout(repo)
    assert (git(repo["main"], "symbolic-ref", "--short", "HEAD"),
            git(repo["main"], "rev-parse", "HEAD")) == before
    assert git(repo["main"], "branch", "--list", "scope/s1") == ""


def test_a_foreign_directory_in_the_scratch_is_not_touched(repo):
    other = repo["scratch"] / "scope-s1"
    other.mkdir()
    (other / "x").write_text("x", encoding="utf-8")
    out = _checkout(repo)
    assert out["worktree"] == str(_sc(repo))
    assert (other / "x").read_text(encoding="utf-8") == "x"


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
    assert "would be lost (first: a.txt)" in got["kept"][0]["reason"]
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


def _linked_checkout(repo, tmp_path):
    out = _checkout(repo)
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "keep.bin").write_text("x", encoding="utf-8")
    sub = Path(out["worktree"]) / "Engine"
    sub.mkdir()
    (sub / ".gitignore").write_text("*\n", encoding="utf-8")
    git(out["worktree"], "add", "-f", "Engine/.gitignore")
    git(out["worktree"], "commit", "-qm", "ignore Engine")
    _merge(repo, out["worktree"])
    _link(shared, sub / "Binaries")
    return out, shared, sub / "Binaries"


def test_with_link_removal_off_a_checkout_holding_a_link_stays(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(worktree_remove, "REMOVE_LINKS", False)
    out, shared, link = _linked_checkout(repo, tmp_path)
    got = _prune(repo, Board(s1="closed"))
    assert got["removed"] == []
    assert got["kept"][0]["reason"] == f"holds a link or junction: {link}"
    assert (shared / "keep.bin").is_file() and Path(out["worktree"]).is_dir()


def test_a_link_in_a_scope_checkout_is_removed_as_itself(repo, tmp_path, monkeypatch):
    """claunch-t9ska.4: the checkout goes, the link as itself; its target stays."""
    monkeypatch.setattr(worktree_remove, "REMOVE_LINKS", True)
    out, shared, _ = _linked_checkout(repo, tmp_path)
    got = _prune(repo, Board(s1="closed"))
    assert got["removed"] == [out["worktree"]], got
    assert (shared / "keep.bin").read_text(encoding="utf-8") == "x"
    assert not Path(out["worktree"]).exists()


def _moved_and_linked(repo, tmp_path):
    """th-a0dbf0 m-79c2ad96 (w2, sz-m1): the scope checkout was moved by
    hand to another place, registered there, and ``<scratch>/scope-<id>``
    is a junction to it. Inside it, a junction to a shared tree with a
    marker file (I10)."""
    moved = tmp_path / "elsewhere" / "w2-s1"
    git(repo["main"], "worktree", "add", "-q", "-b", "scope/s1", str(moved), repo["tip"])
    admin = Path(git(moved, "rev-parse", "--absolute-git-dir"))
    (admin / milestone.SCOPE_OWNER).write_text(json.dumps({"session": "w1", "scope": "s1"}),
                                               encoding="utf-8")
    alias = repo["scratch"] / "scope-s1"
    _link(moved, alias)
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "marker.txt").write_text("keep", encoding="utf-8")
    (moved / ".gitignore").write_text("Binaries\n", encoding="utf-8")
    git(moved, "add", ".gitignore")
    git(moved, "commit", "-qm", "ignore Binaries")
    _link(shared, moved / "Binaries")
    return moved, alias, shared


def test_a_scratch_junction_to_a_moved_checkout_is_never_followed(repo, tmp_path):
    from claude_launcher.worktree_clone import links

    moved, alias, shared = _moved_and_linked(repo, tmp_path)
    out = _checkout(repo, sha=git(moved, "rev-parse", "HEAD"))
    assert out["worktree"] == str(moved) and out["created"] is False
    assert any("is a link; not followed" in n for n in out["notes"])
    assert links.classify(alias) == links.DIR_LINK
    # removing through the link is refused: the checkout and the marker stay
    refused = worktree_remove.remove(str(repo["main"]), str(alias), session="w1")
    assert refused["state"] == worktree_remove.KEPT, refused
    assert links.classify(alias) == links.DIR_LINK and (moved / "a.txt").is_file()
    # an unfinished scope keeps both
    got = _prune(repo, Board(s1="open"), scratch=str(repo["scratch"]))
    assert got["removed"] == [] and got["unlinked"] == []
    assert links.classify(alias) == links.DIR_LINK and (moved / "a.txt").is_file()
    assert (shared / "marker.txt").read_text(encoding="utf-8") == "keep"


def test_a_done_moved_checkout_goes_by_its_registered_path_and_the_link_by_itself(repo,
                                                                                  tmp_path):
    from claude_launcher.worktree_clone import links

    moved, alias, shared = _moved_and_linked(repo, tmp_path)
    _merge(repo, str(moved))
    got = _prune(repo, Board(s1="closed"), scratch=str(repo["scratch"]))
    assert got["removed"] == [str(moved)] and got["unlinked"] == [str(alias)], got
    assert not os.path.lexists(moved) and links.classify(alias) == links.MISSING
    assert (shared / "marker.txt").read_text(encoding="utf-8") == "keep"
    assert repo["scratch"].is_dir()


def _held(monkeypatch, name, times):
    """``os.unlink`` of a file named ``name`` fails ``times`` times, as a
    file another process holds."""
    real = os.unlink
    left = [times]

    def unlink(p, *a, **kw):
        if os.path.basename(str(p)) == name and left[0]:
            left[0] -= 1
            raise PermissionError(13, "held", str(p))
        return real(p, *a, **kw)

    monkeypatch.setattr(worktree_remove.os, "unlink", unlink)
    monkeypatch.setattr(worktree_remove.os, "chmod", lambda *a, **kw: None)
    return left


def test_a_held_file_is_retried_once_and_then_removed(repo, monkeypatch):
    out = _checkout(repo)
    left = _held(monkeypatch, "a.txt", 1)
    got = _prune(repo, Board(s1="closed"))
    assert left == [0]
    assert got["removed"] == [out["worktree"]] and got["kept"] == got["partial"] == []
    assert not Path(out["worktree"]).exists()


def test_a_file_still_held_after_the_retry_leaves_a_partial_that_prunes_later(repo,
                                                                              monkeypatch):
    out = _checkout(repo)
    _held(monkeypatch, "a.txt", 4)  # each walk tries twice (chmod, then unlink again)
    got = _prune(repo, Board(s1="closed"))
    assert got["removed"] == [] and got["kept"] == []
    [part] = got["partial"]
    assert part["scope"] == "s1" and part["left"][0].endswith("a.txt")
    assert "scope-s1" in git(repo["main"], "worktree", "list"), "still registered"
    again = _prune(repo, Board(s1="closed"))
    assert again["removed"] == [out["worktree"]], again
    assert not Path(out["worktree"]).exists()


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
    assert out["worktree"] == str(_sc(repo))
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
    _held(monkeypatch, "a.txt", 4)
    assert run("scope-prune", code=5)["partial"][0]["worktree"] == s2
