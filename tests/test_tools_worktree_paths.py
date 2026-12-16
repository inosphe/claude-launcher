"""claunch-t9ska.14: the landing tools under ``tools/`` make their scratch
checkouts through ``worktree.create`` and delete them through
``worktree_remove`` (I1 for ``tools/`` is in test_worktree_create_paths).

Each deletion path is I10's: a real junction inside the checkout points at a
source directory with a marker file, and the marker survives (th-a0dbf0
m-4b5f63a9). A directory symlink needs privileges this machine does not give
(WinError 1314), so the junction is the case run here.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from claude_launcher import worktree, worktree_remove
from claude_launcher.worktree_clone import links

pytestmark = pytest.mark.worktree

WINDOWS = sys.platform == "win32"
TOOLS = Path(__file__).resolve().parents[1] / "tools"
ENV = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]


def _tool(name: str):
    spec = importlib.util.spec_from_file_location(f"tool_{name}", TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


changed_tests = _tool("changed_tests")
preview_land = _tool("preview_land")
slm = _tool("sync_local_master")


def git(repo, *args) -> str:
    return subprocess.run(["git", "-C", str(repo), *ENV, *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, name: str) -> None:
    (repo / name).write_text(name, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-qm", f"add {name}")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(worktree.SESSION_ENV, "w1")
    monkeypatch.setattr(worktree_remove, "RETRY_SECONDS", 0)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "master")
    _commit(root, "a.txt")
    return root


@pytest.fixture
def source(tmp_path):
    src = tmp_path / "source"
    src.mkdir()
    (src / "marker.txt").write_text("keep\n", encoding="utf-8")
    return src


def _survived(src: Path) -> None:
    assert (src / "marker.txt").read_text(encoding="utf-8") == "keep\n"


def junction(target: Path, at: Path) -> None:
    at.parent.mkdir(parents=True, exist_ok=True)
    if WINDOWS:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(at), str(target)],
                       capture_output=True, check=True)
        assert links.is_junction(at)
    else:
        os.symlink(str(target), str(at), target_is_directory=True)
    assert links.is_link(at)


def _listed(repo: Path) -> int:
    return len(git(repo, "worktree", "list").splitlines())


def _temp_dir(repo: Path) -> Path:
    base, _ = worktree.worktree_root(repo)
    return base / worktree.PURPOSE_DIRS[worktree.PURPOSE_TEMP]


def test_the_base_checkout_is_a_temp_one_and_goes_without_its_junction(repo, source):
    """changed_tests' base comparison (and browser_job's run_side, which calls
    the same two functions): under <worktrees_dir>/t, claunch-t9ska.14."""
    head = git(repo, "rev-parse", "HEAD")
    where, why = changed_tests._add_temp_worktree(repo, head, "cb")
    assert why == "" and where is not None
    assert where.parent == _temp_dir(repo) and where.name.startswith("cb-")
    record = worktree._read_record(where)
    assert record["purpose"] == worktree.PURPOSE_TEMP and record["pid"] == os.getpid()
    assert git(where, "rev-parse", "HEAD") == head
    junction(source, where / "Binaries")
    (where / "out.txt").write_text("made by the run", encoding="utf-8")
    assert changed_tests._drop_base_worktree(repo, where) == []
    assert not os.path.lexists(where)
    assert _listed(repo) == 1
    _survived(source)


def test_a_base_checkout_that_cannot_be_made_says_why(repo):
    where, why = changed_tests._add_temp_worktree(repo, "0" * 40, "cb")
    assert where is None and why
    assert _listed(repo) == 1


def test_browser_job_makes_and_drops_its_checkouts_the_same_way():
    text = (TOOLS / "browser_job.py").read_text(encoding="utf-8")
    assert 'changed_tests._add_temp_worktree(repo, commit, "br")' in text
    assert "changed_tests._drop_base_worktree(repo, where)" in text


def test_a_preview_checkout_has_no_owner_and_another_session_removes_it(repo, tmp_path,
                                                                        source, monkeypatch):
    """Not temp: a deferred measurement uses it after this process ends, and
    _sweep_stale removes a stale one from whichever session runs next. No
    creation record: its removal is judged by registration until it moves."""
    wt = tmp_path / "scratch" / "preview-x"
    wt.mkdir(parents=True)
    head = git(repo, "rev-parse", "HEAD")
    assert preview_land._add_worktree(str(repo), str(wt), head) == ""
    assert worktree._read_record(wt) == {}  # no record until it moves (claunch-t9ska.15)
    assert worktree_remove.reap_temp(repo, now=10 ** 12) == []
    junction(source, wt / "Binaries")
    monkeypatch.setenv(worktree.SESSION_ENV, "w2")
    preview_land._remove_worktree(str(repo), str(wt))
    assert not os.path.lexists(wt)
    assert _listed(repo) == 1
    _survived(source)


def test_the_stale_sweep_removes_a_dead_preview_through_the_one_removal(repo, tmp_path,
                                                                        source):
    scratch = tmp_path / "scratch"
    wt = scratch / "preview-old"
    wt.mkdir(parents=True)
    assert preview_land._add_worktree(str(repo), str(wt), git(repo, "rev-parse", "HEAD")) == ""
    junction(source, wt / "Binaries")
    lease = Path(str(wt) + ".lease")
    lease.write_text("{}", encoding="utf-8")
    os.utime(lease, (0, 0))
    preview_land._sweep_stale(str(repo), str(scratch))
    assert not os.path.lexists(wt) and not lease.exists()
    assert _listed(repo) == 1
    _survived(source)


def test_the_runners_finish_step_removes_the_tree_it_stands_in(repo, tmp_path, monkeypatch):
    """``--finish-preview`` runs with its working directory in the tree (the
    gate's ``uv run --directory``); worktree_remove keeps a checkout its own
    process stands in, so the step leaves the tree before removing it."""
    wt = tmp_path / "scratch" / "preview-run"
    wt.mkdir(parents=True)
    assert preview_land._add_worktree(str(repo), str(wt), git(repo, "rev-parse", "HEAD")) == ""
    monkeypatch.setattr(preview_land, "_conclude", lambda *a, **k: 1)
    monkeypatch.chdir(wt)
    spec = {"wt": str(wt), "repo": str(repo), "name": "cand", "tip": "t", "base_tip": "b",
            "base_name": "master", "head": "h"}
    assert preview_land._finish(spec, 1) == 1
    assert not os.path.lexists(wt)
    assert _listed(repo) == 1


@pytest.fixture
def diverged(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    leader, other = tmp_path / "leader", tmp_path / "other"
    for path in (leader, other):
        subprocess.run(["git", "clone", "-q", str(origin), str(path)], check=True,
                       capture_output=True)
        git(path, "checkout", "-q", "-B", "master")
    _commit(leader, "base.txt")
    git(leader, "push", "-q", "origin", "master")
    git(other, "pull", "-q", "origin", "master")
    _commit(leader, "mine.txt")
    _commit(other, "theirs.txt")
    git(other, "push", "-q", "origin", "master")
    return leader


def test_the_replay_checkout_is_temp_and_goes_without_its_junction(diverged, tmp_path,
                                                                   source, monkeypatch):
    made = []
    real = worktree.create

    def create(*args, **kw):
        wt = real(*args, **kw)
        assert wt.path.parent == _temp_dir(diverged) and wt.path.name.startswith("sr-")
        made.append(worktree._read_record(wt.path))
        junction(source, wt.path / "Binaries")
        return wt

    monkeypatch.setattr(worktree, "create", create)
    (tmp_path / "scratch").mkdir()
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path / "scratch"))
    code, rep = slm.sync(str(diverged), policy=lambda _r: False, rebase=True)
    assert (code, rep["rebased"]["replayed"]) == (0, 1)
    assert [r["purpose"] for r in made] == [worktree.PURPOSE_TEMP]
    assert _listed(diverged) == 1
    assert list((tmp_path / "scratch").iterdir()) == []
    assert not any(_temp_dir(diverged).glob("sr-*"))
    _survived(source)
