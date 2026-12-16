"""Deleting a session's directories never follows a link (claunch-t9ska.13).

Every daemon path that deletes a session's own trees -- the basetemp reaper,
archive and ``clear --logs`` of ``sessions/<name>``, the trash sweep, the
opening contexts and the upload folders -- meets a real junction (``mklink
/J`` on Windows, a directory symlink elsewhere) whose target sits outside the
deleted tree and holds marker files. The tree goes, the link goes as itself,
the markers stay.

The case that started it (th-a0dbf0, 2026-12-16): a worker moved its scope
checkout off C: by hand and left ``scratch/scope-<id>`` as a junction to the
registered git worktree ``F:/works/w2-5tq45``. :func:`_registered_worktree`
builds that shape: a real ``git worktree add`` outside the session tree and a
junction to it inside.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from claude_launcher.daemon import basetemp_reaper as br
from claude_launcher.worktree_clone import links

WINDOWS = sys.platform == "win32"


def junction(target: Path, at: Path) -> Path:
    """A real junction: ``mklink /J`` on Windows, a directory symlink elsewhere."""
    at.parent.mkdir(parents=True, exist_ok=True)
    if WINDOWS:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(at), str(target)],
                       capture_output=True, check=True)
        assert links.is_junction(at)
    else:
        os.symlink(str(target), str(at), target_is_directory=True)
    assert links.is_link(at)
    return at


def _target(where: Path) -> Path:
    """A directory outside every deleted tree, with a marker at two depths."""
    (where / "deep").mkdir(parents=True)
    (where / "marker.txt").write_text("keep\n", encoding="utf-8")
    (where / "deep" / "marker2.txt").write_text("keep\n", encoding="utf-8")
    return where


def _survived(target: Path) -> None:
    assert (target / "marker.txt").read_text(encoding="utf-8") == "keep\n"
    assert (target / "deep" / "marker2.txt").read_text(encoding="utf-8") == "keep\n"


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=True)
    return done.stdout


def _registered_worktree(tmp_path: Path) -> tuple:
    """``(repo, worktree)``: a repository and a linked worktree of it on a
    scope branch, both outside any session tree (the w2-5tq45 shape)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "README").write_text("r\n", encoding="utf-8")
    _git(repo, "add", "README")
    _git(repo, "commit", "-q", "-m", "init")
    worktree = tmp_path / "works" / "w2-5tq45"
    _git(repo, "worktree", "add", "-q", "-b", "scope/x-5tq.45", str(worktree))
    _target(worktree)
    return repo, worktree


def _still_registered(repo: Path, worktree: Path) -> None:
    listed = _git(repo, "worktree", "list", "--porcelain")
    paths = [os.path.normcase(os.path.realpath(line[len("worktree "):]))
             for line in listed.splitlines() if line.startswith("worktree ")]
    assert os.path.normcase(os.path.realpath(worktree)) in paths
    assert (worktree / "README").read_text(encoding="utf-8") == "r\n"
    _survived(worktree)


# -- basetemp reaper ---------------------------------------------------------


def _reaper(tmp_path: Path, sessions: list) -> br.BasetempReaper:
    return br.BasetempReaper(
        lambda: list(sessions),
        root=tmp_path / "t",
        history=tmp_path / "daemon" / br.HISTORY_NAME,
        background=False,
        foreign=lambda: set(),
        grants=lambda: set(),
    )


def _session(name: str):
    from types import SimpleNamespace

    return SimpleNamespace(sdef=SimpleNamespace(name=name))


def test_the_junction_classifies_as_a_directory_to_direntry(tmp_path):
    """The reason the reaper walked into links: on Windows a junction is a
    directory to ``DirEntry.is_dir(follow_symlinks=False)``. ``classify``
    on the same entry's lstat calls it a link."""
    target = _target(tmp_path / "target")
    junction(target, tmp_path / "top" / "j")
    [entry] = list(os.scandir(tmp_path / "top"))
    if WINDOWS:
        assert entry.is_dir(follow_symlinks=False) is True
    assert links.classify(entry.path, entry.stat(follow_symlinks=False)) in (
        links.DIR_LINK, links.FILE_LINK)


def test_the_reaper_removes_a_junction_inside_a_basetemp_and_keeps_its_target(tmp_path):
    target = _target(tmp_path / "elsewhere")
    tree = tmp_path / "t" / "s995c1011010955"
    (tree / "popen-gw0" / "test_x0").mkdir(parents=True)
    (tree / "popen-gw0" / "test_x0" / "out.txt").write_text("x", encoding="utf-8")
    junction(target, tree / "popen-gw0" / "test_x0" / "link")

    _reaper(tmp_path, [("s995", True)]).session_exited(_session("s995"))

    assert list((tmp_path / "t").iterdir()) == []
    _survived(target)


def test_the_reaper_removes_a_basetemp_root_entry_that_is_a_junction(tmp_path):
    """A root entry that is itself a junction is renamed to its tombstone
    and erased; the erase removes the link and touches nothing under it."""
    target = _target(tmp_path / "elsewhere")
    (tmp_path / "t").mkdir()
    junction(target, tmp_path / "t" / "s995")

    _reaper(tmp_path, [("s995", True)]).session_exited(_session("s995"))

    assert list((tmp_path / "t").iterdir()) == []
    _survived(target)


def test_the_reaper_keeps_a_registered_worktree_linked_from_a_test_dir(tmp_path):
    repo, worktree = _registered_worktree(tmp_path)
    general = tmp_path / "t" / "s995"  # $CLAUNCH_TEST_DIR
    (general / "profile").mkdir(parents=True)
    junction(worktree, general / "scope-x-5tq.45")

    _reaper(tmp_path, [("s995", True)]).session_exited(_session("s995"))

    assert not general.exists()
    _still_registered(repo, worktree)


