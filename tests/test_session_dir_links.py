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


# -- registered worktrees inside a session tree (claunch-t9ska.17) -----------


def _repo_with_remote(tmp_path: Path) -> Path:
    """A repository whose master is pushed to a bare remote (origin/master)."""
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "README").write_text("r\n", encoding="utf-8")
    _git(repo, "add", "README")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "master")
    return repo


def _scope_worktree(repo: Path, at: Path, *, owner: str = "", unpushed: bool = False,
                    dirty: bool = False) -> Path:
    """A registered worktree at ``at`` on ``scope/<name>``, as milestone made
    them under scratch before the creation record existed: the legacy owner
    file in its git admin directory when ``owner`` (a creation record outside
    the worktrees root is refused since claunch-t9ska.12), a commit only it
    holds when ``unpushed``, an untracked file when ``dirty``."""
    import json

    from claude_launcher import worktree_remove

    _git(repo, "worktree", "add", "-q", "-b", f"scope/{at.name}", str(at), "master")
    if owner:
        admin = worktree_remove._admin(at)
        (admin / worktree_remove.SCOPE_OWNER).write_text(
            json.dumps({"session": owner}), encoding="utf-8")
    if unpushed:
        (at / "work.txt").write_text("w\n", encoding="utf-8")
        _git(at, "add", "work.txt")
        _git(at, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
             "commit", "-q", "-m", "work")
        _git(at, "checkout", "-q", "--detach")  # only HEAD holds the commit
        _git(repo, "branch", "-q", "-D", f"scope/{at.name}")
    if dirty:
        (at / "notes.txt").write_text("unsaved\n", encoding="utf-8")
    return at


def _registered(repo: Path, path: Path) -> bool:
    listed = _git(repo, "worktree", "list", "--porcelain")
    want = os.path.normcase(os.path.abspath(path))
    return any(os.path.normcase(os.path.abspath(line[len("worktree "):])) == want
               for line in listed.splitlines() if line.startswith("worktree "))


def _scratch(name: str) -> Path:
    from claude_launcher.daemon import paths

    scratch = paths.session_scratch_dir(name)
    scratch.mkdir(parents=True, exist_ok=True)
    (paths.session_dir(name) / "output.log").write_text("log\n", encoding="utf-8")
    return scratch


def _kept_spy(mgr) -> list:
    seen: list = []
    mgr.kept_tree_hooks.append(lambda name, how, kept: seen.append((name, how, kept)))
    return seen


def test_archive_takes_a_clean_owned_scope_worktree_through_worktree_remove(home, tmp_path):
    from claude_launcher.daemon import paths

    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "sz")
    wt = _scope_worktree(repo, _scratch("sz") / "scope-a", owner="sz")
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert not paths.session_dir("sz").exists()
    assert not _registered(repo, wt), "the git registration went with the checkout"
    assert seen == []


def test_archive_keeps_a_scope_worktree_with_unsaved_files_and_reports_it(home, tmp_path):
    from claude_launcher.daemon import paths

    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "sz")
    wt = _scope_worktree(repo, _scratch("sz") / "scope-a", owner="sz", dirty=True)
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert (wt / "notes.txt").read_text(encoding="utf-8") == "unsaved\n"
    assert _registered(repo, wt)
    assert (paths.session_dir("sz") / "output.log").exists(), "the directory stays whole"
    [(name, how, kept)] = seen
    assert (name, how) == ("sz", "archive")
    assert [(Path(r["path"]).name, r["code"]) for r in kept] == [("scope-a", "changes")]
    events = [e for e in mgr.events.rows(mgr._sessions["sz"]) if e["kind"] == "session_tree_kept"]
    assert events and events[-1]["details"]["kept"][0]["code"] == "changes"


def test_archive_keeps_another_sessions_scope_worktree(home, tmp_path):
    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "sz")
    wt = _scope_worktree(repo, _scratch("sz") / "scope-a", owner="someone-else")
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert _registered(repo, wt) and (wt / "README").exists()
    assert [r["code"] for r in seen[0][2]] == ["owner"]


