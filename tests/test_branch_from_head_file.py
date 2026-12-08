"""``worktree.current_branch`` reads the checkout's ``HEAD`` file.

It used to ask git (``rev-parse --abbrev-ref HEAD``), one child process per
directory per branch-cache TTL -- 128 spawns a minute on a busy daemon for a
fact that is four lines of text on disk (measured 2026-11-30). These tests
pin the replacement to git's own answer on every checkout shape this machine
has: an ordinary checkout, a linked worktree, a subdirectory of either, a
detached HEAD, a bare repository, and a directory that is no checkout at all.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from claude_launcher import worktree


def git(*args, cwd):
    done = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def oracle(cwd) -> str:
    """What git itself says -- the answer the file read must reproduce."""
    done = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(cwd),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if done.returncode != 0:
        return ""
    text = (done.stdout or "").strip()
    return "" if text == "HEAD" else text


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git("init", "-q", "-b", "trunk", cwd=root)
    git("config", "user.email", "t@example.invalid", cwd=root)
    git("config", "user.name", "t", cwd=root)
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    git("add", "-A", cwd=root)
    git("commit", "-qm", "first", cwd=root)
    return root


def test_an_ordinary_checkout_reads_its_branch(repo):
    assert worktree.current_branch(repo) == "trunk"
    assert worktree.current_branch(repo) == oracle(repo)


def test_a_subdirectory_of_a_checkout_reads_the_same_branch(repo):
    deep = repo / "one" / "two"
    deep.mkdir(parents=True)
    assert worktree.current_branch(deep) == "trunk"
    assert worktree.current_branch(deep) == oracle(deep)


def test_a_linked_worktree_reads_the_branch_of_its_gitdir(repo, tmp_path):
    linked = tmp_path / "linked"
    git("worktree", "add", "-q", "-b", "round", str(linked), cwd=repo)
    # The shape that separates this case: .git is a FILE pointing at the
    # common directory's worktrees/<name>/, where HEAD lives.
    assert (linked / ".git").is_file()
    assert worktree.current_branch(linked) == "round"
    assert worktree.current_branch(linked) == oracle(linked)


def test_a_detached_head_answers_empty(repo):
    head = git("rev-parse", "HEAD", cwd=repo)
    git("checkout", "-q", "--detach", head, cwd=repo)
    assert worktree.current_branch(repo) == ""
    assert oracle(repo) == ""


def test_a_bare_repository_reads_the_branch_beside_objects(repo, tmp_path):
    bare = tmp_path / "bare.git"
    git("clone", "-q", "--bare", str(repo), str(bare), cwd=tmp_path)
    assert worktree.current_branch(bare) == "trunk"
    assert worktree.current_branch(bare) == oracle(bare)


def test_an_unborn_branch_answers_empty_like_git(tmp_path):
    """A fresh repository's HEAD names a branch no commit has reached; git
    says there is none, and so must this."""
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    git("init", "-q", "-b", "unborn", cwd=fresh)
    assert oracle(fresh) == ""
    assert worktree.current_branch(fresh) == ""


def test_a_directory_that_is_no_checkout_answers_empty(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert worktree.current_branch(plain) == ""
    assert oracle(plain) == ""


def test_an_unreadable_head_answers_empty_rather_than_raising(repo, monkeypatch):
    head = repo / ".git" / "HEAD"
    head.write_text("ref: refs/heads/trunk\n", encoding="utf-8")
    if os.name == "nt":
        # chmod(0o000) only sets the read-only bit on Windows and the file
        # stays readable, so the read is refused the way an unreadable file
        # refuses it. POSIX keeps the real permission below.
        real_read = Path.read_text

        def refuse(self, *args, **kwargs):
            if self == head:
                raise PermissionError(13, "Permission denied", str(self))
            return real_read(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", refuse)
        assert worktree.current_branch(repo) == ""
        return
    head.chmod(0o000)
    try:
        assert worktree.current_branch(repo) == ""
    finally:
        head.chmod(0o644)


def test_the_reading_spawns_no_git(repo, monkeypatch):
    """The whole point: no child process. Any git call fails the test."""
    from claude_launcher import worktree as mod

    def boom(*args, **kwargs):  # pragma: no cover - only runs on regression
        raise AssertionError(f"current_branch spawned git: {args}")

    monkeypatch.setattr(mod.subprocess, "run", boom)
    assert worktree.current_branch(repo) == "trunk"


def _repo_at(path, branch):
    path.mkdir(parents=True)
    git("init", "-q", "-b", branch, cwd=path)
    git("config", "user.email", "t@example.invalid", cwd=path)
    git("config", "user.name", "t", cwd=path)
    (path / "f.txt").write_text(branch, encoding="utf-8")
    git("add", "-A", cwd=path)
    git("commit", "-qm", branch, cwd=path)
    return path


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs a privilege there")
def test_a_symlinked_directory_answers_through_its_target(tmp_path):
    """git resolves the physical path before it looks for a repository. The
    link's own parent is a different checkout here, so answering from it
    would name the wrong repository's branch."""
    other = _repo_at(tmp_path / "other", "branch-other")
    home = _repo_at(tmp_path / "home", "branch-home")
    link = home / "link"
    os.symlink(str(other), str(link), target_is_directory=True)
    assert oracle(link) == "branch-other"
    assert worktree.current_branch(link) == "branch-other"


def test_a_fixture_directory_that_looks_bare_does_not_end_the_walk(repo):
    """``HEAD`` plus ``objects`` is not a git directory: git also wants
    ``refs``. A fixtures tree shaped like one used to stop the walk and
    answer "no branch" for the checkout above it."""
    fixture = repo / "fixtures"
    (fixture / "objects").mkdir(parents=True)
    (fixture / "HEAD").write_text("ref: refs/heads/not-a-repo\n", encoding="utf-8")
    below = fixture / "sample"
    below.mkdir()
    assert oracle(below) == "trunk"
    assert worktree.current_branch(below) == "trunk"
