"""claunch-t9ska.3 step 1: temporary checkouts made by ``worktree.create``.

``purpose=temp`` records the process that made it, deletes the ``??`` files
its copy brought (never through a link, never a declared junction or
plain_copy path), and :func:`worktree_remove.reap_temp` takes the ones whose
process ended. The deletions keep the junction invariants (I10): a real
junction's target and its marker file survive every path here.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from claude_launcher import worktree, worktree_clone, worktree_remove
from claude_launcher.worktree_clone import links

pytestmark = pytest.mark.worktree

WINDOWS = sys.platform == "win32"


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          check=True).stdout


def _build_repo(root):
    git("init", "-q", "-b", "master", cwd=root)
    git("config", "user.email", "t@example.com", cwd=root)
    git("config", "user.name", "t", cwd=root)
    (root / "a.txt").write_text("hi\n", encoding="utf-8")
    (root / ".gitignore").write_text("build/\n", encoding="utf-8")
    git("add", "-A", cwd=root)
    git("commit", "-qm", "init", cwd=root)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(worktree.SESSION_ENV, "w1")
    monkeypatch.setattr(worktree_remove, "RETRY_SECONDS", 0)


@pytest.fixture
def repo(tmp_path, repo_template):
    return repo_template("worktree-temp", _build_repo, tmp_path / "repo")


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
    else:
        os.symlink(str(target), str(at), target_is_directory=True)
    assert links.is_link(at)


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _age(path: Path, *, pid: int, seconds: float = 3600) -> None:
    """Make the temporary checkout's record name ``pid``, started long ago."""
    admin = worktree._admin_dir(path)
    record = json.loads((admin / worktree.CREATE_RECORD).read_text(encoding="utf-8"))
    record.update(pid=pid, started=time.time() - seconds)
    (admin / worktree.CREATE_RECORD).write_text(json.dumps(record), encoding="utf-8")


# --------------------------------------------------------------------------- #
# the record, the branch, the location
# --------------------------------------------------------------------------- #

def test_a_temp_checkout_records_its_process_and_goes_under_t(repo):
    wt = worktree.create(repo, "c-aaaaaa", detach=True, purpose=worktree.PURPOSE_TEMP)
    assert wt.path == repo / worktree.WORKTREES_SUBDIR / "t" / "c-aaaaaa"
    record = worktree._read_record(wt.path)
    assert record["purpose"] == "temp" and record["owner"] == "w1"
    assert record["pid"] == os.getpid() and record["host"] == socket.gethostname()
    assert time.time() - record["started"] < 120


def test_a_branch_other_than_the_directory_name(repo):
    wt = worktree.create(repo, "scope-x1", branch="scope/x1", purpose=worktree.PURPOSE_SCOPE,
                         scope="x1")
    assert wt.path.name == "scope-x1" and wt.branch == "scope/x1"
    assert worktree.current_branch(wt.path) == "scope/x1"
    record = worktree._read_record(wt.path)
    assert record["scope"] == "x1" and record["owner"] == "w1"
    assert not git("branch", "--list", "scope-x1", cwd=repo).strip()


# --------------------------------------------------------------------------- #
# the ?? files a temporary checkout's copy brought
# --------------------------------------------------------------------------- #

def test_temp_untracked_files_go_and_declared_paths_and_links_stay(repo, source):
    wt = worktree.create(repo, "c-bbbbbb", detach=True, purpose=worktree.PURPOSE_TEMP).path
    (wt / "wip.txt").write_text("source's work in progress\n", encoding="utf-8")
    (wt / "notes").mkdir()
    (wt / "notes" / "n.txt").write_text("x", encoding="utf-8")
    (wt / "Plain").mkdir()
    (wt / "Plain" / "keep.txt").write_text("declared plain_copy\n", encoding="utf-8")
    (wt / "build").mkdir()
    (wt / "build" / "cache.o").write_text("ignored\n", encoding="utf-8")
    junction(source, wt / "Shared")          # declared junction
    junction(source, wt / "loose")           # a link the spec does not declare
    spec = worktree_clone.CloneSpec(junctions=[{"path": "Shared", "target": str(source)}],
                                    plain_copy=[{"path": "Plain"}])
    [note] = worktree._clean_temp_untracked(wt, spec)
    assert note.startswith("temp: deleted ")
    assert not (wt / "wip.txt").exists() and not (wt / "notes" / "n.txt").exists()
    assert (wt / "Plain" / "keep.txt").is_file()
    assert (wt / "build" / "cache.o").is_file()            # ignored files stay
    assert links.is_link(wt / "Shared")                    # declared: kept
    assert not (os.path.lexists(wt / "loose") and not links.is_link(wt / "loose"))
    _survived(source)


