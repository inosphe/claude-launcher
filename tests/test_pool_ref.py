"""The measuring ref of a window request (claunch-i5bqz.19,
``claude_launcher/pool_ref.py``): HEAD for a clean tree, a snapshot commit of the
working directory otherwise, neither touching the checkout's branch or index."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from claude_launcher import pool_ref


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=master",
         "-C", str(cwd), *args],
        check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    top = tmp_path / "repo"
    top.mkdir()
    _git(top, "init", "-q")
    (top / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    (top / "a.py").write_text("a = 1\n", encoding="utf-8")
    _git(top, "add", "-A")
    _git(top, "commit", "-q", "-m", "first")
    return top


def test_a_clean_tree_is_reported_as_head_and_makes_no_commit(repo):
    head = _git(repo, "rev-parse", "HEAD")
    made = pool_ref.make(str(repo), "t1")
    assert made["commit"] == head and made["snapshot"] is False
    assert made["tree"] == _git(repo, "rev-parse", "HEAD^{tree}")
    assert made["name"] == "refs/claunch/window/t1"
    assert _git(repo, "rev-parse", made["name"]) == head
    assert _git(repo, "rev-list", "--count", "--all") == "1"


def test_changes_become_a_snapshot_commit_over_head_and_the_checkout_is_untouched(repo):
    head = _git(repo, "rev-parse", "HEAD")
    (repo / "a.py").write_text("a = 2\n", encoding="utf-8")
    (repo / "new.py").write_text("n = 1\n", encoding="utf-8")
    (repo / "ignored.log").write_text("noise\n", encoding="utf-8")
    _git(repo, "add", "new.py")        # a staged file: the index stays as the user left it
    index_before = _git(repo, "diff", "--cached", "--name-only")
    status_before = _git(repo, "status", "--porcelain")
    made = pool_ref.make(str(repo), "t2")
    assert made["snapshot"] is True and made["commit"] != head
    assert _git(repo, "rev-parse", f"{made['commit']}^") == head
    assert _git(repo, "rev-parse", f"{made['commit']}^{{tree}}") == made["tree"]
    assert _git(repo, "show", f"{made['commit']}:a.py") == "a = 2"
    names = _git(repo, "ls-tree", "-r", "--name-only", made["commit"]).splitlines()
    assert "new.py" in names and "ignored.log" not in names
    # The branch, the index and the working tree are as they were.
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "master"
    assert _git(repo, "diff", "--cached", "--name-only") == index_before
    assert _git(repo, "status", "--porcelain") == status_before


def test_the_snapshot_lists_the_untracked_files_it_carries(repo):
    (repo / "u1.py").write_text("1\n", encoding="utf-8")
    (repo / "u2.py").write_text("2\n", encoding="utf-8")
    made = pool_ref.make(str(repo), "t3")
    assert made["untracked"] == ["u1.py", "u2.py"] and made["untracked_total"] == 2


def test_without_untracked_the_snapshot_takes_the_tracked_changes_only(repo):
    (repo / "a.py").write_text("a = 3\n", encoding="utf-8")
    (repo / "u.py").write_text("u = 1\n", encoding="utf-8")
    made = pool_ref.make(str(repo), "t4", untracked=False)
    names = _git(repo, "ls-tree", "-r", "--name-only", made["commit"]).splitlines()
    assert "u.py" not in names and _git(repo, "show", f"{made['commit']}:a.py") == "a = 3"
    assert made["untracked_total"] == 0


def test_snapshots_do_not_pile_up_each_is_a_child_of_head(repo):
    head = _git(repo, "rev-parse", "HEAD")
    (repo / "a.py").write_text("a = 4\n", encoding="utf-8")
    first = pool_ref.make(str(repo), "t5")
    (repo / "a.py").write_text("a = 5\n", encoding="utf-8")
    second = pool_ref.make(str(repo), "t6")
    assert _git(repo, "rev-parse", f"{first['commit']}^") == head
    assert _git(repo, "rev-parse", f"{second['commit']}^") == head
    assert first["name"] != second["name"]       # one name per request: nothing is moved


def test_a_touched_file_that_changes_no_content_is_no_snapshot(repo):
    head = _git(repo, "rev-parse", "HEAD")
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")   # same bytes
    (repo / "a.py").touch()
    made = pool_ref.make(str(repo), "t7")
    assert made["snapshot"] is False and made["commit"] == head


def test_a_directory_that_is_no_repository_makes_no_ref(tmp_path):
    assert pool_ref.make(str(tmp_path), "t8") is None


def test_only_window_refs_are_deleted_locally(repo):
    made = pool_ref.make(str(repo), "t9")
    assert pool_ref.delete_local(str(repo), "refs/heads/master") is False
    assert pool_ref.delete_local(str(repo), "refs/claunch/pool/x") is False
    assert _git(repo, "rev-parse", "refs/heads/master")
    assert pool_ref.list_local(str(repo)) == [made["name"]]
    assert pool_ref.delete_local(str(repo), made["name"]) is True
    assert pool_ref.list_local(str(repo)) == []


def test_tokens_are_unique():
    assert len({pool_ref.new_token() for _ in range(200)}) == 200
    assert pool_ref.pool_ref("g1.2") == "refs/claunch/pool/g1.2"
    assert Path(pool_ref.window_ref("x")).name == "x"


# ---- the remote a pool ref went to (claunch-r1u0c) -------------------------- #

@pytest.mark.parametrize("url, public", [
    ("https://user:ghp_secret@github.example/o/r.git", "https://github.example/o/r.git"),
    ("https://ghp_secret@github.example/o/r", "https://github.example/o/r"),
    ("https://a@b:tok@github.example/o/r", "https://github.example/o/r"),
    ("ssh://git:tok@github.example:22/o/r.git", "ssh://github.example:22/o/r.git"),
    ("git@github.example:o/r.git", "git@github.example:o/r.git"),
    ("https://github.example/o/r.git", "https://github.example/o/r.git"),
    ("C:\\works\\claunch", "C:\\works\\claunch"),
    ("", ""),
])
def test_public_url_takes_the_userinfo_off_a_scheme_url(url, public):
    assert pool_ref.public_url(url) == public
    assert "tok" not in public and "secret" not in public


@pytest.mark.parametrize("a, b", [
    ("https://github.example/Org/Repo.git", "https://github.example/org/repo"),
    ("https://u:t@github.example/o/r.git/", "git@github.example:o/r"),
    ("ssh://git@github.example:22/o/r", "https://github.example/o/r.git"),
    ("C:\\works\\r", "c:/works/r/"),
    ("file:///C:/works/r.git", "C:\\works\\r"),
    ("file:///srv/git/r", "/srv/git/r.git"),
])
def test_repo_key_is_one_for_one_repository(a, b):
    assert pool_ref.repo_key(a) == pool_ref.repo_key(b) != ""


@pytest.mark.parametrize("a, b", [
    ("https://github.com/inosphe/claude-launcher.git",
     "https://github.ncsoft.com/RnIAgentDev/claunch.git"),
    ("https://github.example/o/r", "https://github.example/o/r2"),
    ("git@github.example:o/r", "git@other.example:o/r"),
])
def test_repo_key_tells_two_repositories_apart(a, b):
    assert pool_ref.repo_key(a) != pool_ref.repo_key(b)


def test_remote_url_says_no_credentials(repo):
    _git(repo, "remote", "add", "up", "https://user:ghp_secret@github.example/o/r.git")
    assert pool_ref.remote_url(str(repo), "up") == "https://github.example/o/r.git"
    assert pool_ref.remote_url(str(repo), "up", push=True) == "https://github.example/o/r.git"
    assert pool_ref.remote_url(str(repo), "nope") is None