def test_an_ownerless_scope_worktree_goes_only_when_its_head_is_on_a_remote(home, tmp_path):
    from claude_launcher.daemon import paths

    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "sz")
    scratch = _scratch("sz")
    pushed = _scope_worktree(repo, scratch / "scope-pushed")
    local = _scope_worktree(repo, scratch / "scope-local", unpushed=True)
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert not _registered(repo, pushed) and not pushed.exists()
    assert _registered(repo, local)
    assert (local / "work.txt").read_text(encoding="utf-8") == "w\n"
    assert [(Path(r["path"]).name, r["code"]) for r in seen[0][2]] == [("scope-local", "unpushed")]
    assert paths.session_dir("sz").exists()


# -- worktrees of a session's own repository (claunch-ef0q8) -----------------


def _own_repo(scratch: Path, rel: str = "pt-all/test_x0/Game") -> Path:
    """A repository inside the session tree, no remote: a session's own."""
    repo = scratch / rel
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "README").write_text("r\n", encoding="utf-8")
    _git(repo, "add", "README")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _own_worktree(repo: Path, wt: Path, *, claunch: bool = False, unpushed: bool = False,
                  extra: dict | None = None, edit_tracked: str = "") -> Path:
    """A linked worktree of ``repo`` with no owner record: optionally the
    files claunch's creation writes, a commit only it holds, other untracked
    files, or a tracked edit."""
    _git(repo, "worktree", "add", "-q", "-b", f"scope/{wt.name}", str(wt), "master")
    if claunch:
        (wt / ".claunch").mkdir(parents=True, exist_ok=True)
        (wt / ".claunch" / "worktree.yaml").write_text("k: v\n", encoding="utf-8")
        (wt / ".cow-worktree-spec.yaml").write_text("k: v\n", encoding="utf-8")
    if unpushed:
        (wt / "work.txt").write_text("w\n", encoding="utf-8")
        _git(wt, "add", "work.txt")
        _git(wt, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
             "commit", "-q", "-m", "work")
    for rel, text in (extra or {}).items():
        f = wt / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    if edit_tracked:
        (wt / edit_tracked).write_text("changed\n", encoding="utf-8")
    return wt


@pytest.mark.parametrize("claunch,extra", [
    (True, {}),                               # claunch's own files only
    (True, {"notes.txt": "note\n"}),          # strict basetemp artifact path
    (False, {}),                              # clean, no untracked at all
])
def test_archive_takes_a_worktree_of_the_sessions_own_repo(home, tmp_path, claunch, extra):
    from claude_launcher.daemon import paths

    mgr = _manager()
    _dead(mgr, "sz")
    scratch = _scratch("sz")
    repo = _own_repo(scratch)
    wt = _own_worktree(repo, repo.parent / "wt" / "js", claunch=claunch, unpushed=True,
                       extra=extra)
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert seen == []
    assert not paths.session_dir("sz").exists()
    assert not wt.exists() and not repo.exists()


def test_a_worktree_outside_a_basetemp_with_other_files_stays(home, tmp_path):
    from claude_launcher.daemon import paths

    mgr = _manager()
    _dead(mgr, "sz")
    scratch = _scratch("sz")
    repo = _own_repo(scratch, "work/Game")
    wt = _own_worktree(repo, scratch / "work" / "wt" / "js", claunch=True, unpushed=True,
                       extra={"notes.txt": "note\n"})
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert (wt / "notes.txt").read_text(encoding="utf-8") == "note\n"
    assert [(Path(r["path"]).name, r["code"]) for r in seen[0][2]] == [("js", "unpushed")]
    assert paths.session_dir("sz").exists()


def test_a_tracked_change_keeps_a_session_own_worktree_under_a_basetemp(home, tmp_path):
    from claude_launcher.daemon import paths

    mgr = _manager()
    _dead(mgr, "sz")
    scratch = _scratch("sz")
    repo = _own_repo(scratch)
    wt = _own_worktree(repo, repo.parent / "wt" / "js", claunch=True, unpushed=True,
                       edit_tracked="README")
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert (wt / "README").read_text(encoding="utf-8") == "changed\n"
    assert [(Path(r["path"]).name, r["code"]) for r in seen[0][2]] == [("js", "unpushed")]
    assert paths.session_dir("sz").exists()