def test_describe_counts_a_link_and_does_not_walk_its_target(tmp_path):
    target = _target(tmp_path / "elsewhere")
    tree = tmp_path / "t" / "s995w"
    tree.mkdir(parents=True)
    (tree / "a.txt").write_text("x", encoding="utf-8")
    junction(target, tree / "link")

    row = br.describe(tree)

    assert row["files"] == 2  # a.txt and the link entry, not the two markers


# -- sessions/<name>: archive, the trash sweep, clear --logs -----------------


def _manager():
    from claude_launcher.daemon.manager import SessionManager

    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _dead(mgr, name: str):
    from claude_launcher.daemon.harness import SessionDef
    from claude_launcher.daemon.session import DeadSession

    record = DeadSession(SessionDef(name=name, harness="claude", cwd="C:/work"), exit_code=0)
    mgr._sessions[name] = record
    return record


def _linked_session_dir(name: str, target: Path) -> Path:
    """``sessions/<name>`` with a log, a scratch file and the scope junction."""
    from claude_launcher.daemon import paths

    taken = paths.session_dir(name)
    scratch = paths.session_scratch_dir(name)
    scratch.mkdir(parents=True, exist_ok=True)
    (taken / "output.log").write_text("log\n", encoding="utf-8")
    (scratch / "a.txt").write_text("x", encoding="utf-8")
    junction(target, scratch / "scope-x-5tq.45")
    return taken


def test_archive_inline_removes_the_scope_junction_and_keeps_the_worktree(home, tmp_path):
    from claude_launcher.daemon import manager as manager_mod

    repo, worktree = _registered_worktree(tmp_path)
    taken = _linked_session_dir("w2", worktree)

    assert manager_mod._take_session_dir("w2", taken) is True  # no running loop: inline

    assert not taken.exists()
    _still_registered(repo, worktree)


def test_archive_on_the_loop_removes_the_moved_tree_and_keeps_the_target(home, tmp_path):
    import asyncio

    from claude_launcher.daemon import paths

    target = _target(tmp_path / "elsewhere")
    mgr = _manager()
    _dead(mgr, "big")
    taken = _linked_session_dir("big", target)

    async def run():
        assert mgr.archive("big").archived_at
        trash = paths.sessions_trash_root()
        for _ in range(500):
            if not trash.exists() or not any(trash.iterdir()):
                break
            await asyncio.sleep(0.01)
        assert not trash.exists() or not any(trash.iterdir()), "the moved tree was not deleted"

    asyncio.run(run())
    assert not taken.exists()
    _survived(target)


def test_the_trash_sweep_removes_links_in_and_at_the_trash_root(home, tmp_path):
    from claude_launcher.daemon import paths
    from claude_launcher.daemon.manager import sweep_sessions_trash

    inside = _target(tmp_path / "inside")
    top = _target(tmp_path / "top")
    trash = paths.sessions_trash_root()
    left = trash / "old.1.2"
    (left / "scratch").mkdir(parents=True)
    junction(inside, left / "scratch" / "scope-a")
    junction(top, trash / "stray.1.3")  # a junction directly in the trash root

    removed = sweep_sessions_trash(pid=999999)

    assert sorted(p.name for p in removed) == ["old.1.2", "stray.1.3"]
    assert list(trash.iterdir()) == []
    _survived(inside)
    _survived(top)


def test_clear_logs_removes_the_session_dir_and_keeps_the_worktree(home, tmp_path):
    repo, worktree = _registered_worktree(tmp_path)
    mgr = _manager()
    _dead(mgr, "w2")
    taken = _linked_session_dir("w2", worktree)

    assert mgr.clear(logs=True) == ["w2"]

    assert not taken.exists()
    _still_registered(repo, worktree)


# -- folders under sessions/<name>: opening contexts, uploads ----------------


def test_opening_contexts_replace_a_folder_holding_a_junction(home, tmp_path):
    from claude_launcher.daemon import opening_contexts

    target = _target(tmp_path / "elsewhere")
    folder = opening_contexts.contexts_dir("s1")
    folder.mkdir(parents=True)
    (folder / "old.md").write_text("old", encoding="utf-8")
    junction(target, folder / "link")

    opening_contexts.store("s1", [opening_contexts.Item("t", "new text")])

    assert not (folder / "link").exists() and not (folder / "old.md").exists()
    _survived(target)


def test_the_upload_sweep_removes_an_old_junction_as_a_link(home, tmp_path):
    from claude_launcher.daemon import uploads

    target = _target(tmp_path / "elsewhere")
    folder = tmp_path / "stage"
    old = folder / "abc"
    old.mkdir(parents=True)
    (old / "f.bin").write_text("x", encoding="utf-8")
    junction(target, old / "link")
    junction(target, folder / "toplink")

    gone = uploads._sweep(folder, 0.0, time_now() + 3600)

    assert sorted(gone) == ["abc", "toplink"]
    assert list(folder.iterdir()) == []
    _survived(target)


def test_an_aborted_upload_removes_its_folder_and_keeps_a_link_target(home, tmp_path):
    from claude_launcher.daemon import uploads

    target = _target(tmp_path / "elsewhere")
    writer = uploads.Writer(tmp_path / "up", "f.bin", 1 << 20)
    junction(target, writer.dir / "link")

    writer.abort()

    assert not writer.dir.exists()
    _survived(target)


def time_now() -> float:
    import time

    return time.time()
