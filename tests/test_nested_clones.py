"""claunch-t9ska.19: a session tree's deletion never takes a nested git clone's work.

A directory below the tree top whose ``.git`` is a directory is a git clone
(something ``git clone`` or ``git init`` made). The deletion walk meets it
and judges it (``worktree_remove.clone_verdict``), links never followed:

* anchored (a remote outside the tree -- network URL, or a local path not
  under the tree, compared as written): git decides. Clean, no stash, every
  commit on a remote-tracking ref -> the clone goes; otherwise it stays.
* unanchored (no remote, or only remotes inside the tree): a clone under a
  name pytest makes -- a ``popen-gw<N>`` component, or a ``test_<name><N>``
  or ``tmp_path_factory.mktemp`` name (``repo-templates0``, ``explicit0-wt``;
  claunch-ef0q8) directly under a pytest basetemp root -- is a test fixture
  and goes; anywhere else only an empty repository goes -- one with a commit
  or a change stays as ``unanchored_clone``. A basetemp root holds at least
  one strict pytest name and at least nine tenths of its entries are strict
  pytest names (the rest may be mktemp names or a few plain ones).

Real git and real junctions throughout.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from claude_launcher import worktree_remove
from claude_launcher.daemon import tree_delete
from claude_launcher.worktree_clone import links

pytestmark = pytest.mark.worktree

WINDOWS = sys.platform == "win32"


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=True).stdout


def _build_repo(root):
    git("init", "-q", "-b", "master", cwd=root)
    git("config", "user.email", "t@example.invalid", cwd=root)
    git("config", "user.name", "t", cwd=root)
    (root / "f.txt").write_text("x\n", encoding="utf-8")
    git("add", "f.txt", cwd=root)
    git("commit", "-q", "-m", "init", cwd=root)


@pytest.fixture
def repo(tmp_path, repo_template):
    return repo_template("nested-clones", _build_repo, tmp_path / "repo")


def junction(target: Path, at: Path) -> None:
    at.parent.mkdir(parents=True, exist_ok=True)
    if WINDOWS:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(at), str(target)],
                       capture_output=True, check=True)
    else:
        os.symlink(str(target), str(at), target_is_directory=True)
    assert links.is_link(at)


def _ident(at: Path) -> None:
    git("config", "user.email", "t@example.invalid", cwd=at)
    git("config", "user.name", "t", cwd=at)


def _unanchored_clone(at: Path, *, commit: bool = True, source: Path | None = None) -> Path:
    """A ``git init`` clone of its own (no remote): what a test or an agent
    makes under scratch."""
    at.parent.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "master", str(at), cwd=at.parent)
    _ident(at)
    if commit:
        (at / "work.txt").write_text("w\n", encoding="utf-8")
        git("add", "work.txt", cwd=at)
        git("commit", "-q", "-m", "work", cwd=at)
    return at


def _anchored_clone(at: Path, remote: Path, seed: Path | None = None) -> Path:
    """A clone whose origin is the bare ``remote``, with master pushed:
    clean and on its remote. ``remote`` is made with one commit on master
    through a seed checkout besides it (``seed``, default beside the bare
    repository) the first time."""
    if not (remote / "refs" / "heads" / "master").exists():
        seed = seed or (remote.parent / (remote.name + ".seed"))
        remote.parent.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "--bare", str(remote), cwd=remote.parent)
        seed.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "-b", "master", str(seed), cwd=seed.parent)
        _ident(seed)
        (seed / "f.txt").write_text("x\n", encoding="utf-8")
        git("add", "f.txt", cwd=seed)
        git("commit", "-q", "-m", "init", cwd=seed)
        git("remote", "add", "origin", str(remote), cwd=seed)
        git("push", "-q", "-u", "origin", "master", cwd=seed)
    at.parent.mkdir(parents=True, exist_ok=True)
    git("clone", "-q", str(remote), str(at), cwd=at.parent)
    _ident(at)
    return at


def _session(tmp_path: Path, name: str = "sess") -> Path:
    top = tmp_path / name
    top.mkdir()
    return top


# --------------------------------------------------------------------------- #
# the pattern and the shape test
# --------------------------------------------------------------------------- #

def test_the_pytest_artifact_pattern_is_one_and_pinned():
    pattern = worktree_remove.PYTEST_ARTIFACT_DIR
    for name in ("popen-gw0", "popen-gw12", "test_foo0", "test_a_v1_childs_request_lands0",
                 "test_the_directory_is_relocata0", "test_123"):
        assert pattern.match(name), name
    for name in ("popen-gw", "popen-gwX", "popen-gw1x", "popen-gw-1", "test_foo", "test_",
                 "work", "repo", "scratch", "pytest-durable-40445f2a"):
        assert not pattern.match(name), name


@pytest.mark.parametrize("url", [
    "git@host.example:org/repo.git",
    "host.example:org/repo.git",
    "ssh://git@host.example/org/repo",
    "https://host.example/org/repo.git",
])
def test_a_scp_like_or_scheme_remote_is_an_anchor(url, tmp_path):
    """Every remote form that is not a local path is outside the tree
    (s1433 msg-38e49beb5160): a scp-like ``host:path`` with or without a
    user anchors a clone."""
    top = _session(tmp_path)
    clone_dir = top / "scratch" / "work" / "repo"
    clone_dir.mkdir(parents=True)
    assert worktree_remove._remote_is_outside(
        url, str(clone_dir), worktree_remove._as_written(top))


def test_a_local_path_remote_is_not_an_anchor(tmp_path):
    top = _session(tmp_path)
    clone_dir = top / "scratch" / "work" / "repo"
    clone_dir.mkdir(parents=True)
    (top / "remote.git").mkdir()
    assert not worktree_remove._remote_is_outside(
        str(top / "remote.git"), str(clone_dir), worktree_remove._as_written(top))


def test_the_shape_is_read_below_the_top_only(tmp_path):
    top = tmp_path / "popen-gw1"
    inside = top / "scratch" / "work" / "repo"
    shaped = top / "pt" / "popen-gw0" / "repo"
    assert not worktree_remove._pytest_artifact(str(inside), worktree_remove._as_written(top))
    assert worktree_remove._pytest_artifact(str(shaped), worktree_remove._as_written(top))


# --------------------------------------------------------------------------- #
# unanchored clones: test shape goes, anything else goes only when empty
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("rel", [
    "scratch/pt2/popen-gw3/test_the_directory_is_relocata0/repo",
    "scratch/review-fixed-all/test_pr_preflight_base_must_be0/w",
])
def test_a_test_shaped_unanchored_clone_goes_with_the_tree(tmp_path, rel):
    top = _session(tmp_path)
    clone = _unanchored_clone(top / rel, commit=True)
    (top / "other.txt").write_text("o\n", encoding="utf-8")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is True and done["kept_clones"] == [], done
    assert not clone.exists() and not top.exists()


def test_a_user_directory_named_like_a_test_tmp_is_not_an_artifact(tmp_path):
    """A person's ``test_feature2`` beside their notes is no pytest basetemp:
    an unanchored clone with a commit in it stays (s1433 msg-38e49beb5160)."""
    top = _session(tmp_path)
    scratch = top / "scratch"
    clone = _unanchored_clone(scratch / "test_feature2" / "repo")
    (scratch / "notes.txt").write_text("n\n", encoding="utf-8")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False, done
    assert [r["code"] for r in done["kept_clones"]] == ["unanchored_clone"]
    assert clone.is_dir()


def test_a_test_tmp_dir_under_a_pytest_basetemp_root_is_an_artifact(tmp_path):
    """The test_*<N> rule needs its parent to read as a pytest basetemp
    root: every entry there is a pytest-made name."""
    top = _session(tmp_path)
    root = top / "scratch" / "pt-abc"
    (root / "test_other0").mkdir(parents=True)
    clone = _unanchored_clone(root / "test_feature2" / "repo")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is True and done["kept_clones"] == [], done
    assert not clone.exists()


def test_a_popen_worker_directory_is_an_artifact_in_a_mixed_parent(tmp_path):
    top = _session(tmp_path)
    root = top / "scratch" / "mixed"
    (root / "notes").mkdir(parents=True)
    clone = _unanchored_clone(root / "popen-gw4" / "work")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is True and done["kept_clones"] == [], done
    assert not clone.exists()


def test_the_mktemp_pattern_is_pinned():
    pattern = worktree_remove.PYTEST_MKTEMP_DIR
    for name in ("repo-templates0", "dataschema-js0", "explicit0", "explicit0-wt",
                 "fresh-cut0-wt", "upstream0-clone", "repo-templates12"):
        assert pattern.match(name), name
    for name in ("repo-templates", "wt", "work", "scratch", "tree-checkout", "run",
                 "-wt", "test_dimmed"):
        assert not pattern.match(name), name


@pytest.mark.parametrize("name", [
    "repo-templates0", "explicit0", "explicit0-wt", "fresh-cut0-wt", "upstream0-clone",
])
def test_an_unanchored_clone_under_a_mktemp_name_of_a_basetemp_root_goes(tmp_path, name):
    """A ``tmp_path_factory.mktemp`` name below a pytest basetemp root is a
    test fixture too (claunch-ef0q8): the root holds strict pytest names
    beside it."""
    top = _session(tmp_path)
    root = top / "scratch" / "pt3"
    for n in range(9):
        (root / f"test_sample{n}0").mkdir(parents=True)
    clone = _unanchored_clone(root / name / "repo")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is True and done["kept_clones"] == [], done
    assert not clone.exists()


def test_a_user_directory_with_one_test_name_and_numbered_dirs_is_not_a_basetemp(tmp_path):
    """``test_api1``, ``project2``, ``v3`` in a person's directory are not a
    pytest basetemp: the strict shape must hold at least nine tenths of the
    entries, so a clone under ``project2`` with a commit stays (s1433
    msg-a7e9d8435db6)."""
    top = _session(tmp_path)
    root = top / "scratch" / "user"
    for name in ("test_api1", "project2", "v3"):
        (root / name).mkdir(parents=True)
    clone = _unanchored_clone(root / "project2" / "repo")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False, done
    assert [r["code"] for r in done["kept_clones"]] == ["unanchored_clone"]
    assert clone.is_dir()


def test_a_numbered_directory_without_a_pytest_name_is_not_a_basetemp_root(tmp_path):
    """``run1``, ``run2`` are no pytest basetemp: a clone with a commit under
    one stays (the mktemp pattern alone does not make a root)."""
    top = _session(tmp_path)
    root = top / "scratch" / "runs"
    (root / "run1").mkdir(parents=True)
    (root / "run2").mkdir()
    clone = _unanchored_clone(root / "run1" / "repo")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False, done
    assert [r["code"] for r in done["kept_clones"]] == ["unanchored_clone"]
    assert clone.is_dir()


def test_a_basetemp_root_may_hold_a_few_plain_names_beside_its_test_dirs(tmp_path):
    """A test may make one plain ``tree-checkout`` beside its tmp dirs: a root
    at or above 90% strict names still counts as a basetemp (s1433-u pt3
    shape), and a clone under one of its ``test_*<N>`` dirs goes."""
    top = _session(tmp_path)
    root = top / "scratch" / "pt3"
    for n in range(9):
        (root / f"test_sample{n}0").mkdir(parents=True)
    (root / "tree-checkout").mkdir()
    clone = _unanchored_clone(root / "test_sample00" / "repo")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is True and done["kept_clones"] == [], done
    assert not clone.exists()


def test_a_root_below_the_strict_ratio_is_not_a_basetemp(tmp_path):
    """Eight strict names beside two plain ones is 80%: below the guard, so
    the root is not a basetemp and the clone under its test dir stays."""
    top = _session(tmp_path)
    root = top / "scratch" / "mixed"
    for n in range(8):
        (root / f"test_sample{n}0").mkdir(parents=True)
    (root / "notes-a").mkdir()
    (root / "notes-b").mkdir()
    clone = _unanchored_clone(root / "test_sample00" / "repo")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False, done
    assert [r["code"] for r in done["kept_clones"]] == ["unanchored_clone"]
    assert clone.is_dir()


def test_a_plain_name_in_a_basetemp_root_is_not_an_artifact(tmp_path):
    """Only strict or mktemp-shaped entries under a basetemp root are test
    artifacts; a plain ``tree-checkout`` there keeps a clone with a commit."""
    top = _session(tmp_path)
    root = top / "scratch" / "pt3"
    for n in range(9):
        (root / f"test_sample{n}0").mkdir(parents=True)
    clone = _unanchored_clone(root / "tree-checkout" / "repo")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False, done
    assert [r["code"] for r in done["kept_clones"]] == ["unanchored_clone"]
    assert clone.is_dir()


def test_the_strict_artifact_check_does_not_use_the_mktemp_widening(tmp_path):
    """``strict_pytest_artifact`` -- the test for a session's own worktree --
    takes only ``test_*<N>`` under an all-strict basetemp root or a
    ``popen-gw<N>`` component (s1433 msg-9737cb3fe9c6)."""
    top = _session(tmp_path)
    mixed = top / "scratch" / "pt3"
    for n in range(9):
        (mixed / f"test_sample{n}0").mkdir(parents=True)
    mktemp_clone = mixed / "repo-templates0" / "Game"
    mktemp_clone.mkdir(parents=True)
    plain = mixed / "test_sample00" / "Game"
    plain.mkdir()
    strict_root = top / "scratch" / "pt-strict"
    strict_clone = strict_root / "test_other0" / "Game"
    strict_clone.mkdir(parents=True)
    worker_clone = top / "scratch" / "mixed" / "popen-gw2" / "Game"
    worker_clone.mkdir(parents=True)
    written = worktree_remove._as_written(top)
    assert worktree_remove._pytest_artifact(
        str(mktemp_clone), written, worktree_remove._basetemp_root, allow_mktemp=True)
    assert not worktree_remove._pytest_artifact(
        str(mktemp_clone), written, worktree_remove._basetemp_root_strict, allow_mktemp=False)
    assert not worktree_remove.strict_pytest_artifact(str(plain), top), (
        "pt3 is mixed, so its strict-named child is not a strict artifact")
    assert worktree_remove.strict_pytest_artifact(str(strict_clone), top)
    assert worktree_remove.strict_pytest_artifact(str(worker_clone), top)
    assert not worktree_remove.strict_pytest_artifact(str(mktemp_clone), top)


def test_an_unanchored_clone_outside_a_test_path_with_commits_is_kept(tmp_path):
    top = _session(tmp_path)
    clone = _unanchored_clone(top / "scratch" / "work" / "mine")
    (top / "scratch" / "note.txt").write_text("n\n", encoding="utf-8")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False, done
    assert [r["code"] for r in done["kept_clones"]] == ["unanchored_clone"]
    assert os.path.normcase(done["kept_clones"][0]["path"]) == os.path.normcase(str(clone))
    assert (clone / "work.txt").read_text(encoding="utf-8") == "w\n"
    assert not (top / "scratch" / "note.txt").exists(), "the rest of the tree went"


def test_an_unanchored_clone_with_only_a_change_is_kept(tmp_path):
    top = _session(tmp_path)
    clone = _unanchored_clone(top / "scratch" / "work" / "mine", commit=False)
    (clone / "notes.txt").write_text("n\n", encoding="utf-8")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False
    assert done["kept_clones"][0]["code"] == "unanchored_clone"
    assert clone.is_dir()


def test_an_empty_unanchored_clone_goes(tmp_path):
    top = _session(tmp_path)
    clone = _unanchored_clone(top / "scratch" / "work" / "empty", commit=False)
    assert not [p for p in clone.iterdir() if p.name != ".git"]
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is True and done["kept_clones"] == [], done
    assert not top.exists()


# --------------------------------------------------------------------------- #
# anchored clones: git decides, whatever the path shape
# --------------------------------------------------------------------------- #

def test_a_clean_anchored_clone_on_its_remote_goes(tmp_path):
    top = _session(tmp_path)
    clone = _anchored_clone(top / "scratch" / "work" / "repo", tmp_path / "remote.git")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is True and done["kept_clones"] == [], done
    assert not clone.exists()


@pytest.mark.parametrize("change, code", [
    ("untracked", "changes"),
    ("modified", "changes"),
    ("stash", "stash"),
    ("commit", "unpushed"),
])
def test_an_anchored_clone_with_work_stays_and_says_why(tmp_path, change, code):
    top = _session(tmp_path)
    clone = _anchored_clone(top / "scratch" / "work" / "repo", tmp_path / "remote.git")
    if change == "untracked":
        (clone / "new.txt").write_text("n\n", encoding="utf-8")
    elif change == "modified":
        (clone / "f.txt").write_text("changed\n", encoding="utf-8")
    elif change == "stash":
        (clone / "f.txt").write_text("stashed\n", encoding="utf-8")
        git("stash", "-q", cwd=clone)
    elif change == "commit":
        (clone / "w.txt").write_text("w\n", encoding="utf-8")
        git("add", "w.txt", cwd=clone)
        git("commit", "-q", "-m", "local", cwd=clone)
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False, done
    assert [r["code"] for r in done["kept_clones"]] == [code], done["kept_clones"]
    assert clone.is_dir() and (clone / ".git").is_dir()


def _tagged_remote(tmp_path: Path) -> Path:
    """A bare remote like googletest's origin (claunch-cy8jk): master, and
    release tags -- annotated and lightweight -- on commits no branch of
    the remote reaches (the side branch they were made on is gone)."""
    remote = tmp_path / "tagged.git"
    seed = tmp_path / "tagged.seed"
    _anchored_clone(tmp_path / "unused", remote, seed=seed)
    git("checkout", "-q", "-b", "side", cwd=seed)
    for i in (1, 2):
        (seed / "rel.txt").write_text(f"{i}\n", encoding="utf-8")
        git("add", "rel.txt", cwd=seed)
        git("commit", "-q", "-m", f"release {i}", cwd=seed)
    git("tag", "-a", "-m", "r", "release-1.7.0", cwd=seed)
    git("tag", "v1.14.0", "HEAD~1", cwd=seed)
    git("push", "-q", "origin", "--tags", cwd=seed)
    git("checkout", "-q", "master", cwd=seed)
    git("branch", "-q", "-D", "side", cwd=seed)
    return remote


def _googletest_clone(at: Path, remote: Path) -> Path:
    """What CMake FetchContent leaves: a clone with detached HEAD at a
    fetched tag, every tag in packed-refs, no loose tag, no FETCH_HEAD."""
    clone = _anchored_clone(at, remote)
    git("-c", "advice.detachedHead=false", "checkout", "-q", "v1.14.0", cwd=clone)
    assert not [f for f in (clone / ".git" / "refs" / "tags").rglob("*") if f.is_file()]
    assert "refs/tags/v1.14.0" in (clone / ".git" / "packed-refs").read_text(encoding="utf-8")
    assert not (clone / ".git" / "FETCH_HEAD").exists()
    return clone


def test_a_fetchcontent_clone_whose_only_extra_commits_are_fetched_tags_goes(tmp_path):
    """claunch-cy8jk: 24 of 46 shelter-zero-2 scope checkouts were left
    partial on Tests/build/_deps/googletest-src, kept as unpushed because
    rev-list --all counted the commits of its release tags."""
    top = _session(tmp_path)
    clone = _googletest_clone(top / "Tests" / "build" / "_deps" / "googletest-src",
                              _tagged_remote(tmp_path))
    assert git("rev-list", "--all", "--not", "--remotes", cwd=clone).strip(), \
        "the old rule's question still finds the tagged commits"
    assert worktree_remove.clone_verdict(str(clone), top) == ("", "")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is True and done["kept_clones"] == [], done
    assert not clone.exists()


@pytest.mark.parametrize("work", ["branch", "detached", "local-tag", "notes", "original"])
def test_a_tagged_clone_with_a_commit_of_its_own_stays(tmp_path, work):
    """A real local commit keeps the clone wherever it is reached from: a
    local branch, a detached HEAD, or a tag made in the clone."""
    top = _session(tmp_path)
    clone = _googletest_clone(top / "deps" / "googletest-src", _tagged_remote(tmp_path))
    if work == "branch":
        git("checkout", "-q", "-b", "mine", cwd=clone)
    (clone / "w.txt").write_text("w\n", encoding="utf-8")
    git("add", "w.txt", cwd=clone)
    git("commit", "-q", "-m", "local", cwd=clone)
    if work == "local-tag":
        git("tag", "kept-here", cwd=clone)
    elif work in ("notes", "original"):
        # s1433-bl: a commit held only by another local ref (refs/notes,
        # filter-branch's refs/original) is the clone's own too.
        git("update-ref", f"refs/{'notes/keep' if work == 'notes' else 'original/refs/heads/x'}",
            "HEAD", cwd=clone)
    if work in ("local-tag", "notes", "original"):
        git("-c", "advice.detachedHead=false", "checkout", "-q", "v1.14.0", cwd=clone)
    code, why = worktree_remove.clone_verdict(str(clone), top)
    assert code == "unpushed", (code, why)
    assert ("refs/tags/kept-here" in why) == (work == "local-tag"), why
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False and [r["code"] for r in done["kept_clones"]] == ["unpushed"]
    assert clone.is_dir()


def test_a_local_tag_on_a_fetched_commit_loses_nothing(tmp_path):
    top = _session(tmp_path)
    clone = _googletest_clone(top / "deps" / "googletest-src", _tagged_remote(tmp_path))
    git("tag", "also-here", "release-1.7.0^{}", cwd=clone)
    git("tag", "on-master", "origin/master", cwd=clone)
    assert worktree_remove.clone_verdict(str(clone), top) == ("", "")


def test_an_anchored_clone_with_an_unborn_head_goes(tmp_path):
    """Cloned from an empty remote: no commit at all, nothing to lose (the
    --all question answers nothing; a HEAD question would fail)."""
    top = _session(tmp_path)
    remote = tmp_path / "empty.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    clone = top / "deps" / "empty"
    clone.parent.mkdir(parents=True)
    git("clone", "-q", str(remote), str(clone), cwd=clone.parent)
    assert worktree_remove.clone_verdict(str(clone), top) == ("", "")


def test_a_reftable_clone_keeps_the_old_rule(tmp_path, monkeypatch):
    """No loose/packed split to read: every ref counts, as before."""
    top = _session(tmp_path)
    clone = _googletest_clone(top / "deps" / "googletest-src", _tagged_remote(tmp_path))
    monkeypatch.setattr(worktree_remove, "_tag_refs", lambda git_dir: None)
    assert worktree_remove.clone_verdict(str(clone), top)[0] == "unpushed"


def test_an_anchored_clone_under_a_test_path_is_still_judged_by_git(tmp_path):
    """Shape does not decide an anchored clone (s1433 condition 3)."""
    top = _session(tmp_path)
    clone = _anchored_clone(top / "pt" / "popen-gw0" / "test_x0" / "repo", tmp_path / "remote.git")
    (clone / "new.txt").write_text("n\n", encoding="utf-8")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False
    assert [r["code"] for r in done["kept_clones"]] == ["changes"]
    assert (clone / "new.txt").is_file()


@pytest.mark.parametrize("url", [
    "git@host.example:org/repo.git",
    "host.example:org/repo.git",
])
def test_a_host_path_remote_under_a_test_path_is_still_judged_by_git(tmp_path, url):
    """A scp-like remote (with or without a user) anchors the clone: under a
    test-shaped path its unpushed commit still keeps it."""
    top = _session(tmp_path)
    clone = _anchored_clone(top / "scratch" / "pt-abc" / "test_x0" / "repo",
                            tmp_path / "remote.git")
    (clone / "w.txt").write_text("w\n", encoding="utf-8")
    git("add", "w.txt", cwd=clone)
    git("commit", "-q", "-m", "local", cwd=clone)
    git("remote", "set-url", "origin", url, cwd=clone)
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False, done
    assert [r["code"] for r in done["kept_clones"]] == ["unpushed"], done["kept_clones"]
    assert clone.is_dir()


def test_a_remote_inside_the_tree_is_no_anchor(tmp_path):
    """A bare repository under the same tree (a test's own remote) is not
    outside it: a clone of it with commits stays as unanchored_clone."""
    top = _session(tmp_path)
    scratch = top / "scratch" / "work"
    bare = scratch / "remote.git"
    clone = _anchored_clone(scratch / "repo", bare, seed=tmp_path / "seed")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False, done
    assert [r["code"] for r in done["kept_clones"]] == ["unanchored_clone"]
    assert (clone / "f.txt").is_file()


def test_a_remote_path_through_a_junction_reads_as_inside(tmp_path):
    """The remote URL names a junction inside the tree that leads out; as
    written it is inside, so it is no anchor, and the clone with commits is
    kept unanchored_clone. Nothing follows the junction (invariant 1)."""
    outer = tmp_path / "outer.git"
    _anchored_clone(tmp_path / "probe" / "x", outer)  # makes the bare outer.git
    top = _session(tmp_path)
    scratch = top / "scratch" / "work"
    scratch.mkdir(parents=True)
    junction(outer, scratch / "link")
    clone = scratch / "repo"
    git("clone", "-q", str(outer), str(clone), cwd=scratch)
    _ident(clone)
    git("remote", "set-url", "origin", str(scratch / "link"), cwd=clone)
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False, done
    assert [r["code"] for r in done["kept_clones"]] == ["unanchored_clone"]
    assert (clone / "f.txt").is_file() and (outer / "HEAD").is_file()


def test_a_git_directory_without_a_config_stays(tmp_path):
    top = _session(tmp_path)
    odd = top / "scratch" / "work" / "odd"
    (odd / ".git").mkdir(parents=True)
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False
    assert [r["code"] for r in done["kept_clones"]] == ["unreadable"]


def test_a_git_directory_under_a_test_path_without_config_stays_too(tmp_path):
    top = _session(tmp_path)
    odd = top / "pt" / "popen-gw0" / "test_x0" / "odd"
    (odd / ".git").mkdir(parents=True)
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False and done["kept_clones"][0]["code"] == "unreadable"


# --------------------------------------------------------------------------- #
# the read-only look agrees with the deletion, and the bounded look answers
# --------------------------------------------------------------------------- #

def test_the_read_only_look_names_what_the_deletion_would_keep(tmp_path):
    top = _session(tmp_path)
    kept_clone = _unanchored_clone(top / "scratch" / "work" / "mine")
    _unanchored_clone(top / "scratch" / "pt" / "popen-gw0" / "test_x0" / "repo")
    assert tree_delete.may_hold_clone(top) is True
    rows = tree_delete.kept_clones(top)
    assert [os.path.normcase(r["path"]) for r in rows] == [os.path.normcase(str(kept_clone))]
    assert rows[0]["code"] == "unanchored_clone" and rows[0]["kind"] == "clone"
    assert kept_clone.is_dir(), "the look deletes nothing"
    (top / "scratch" / "work" / "mine" / "work.txt").read_text(encoding="utf-8")
    done = worktree_remove.delete_directory(top)
    assert [os.path.normcase(r["path"]) for r in done["kept_clones"]] == \
        [os.path.normcase(r["path"]) for r in rows]


def test_a_plain_tree_does_not_answer_may_hold_clone(tmp_path):
    top = _session(tmp_path)
    (top / "scratch" / "work").mkdir(parents=True)
    (top / "scratch" / "work" / "notes.txt").write_text("n\n", encoding="utf-8")
    assert tree_delete.may_hold_clone(top) is False


def test_a_submodule_git_file_is_not_a_nested_clone(tmp_path):
    """A submodule's ``.git`` is a file: it never was a clone here and the
    walk still deletes it as before (claunch-t9ska.17 (f))."""
    top = _session(tmp_path)
    sub = top / "scratch" / "work" / "sub"
    admin = tmp_path / "modules" / "sub"
    admin.mkdir(parents=True)
    sub.mkdir(parents=True)
    (sub / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    (sub / "s.txt").write_text("s\n", encoding="utf-8")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is True and done["kept_clones"] == [], done


# --------------------------------------------------------------------------- #
# the notice card names clones by path, count only
# --------------------------------------------------------------------------- #

def test_the_notice_lists_clones_by_path_and_counts_them():
    kept = [{"path": f"C:/x/scratch/work/mine{i}", "state": "kept", "code": "unanchored_clone",
             "reason": "no remote outside the tree; has commits", "kind": "clone"}
            for i in range(7)]
    text = tree_delete.notice_text("sz", "archive", kept)
    first, body = text.splitlines()[0], "\n".join(text.splitlines()[1:])
    assert "7 kept — unanchored_clone 7" in first
    assert "C:/x/scratch/work/mine0" in body and "C:/x/scratch/work/mine4" in body
    assert "C:/x/scratch/work/mine5" not in body
    assert "... and 2 more" in body
    assert "unanchored_clone" not in body, "a clone row is its path alone"


def test_the_notice_first_line_counts_every_reason():
    """The card alone says what kept the directory and how many of each
    (s1433 msg-3afc62305d94): ``N kept — code n, ...``."""
    kept = []
    for code, n in (("unreadable", 3), ("changes", 2), ("unpushed", 1),
                    ("unanchored_clone", 4)):
        kept += [{"path": f"C:/x/scratch/work/{code}{i}", "state": "kept", "code": code,
                  "reason": "why", "kind": "clone"} for i in range(n)]
    kept.append({"path": "C:/x/scratch/scope-a", "state": "kept", "code": "owner",
                 "reason": "owned by other"})
    first = tree_delete.notice_text("sz", "archive", kept).splitlines()[0]
    assert "claunch daemon: archive of sz left its session directory in place -- 11 kept — " \
        in first
    order = [first.index(f"{code} {n}") for code, n in
             (("unanchored_clone", 4), ("unreadable", 3), ("changes", 2), ("owner", 1),
              ("unpushed", 1))]
    assert order == sorted(order), first
    assert "1 registered worktree(s) and 10 git clone(s) with work kept" in first