def test_a_remote_outside_the_tree_keeps_a_session_own_worktree(home, tmp_path):
    from claude_launcher.daemon import paths

    mgr = _manager()
    _dead(mgr, "sz")
    scratch = _scratch("sz")
    repo = _own_repo(scratch)
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "master")
    wt = _own_worktree(repo, repo.parent / "wt" / "js", claunch=True, unpushed=True)
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert wt.is_dir()
    assert [(Path(r["path"]).name, r["code"]) for r in seen[0][2]] == [("js", "unpushed")]
    assert paths.session_dir("sz").exists()


def test_a_remote_inside_the_tree_is_the_sessions_own(home, tmp_path):
    from claude_launcher.daemon import paths

    mgr = _manager()
    _dead(mgr, "sz")
    scratch = _scratch("sz")
    repo = _own_repo(scratch)
    remote = scratch / "remotes" / "origin.git"
    remote.mkdir(parents=True)
    _git(remote, "init", "-q", "--bare")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "master")
    _own_worktree(repo, repo.parent / "wt" / "js", claunch=True, unpushed=True)
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert seen == []
    assert not paths.session_dir("sz").exists()


def test_the_mktemp_widening_does_not_count_for_a_session_own_worktree(home, tmp_path):
    """The worktree judgement asks for the strict pytest shape only: a mixed
    basetemp root that only the mktemp widening reads as one does not let an
    untracked file go (s1433 msg-9737cb3fe9c6)."""
    from claude_launcher.daemon import paths

    mgr = _manager()
    _dead(mgr, "sz")
    scratch = _scratch("sz")
    root = scratch / "pt-mix"
    (root / "test_other0").mkdir(parents=True)
    (root / "repo-templates0").mkdir()
    repo = _own_repo(scratch, "pt-mix/repo-templates0/Game")
    wt = _own_worktree(repo, repo.parent / "wt" / "js", claunch=True, unpushed=True,
                       extra={"notes.txt": "note\n"})
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert (wt / "notes.txt").read_text(encoding="utf-8") == "note\n"
    assert [(Path(r["path"]).name, r["code"]) for r in seen[0][2]] == [("js", "unpushed")]
    assert paths.session_dir("sz").exists()


def test_a_worktree_of_a_repository_outside_the_tree_stays(home, tmp_path):
    """The base repository outside the session tree is another repository's
    worktree, even when it has no remote and the worktree's only untracked
    files are claunch's own: kept as unpushed (s1433-bl CHANGES REQUESTED A)."""
    from claude_launcher.daemon import paths

    mgr = _manager()
    _dead(mgr, "sz")
    scratch = _scratch("sz")
    repo = _own_repo(tmp_path, "outside/Game")
    wt = _own_worktree(repo, scratch / "work" / "wt" / "js", claunch=True)
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert (wt / ".claunch" / "worktree.yaml").exists()
    assert [(Path(r["path"]).name, r["code"]) for r in seen[0][2]] == [("js", "unpushed")]
    assert paths.session_dir("sz").exists()


def test_a_worktree_whose_repository_config_cannot_be_read_stays(home, tmp_path):
    """A base repository whose config cannot be read is not judged the
    session's own: kept as unpushed (s1433-bl CHANGES REQUESTED B)."""
    from claude_launcher.daemon import paths

    mgr = _manager()
    _dead(mgr, "sz")
    scratch = _scratch("sz")
    repo = _own_repo(scratch)
    wt = _own_worktree(repo, repo.parent / "wt" / "js", claunch=True)
    os.replace(repo / ".git" / "config", repo / ".git" / "config.bak")
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert (wt / ".claunch" / "worktree.yaml").exists()
    assert [(Path(r["path"]).name, r["code"]) for r in seen[0][2]] == [("js", "unpushed")]
    assert paths.session_dir("sz").exists()