def test_a_fresh_temp_checkout_has_no_untracked_note(repo):
    wt = worktree.create(repo, "c-cccccc", detach=True, purpose=worktree.PURPOSE_TEMP)
    assert not any("untracked" in w for w in worktree._read_record(wt.path).get("warnings", []))


# --------------------------------------------------------------------------- #
# reap_temp
# --------------------------------------------------------------------------- #

def test_an_ended_processes_temp_checkout_is_reaped_through_its_junction(repo, source):
    # made first, aged after: a temp create reaps before it makes its own
    gone, live, young = (worktree.create(repo, n, detach=True, purpose=worktree.PURPOSE_TEMP).path
                         for n in ("c-dddddd", "c-eeeeee", "c-ffffff"))
    session = worktree.create(repo, "kept-session").path
    junction(source, gone / "shared")
    (gone / "a.txt").write_text("edited by the dead run\n", encoding="utf-8")
    _age(gone, pid=_dead_pid())
    _age(live, pid=os.getpid())
    _age(young, pid=_dead_pid(), seconds=10)
    assert worktree_remove.reap_temp(repo) == [str(gone)]
    assert not os.path.lexists(gone)
    for kept in (live, young, session):
        assert kept.is_dir(), kept
    _survived(source)


def test_another_hosts_temp_checkout_is_not_reaped(repo):
    wt = worktree.create(repo, "c-gggggg", detach=True, purpose=worktree.PURPOSE_TEMP).path
    admin = worktree._admin_dir(wt)
    record = json.loads((admin / worktree.CREATE_RECORD).read_text(encoding="utf-8"))
    record.update(host="another-host", pid=_dead_pid(), started=0)
    (admin / worktree.CREATE_RECORD).write_text(json.dumps(record), encoding="utf-8")
    assert worktree_remove.reap_temp(repo) == []
    assert wt.is_dir()


def test_a_legacy_owner_file_is_read_and_removed_with_the_checkout(repo, source, tmp_path):
    """C:/cm checkouts from before: no creation record, ``<path>.owner.json``."""
    cm = tmp_path / "cm"
    path = cm / "c-hhhhhh"
    git("worktree", "add", "--detach", str(path), "HEAD", cwd=repo)
    junction(source, path / "shared")
    owner = Path(str(path) + worktree_remove.LEGACY_OWNER_SUFFIX)
    owner.write_text(json.dumps({"pid": _dead_pid(), "host": socket.gethostname(),
                                 "session": "s0", "started": time.time() - 3600}),
                     encoding="utf-8")
    assert worktree_remove.reap_temp(repo) == [str(path)]
    assert not os.path.lexists(path) and not owner.exists()
    _survived(source)


def test_reap_never_follows_a_scratch_junction_to_a_registered_checkout(repo, tmp_path):
    """th-a0dbf0 m-79c2ad96: a scratch ``scope-<id>`` that is a junction to a
    checkout registered elsewhere. The reaper walks git's registered paths
    only, so the junction is never its way in; a live checkout stays."""
    real = worktree.create(repo, "c-iiiiii", detach=True, purpose=worktree.PURPOSE_TEMP).path
    _age(real, pid=os.getpid())
    (real / "build").mkdir()
    (real / "build" / "marker.txt").write_text("keep\n", encoding="utf-8")
    alias = tmp_path / "scratch" / "scope-x"
    junction(real, alias)
    assert worktree_remove.reap_temp(repo) == []
    assert (real / "build" / "marker.txt").is_file() and links.is_link(alias)


def test_a_temp_create_reaps_first_and_says_so(repo):
    gone = worktree.create(repo, "c-jjjjjj", detach=True, purpose=worktree.PURPOSE_TEMP).path
    _age(gone, pid=_dead_pid())
    fresh = worktree.create(repo, "c-kkkkkk", detach=True, purpose=worktree.PURPOSE_TEMP)
    assert not os.path.lexists(gone)
    warnings = worktree._read_record(fresh.path).get("warnings", [])
    assert any("reaped" in w and "c-jjjjjj" in w for w in warnings)