def test_a_junction_in_a_session_own_worktree_leaves_its_target(home, tmp_path):
    from claude_launcher.daemon import paths

    mgr = _manager()
    _dead(mgr, "sz")
    scratch = _scratch("sz")
    repo = _own_repo(scratch)
    wt = _own_worktree(repo, repo.parent / "wt" / "js", claunch=True, unpushed=True)
    target = _target(tmp_path / "elsewhere")
    junction(target, wt / "link")

    mgr.archive("sz")

    assert not paths.session_dir("sz").exists()
    _survived(target)


def test_clear_logs_takes_a_worktree_of_the_sessions_own_repo(home, tmp_path):
    from claude_launcher.daemon import paths

    mgr = _manager()
    _dead(mgr, "sz")
    scratch = _scratch("sz")
    repo = _own_repo(scratch)
    wt = _own_worktree(repo, repo.parent / "wt" / "js", claunch=True, unpushed=True)
    seen = _kept_spy(mgr)

    assert mgr.clear(logs=True) == ["sz"]

    assert seen == []
    assert not paths.session_dir("sz").exists()
    assert not wt.exists() and not repo.exists()


def test_clear_logs_takes_worktrees_first_and_keeps_an_unsaved_one(home, tmp_path):
    from claude_launcher.daemon import paths

    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "a")
    _dead(mgr, "b")
    clean = _scope_worktree(repo, _scratch("a") / "scope-a", owner="a")
    dirty = _scope_worktree(repo, _scratch("b") / "scope-b", owner="b", dirty=True)
    seen = _kept_spy(mgr)

    assert sorted(mgr.clear(logs=True)) == ["a", "b"]

    assert not paths.session_dir("a").exists() and not _registered(repo, clean)
    assert _registered(repo, dirty) and (dirty / "notes.txt").exists()
    assert [(n, how, [r["code"] for r in kept]) for n, how, kept in seen] == [
        ("b", "clear --logs", ["changes"])]


def test_a_real_worktree_and_a_junction_to_another_in_one_scratch(home, tmp_path):
    """The live shape (s1439, th-a0dbf0): scope checkouts as real directories
    beside ``scope-<id>`` junctions to worktrees moved to another drive. The
    real one is taken through worktree_remove; the junction goes as a link and
    the worktree it names stays registered with its files."""
    from claude_launcher.daemon import paths

    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "w2")
    scratch = _scratch("w2")
    real = _scope_worktree(repo, scratch / "scope-real", owner="w2")
    moved = _scope_worktree(repo, tmp_path / "works" / "w2-5tq45", owner="w2")
    _target(moved)
    junction(moved, scratch / "scope-5tq.45")

    mgr.archive("w2")

    assert not paths.session_dir("w2").exists()
    assert not _registered(repo, real)
    assert _registered(repo, moved)
    _survived(moved)


def test_archive_on_the_loop_takes_worktrees_off_the_loop_then_the_tree(home, tmp_path):
    import asyncio
    import threading

    from claude_launcher.daemon import paths, tree_delete

    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "sz")
    wt = _scope_worktree(repo, _scratch("sz") / "scope-a", owner="sz")
    threads_seen: list = []
    real = tree_delete.remove_worktrees

    def spy(top, name):
        threads_seen.append(threading.get_ident())
        return real(top, name)

    async def run():
        loop_thread = threading.get_ident()
        import claude_launcher.daemon.tree_delete as td

        td.remove_worktrees = spy
        try:
            mgr.archive("sz")
            for _ in range(1000):
                if not paths.session_dir("sz").exists() and not _trash_entries():
                    break
                await asyncio.sleep(0.01)
        finally:
            td.remove_worktrees = real
        assert threads_seen and threads_seen[0] != loop_thread

    asyncio.run(run())
    assert not paths.session_dir("sz").exists()
    assert not _registered(repo, wt)
    event = [e for e in mgr.events.rows(mgr._sessions["sz"]) if e["kind"] == "archive"]
    assert event[-1]["details"]["cleaned"] == "deferred"


def _trash_entries() -> list:
    from claude_launcher.daemon import paths

    trash = paths.sessions_trash_root()
    return list(trash.iterdir()) if trash.exists() else []


def test_a_session_back_before_its_worktrees_are_taken_keeps_its_directory(home, tmp_path):
    import asyncio

    from claude_launcher.daemon import paths

    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "sz")
    _scope_worktree(repo, _scratch("sz") / "scope-a", owner="sz")

    async def run():
        mgr.archive("sz")
        _dead(mgr, "sz")  # a respawn put a new record in its place
        for _ in range(300):
            await asyncio.sleep(0.01)

    asyncio.run(run())
    assert (paths.session_dir("sz") / "output.log").exists()
    assert _trash_entries() == []


def test_the_trash_sweep_leaves_a_tree_holding_a_worktree(home, tmp_path):
    from claude_launcher.daemon import paths
    from claude_launcher.daemon.manager import sweep_sessions_trash

    repo = _repo_with_remote(tmp_path)
    trash = paths.sessions_trash_root()
    moved = trash / "old.1.2"
    wt = _scope_worktree(repo, moved / "scratch" / "scope-a", owner="old")
    plain = trash / "plain.1.3"
    plain.mkdir(parents=True)

    removed = sweep_sessions_trash(pid=999999)

    assert [p.name for p in removed] == ["plain.1.3"]
    assert (wt / "README").exists()


def test_the_notice_names_the_kept_paths_and_goes_to_the_user_once(home, tmp_path):
    from types import SimpleNamespace

    from claude_launcher.daemon import tree_delete

    posted: list = []

    class Threads:
        def by_ref(self, session, ref):
            return next((p for p in posted if p[2] == ref), None)

        def open(self, owner, session, title):
            return {"thread": {"id": "th-1"}}

        def post(self, session, tid, text, ref=None):
            posted.append((session, text, ref))

    class Manager:
        def get(self, name):
            return SimpleNamespace(sdef=SimpleNamespace(parent=None), exited=True)

    hook = tree_delete.notice_hook({"manager": Manager(), "threads": Threads()})
    kept = [{"path": "C:/x/scratch/scope-a", "code": "changes", "reason": "1 file"}]
    hook("sz", "archive", kept)
    hook("sz", "archive", kept)

    assert len(posted) == 1
    session, text, _ref = posted[0]
    from claude_launcher.threads import store as thread_store

    assert session == "sz" and text.startswith(f"@{thread_store.USER} ")
    assert "C:/x/scratch/scope-a" in text and "changes" in text


def test_a_submodule_in_a_plain_clone_is_no_worktree_and_goes_with_the_tree(home, tmp_path):
    """Review (f), s1433-bl: a clone under scratch with a submodule. The
    submodule's ``.git`` file names ``.git/modules/sub``, whose admin holds
    no ``commondir``: it is an ordinary part of the tree, and the session
    directory goes."""
    from claude_launcher.daemon import paths, tree_delete

    sub_src = tmp_path / "subsrc"
    sub_src.mkdir()
    _git(sub_src, "init", "-q", "-b", "master")
    (sub_src / "s.txt").write_text("s\n", encoding="utf-8")
    _git(sub_src, "add", "s.txt")
    _git(sub_src, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
         "commit", "-q", "-m", "s")
    mgr = _manager()
    _dead(mgr, "sz")
    # under a pytest basetemp-shaped path: the clone itself is not what this
    # test is about, and a plain unanchored clone outside one now stays
    # (claunch-t9ska.19)
    clone = _scratch("sz") / "pt" / "popen-gw0" / "test_x0" / "clone"
    clone.mkdir(parents=True)
    _git(clone, "init", "-q", "-b", "master")
    _git(clone, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
         str(sub_src), "sub")
    assert (clone / "sub" / ".git").is_file()
    assert tree_delete.find_worktrees(paths.session_dir("sz")) == []
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert not paths.session_dir("sz").exists()
    assert seen == []
    assert (sub_src / "s.txt").exists()


# -- nested git clones inside a session tree (claunch-t9ska.19) -------------

def _nested_clone(repo: Path, at: Path, *, origin: bool = True, commit: bool = False) -> Path:
    """A git clone of ``repo`` at ``at`` (origin: the repository, outside the
    session tree); ``origin=False`` drops it (unanchored, what ``git init``
    makes); ``commit`` adds a local commit."""
    at.parent.mkdir(parents=True, exist_ok=True)
    _git(at.parent, "clone", "-q", str(repo), str(at))
    _git(at, "config", "user.email", "t@example.invalid")
    _git(at, "config", "user.name", "t")
    if not origin:
        _git(at, "remote", "remove", "origin")
    if commit:
        (at / "w.txt").write_text("w\n", encoding="utf-8")
        _git(at, "add", "w.txt")
        _git(at, "commit", "-q", "-m", "w")
    return at


def test_archive_keeps_a_session_tree_with_an_unanchored_clone_and_reports_it(home, tmp_path):
    from claude_launcher.daemon import paths

    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "sz")
    clone = _nested_clone(repo, _scratch("sz") / "work" / "mine", origin=False, commit=True)
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert (clone / "w.txt").read_text(encoding="utf-8") == "w\n"
    assert paths.session_dir("sz").exists(), "the directory stays whole"
    [(name, how, kept)] = seen
    assert (name, how) == ("sz", "archive")
    assert [(Path(r["path"]).name, r["code"]) for r in kept] == [("mine", "unanchored_clone")]
    events = [e for e in mgr.events.rows(mgr._sessions["sz"]) if e["kind"] == "session_tree_kept"]
    assert events and events[-1]["details"]["kept"][0]["code"] == "unanchored_clone"
    mgr.archive("sz")
    assert len(seen) == 1, "a second archive of the same kept set is quiet"


def test_archive_removes_a_session_tree_whose_only_nested_clones_are_test_fixtures(
        home, tmp_path):
    from claude_launcher.daemon import paths

    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "sz")
    clone = _nested_clone(repo, _scratch("sz") / "pt2" / "popen-gw3" / "test_a_case0" / "repo",
                          origin=False, commit=True)
    assert "[remote " not in (clone / ".git" / "config").read_text(encoding="utf-8")
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert not paths.session_dir("sz").exists() and seen == []


def test_on_the_loop_archive_reports_a_kept_clone_and_leaves_the_directory(home, tmp_path):
    import asyncio

    from claude_launcher.daemon import paths

    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "sz")
    clone = _nested_clone(repo, _scratch("sz") / "work" / "mine", origin=False, commit=True)
    seen = _kept_spy(mgr)

    async def run():
        mgr.archive("sz")
        for _ in range(500):
            await asyncio.sleep(0.01)
            if seen:
                break

    asyncio.run(run())
    assert paths.session_dir("sz").exists()
    assert (clone / "w.txt").read_text(encoding="utf-8") == "w\n"
    assert seen and seen[0][2][0]["code"] == "unanchored_clone"
    assert _trash_entries() == []
    event = [e for e in mgr.events.rows(mgr._sessions["sz"]) if e["kind"] == "archive"]
    assert event[-1]["details"]["cleaned"] == "deferred"


def test_the_trash_sweep_leaves_a_tree_holding_a_kept_clone(home, tmp_path):
    from claude_launcher.daemon import paths
    from claude_launcher.daemon.manager import sweep_sessions_trash

    repo = _repo_with_remote(tmp_path)
    trash = paths.sessions_trash_root()
    moved = trash / "old.1.2"
    clone = _nested_clone(repo, moved / "scratch" / "work" / "mine", origin=False, commit=True)
    plain = trash / "plain.1.3"
    plain.mkdir(parents=True)

    removed = sweep_sessions_trash(pid=999999)

    assert [p.name for p in removed] == ["plain.1.3"]
    assert (clone / "w.txt").read_text(encoding="utf-8") == "w\n"


def test_a_gitdir_file_naming_no_repository_goes_with_the_tree(home, tmp_path):
    """Review (g): a ``.git`` file whose admin does not exist (a test
    artefact) names no worktree; the tree goes, in archive and in the trash
    sweep alike."""
    from claude_launcher.daemon import paths
    from claude_launcher.daemon.manager import sweep_sessions_trash

    mgr = _manager()
    _dead(mgr, "sz")
    fake = _scratch("sz") / "fake"
    fake.mkdir()
    (fake / ".git").write_text(f"gitdir: {tmp_path / 'nowhere' / 'wt'}\n", encoding="utf-8")
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert not paths.session_dir("sz").exists() and seen == []

    trash = paths.sessions_trash_root()
    left = trash / "old.1.2" / "scratch" / "fake"
    left.mkdir(parents=True)
    (left / ".git").write_text("gitdir: ../../nowhere\n", encoding="utf-8")
    assert [p.name for p in sweep_sessions_trash(pid=999999)] == ["old.1.2"]


def test_a_copy_of_a_worktrees_git_file_is_kept_by_its_back_reference(home, tmp_path):
    """A ``.git`` file copied from a registered worktree names a real admin
    (``commondir``), so it is a candidate; its admin names the original, so
    the copy is kept as ``backref``. A back reference that does not match is
    never read as "delete it" (s1433-bl @2549fa528): the directory stays,
    with one notice, and the original keeps its files and registration."""
    import shutil as _shutil  # copying a file in the test, not deleting

    from claude_launcher.daemon import paths

    repo = _repo_with_remote(tmp_path)
    original = _scope_worktree(repo, tmp_path / "works" / "orig", owner="sz")
    mgr = _manager()
    _dead(mgr, "sz")
    copy = _scratch("sz") / "copy"
    copy.mkdir()
    _shutil.copyfile(original / ".git", copy / ".git")
    (copy / "only-here.txt").write_text("unique\n", encoding="utf-8")
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert (copy / "only-here.txt").read_text(encoding="utf-8") == "unique\n"
    assert [r["code"] for r in seen[0][2]] == ["backref"]
    assert paths.session_dir("sz").exists()
    assert _registered(repo, original) and (original / "README").exists()


def test_a_worktree_added_through_an_ancestor_junction_is_still_found(home, tmp_path):
    """s1433-bl @2549fa528 (1): the session tree lies under a junction and
    the worktree was added by that path; git writes the resolved path into
    the admin's gitdir. The worktree is still found; its back reference does
    not match as written, so it is kept (``backref``) with its unsaved file."""
    repo = _repo_with_remote(tmp_path)
    real = tmp_path / "real"
    (real / "s2" / "scratch").mkdir(parents=True)
    alias = junction(real, tmp_path / "alias")
    top = alias / "s2"
    wt = _scope_worktree(repo, top / "scratch" / "via-alias", owner="s2", dirty=True)
    mgr = _manager()
    _dead(mgr, "s2")
    seen = _kept_spy(mgr)

    assert mgr._take_session_tree("s2", top, "archive") is False

    assert (wt / "notes.txt").read_text(encoding="utf-8") == "unsaved\n"
    assert [r["code"] for r in seen[0][2]] == ["backref"]
    assert _registered(repo, real / "s2" / "scratch" / "via-alias")


def test_a_clean_worktree_through_an_ancestor_junction_is_kept_too(home, tmp_path):
    """Kept even with nothing unsaved: the judgment errs toward keeping."""
    repo = _repo_with_remote(tmp_path)
    real = tmp_path / "real"
    (real / "s2" / "scratch").mkdir(parents=True)
    alias = junction(real, tmp_path / "alias")
    wt = _scope_worktree(repo, alias / "s2" / "scratch" / "via-alias", owner="s2")
    mgr = _manager()
    _dead(mgr, "s2")

    assert mgr._take_session_tree("s2", alias / "s2", "archive") is False
    assert (wt / "README").exists()


def test_a_worktree_with_a_relative_gitdir_is_still_found(home, tmp_path):
    """s1433-bl @2549fa528 (2): ``worktree add --relative-paths`` writes
    relative gitdir files both ways. The worktree is found and its unsaved
    file stays."""
    from claude_launcher.daemon import paths

    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "s1")
    at = _scratch("s1") / "scope-rel"
    done = subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--relative-paths",
                           "-b", "scope/rel", str(at), "master"], capture_output=True, text=True)
    if done.returncode:
        pytest.skip(f"git has no --relative-paths: {done.stderr.strip()}")
    assert not os.path.isabs((at / ".git").read_text(encoding="utf-8")[len("gitdir:"):].strip())
    (at / "notes.txt").write_text("unsaved\n", encoding="utf-8")
    seen = _kept_spy(mgr)

    mgr.archive("s1")

    assert (at / "notes.txt").read_text(encoding="utf-8") == "unsaved\n"
    assert [r["code"] for r in seen[0][2]] == ["changes"]
    assert paths.session_dir("s1").exists()


def test_a_second_archive_of_the_same_kept_tree_sends_no_second_notice(home, tmp_path):
    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "sz")
    _scope_worktree(repo, _scratch("sz") / "scope-a", owner="sz", dirty=True)
    seen = _kept_spy(mgr)

    mgr.archive("sz")
    mgr.archive("sz")

    assert len(seen) == 1


def test_the_trash_sweep_leaves_a_worktree_moved_there_with_its_session(home, tmp_path):
    """A daemon that moved a session directory to the trash before this
    change parted its worktree from its registration: the back reference no
    longer matches, the admin still names a worktree -- left for a person."""
    import os as _os

    from claude_launcher.daemon import paths
    from claude_launcher.daemon.manager import sweep_sessions_trash

    repo = _repo_with_remote(tmp_path)
    wt = _scope_worktree(repo, _scratch("old") / "scope-a", owner="old")
    trash = paths.sessions_trash_root()
    trash.mkdir(parents=True, exist_ok=True)
    moved = trash / "old.1.2"
    _os.replace(paths.session_dir("old"), moved)

    assert sweep_sessions_trash(pid=999999) == []
    assert (moved / "scratch" / "scope-a" / "README").exists()
    assert not wt.exists()


def test_a_worktree_below_the_shallow_bound_takes_the_careful_path(home, tmp_path):
    """s1433-bl @6493a5686: below SHALLOW_DEPTH the look cannot say "none";
    it answers "maybe", so archive takes worktrees where they lie and an
    unsaved file in a deep one stays where it was."""
    from claude_launcher.daemon import paths, tree_delete

    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "sz")
    deep = _scratch("sz")
    for i in range(tree_delete.SHALLOW_DEPTH + 1):
        deep = deep / f"d{i}"
    wt = _scope_worktree(repo, deep / "scope-deep", owner="sz", dirty=True)
    assert tree_delete.may_hold_worktree(paths.session_dir("sz")) is True
    seen = _kept_spy(mgr)

    mgr.archive("sz")

    assert (wt / "notes.txt").read_text(encoding="utf-8") == "unsaved\n"
    assert [r["code"] for r in seen[0][2]] == ["changes"]
    assert _registered(repo, wt)


def test_a_shallow_tree_with_no_worktree_answers_no(home, tmp_path):
    from claude_launcher.daemon import tree_delete

    top = tmp_path / "s"
    (top / "a" / "b").mkdir(parents=True)
    (top / "a" / "b" / "f.txt").write_text("x", encoding="utf-8")
    assert tree_delete.may_hold_worktree(top) is False


def test_a_worktree_below_the_shallow_bound_stays_on_the_loop_path_too(home, tmp_path):
    """The loop path of the same case: archive does not move the tree to the
    trash (which would part the worktree from its registration); the
    worktree stays where it is, unsaved file and registration with it."""
    import asyncio

    from claude_launcher.daemon import paths, tree_delete

    repo = _repo_with_remote(tmp_path)
    mgr = _manager()
    _dead(mgr, "sz")
    deep = _scratch("sz")
    for i in range(tree_delete.SHALLOW_DEPTH + 1):
        deep = deep / f"d{i}"
    wt = _scope_worktree(repo, deep / "scope-deep", owner="sz", dirty=True)
    seen = _kept_spy(mgr)

    async def run():
        mgr.archive("sz")
        for _ in range(1000):
            if seen:
                break
            await asyncio.sleep(0.01)

    asyncio.run(run())
    assert (wt / "notes.txt").read_text(encoding="utf-8") == "unsaved\n"
    assert _registered(repo, wt)
    assert _trash_entries() == []
    assert (paths.session_dir("sz") / "output.log").exists()
