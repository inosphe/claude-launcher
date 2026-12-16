"""claunch-t9ska.4: the one removal (``worktree_remove``).

The first block is I10 -- the user's first requirement (th-a0dbf0
m-4b5f63a9): a real junction, made the way Windows tooling makes one
(``mklink /J``, no developer mode needed), pointing at a source directory
with a marker file; every deletion path runs, and the marker survives.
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

from claude_launcher import milestone, worktree, worktree_remove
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
    monkeypatch.delenv(worktree.WORKTREE_DIR_ENV, raising=False)
    monkeypatch.setenv(worktree.SESSION_ENV, "w1")
    monkeypatch.setattr(worktree_remove, "RETRY_SECONDS", 0)


@pytest.fixture
def repo(tmp_path, repo_template):
    return repo_template("worktree-remove", _build_repo, tmp_path / "repo")


@pytest.fixture
def source(tmp_path):
    """The directory a junction points at, with the marker that must stay."""
    src = tmp_path / "source"
    (src / "deep").mkdir(parents=True)
    (src / "marker.txt").write_text("keep\n", encoding="utf-8")
    (src / "deep" / "marker2.txt").write_text("keep\n", encoding="utf-8")
    return src


def _survived(src: Path) -> None:
    assert (src / "marker.txt").read_text(encoding="utf-8") == "keep\n"
    assert (src / "deep" / "marker2.txt").read_text(encoding="utf-8") == "keep\n"


def junction(target: Path, at: Path) -> None:
    """A real junction: ``mklink /J`` on Windows, a directory symlink elsewhere."""
    at.parent.mkdir(parents=True, exist_ok=True)
    if WINDOWS:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(at), str(target)],
                       capture_output=True, check=True)
        assert links.is_junction(at)
    else:
        os.symlink(str(target), str(at), target_is_directory=True)
    assert links.is_link(at)


def _ignored_junction(wt: Path, src: Path) -> Path:
    """A junction in an ignored directory (``build/``): git status lists
    nothing, so the I11 check lets the removal reach the walk."""
    at = wt / "build" / "shared"
    junction(src, at)
    return at


@pytest.fixture
def links_on(monkeypatch):
    monkeypatch.setattr(worktree_remove, "REMOVE_LINKS", True)


# --------------------------------------------------------------------------- #
# I10: the marker survives every deletion path
# --------------------------------------------------------------------------- #

def test_link_removal_is_on_after_the_junction_tests(monkeypatch):
    """The gate (design v3 3.3): link removal is switched on only together
    with the real-junction tests below, which run it on every path."""
    assert worktree_remove.REMOVE_LINKS is True


def test_with_links_off_a_checkout_holding_a_junction_stays_whole(repo, source, monkeypatch):
    monkeypatch.setattr(worktree_remove, "REMOVE_LINKS", False)
    wt = worktree.create(repo, "linked").path
    at = _ignored_junction(wt, source)
    done = worktree_remove.remove(repo, wt)
    assert done["state"] == "kept" and done["code"] == worktree_remove.LINK
    assert str(at).lower() in done["reason"].lower()
    assert links.is_link(at)
    _survived(source)


def test_remove_takes_the_junction_itself_and_leaves_its_target(repo, source, links_on):
    wt = worktree.create(repo, "linked").path
    _ignored_junction(wt, source)
    (wt / "build" / "out.o").write_text("x", encoding="utf-8")
    done = worktree_remove.remove(repo, wt)
    assert done["state"] == "removed", done
    assert not os.path.lexists(wt)
    assert [Path(p).name for p in done["links"]] == ["shared"]
    _survived(source)
    assert "linked" not in git("worktree", "list", cwd=repo)
    assert git("branch", "--list", "linked", cwd=repo).strip()  # the branch stays


def test_force_removal_also_never_follows_the_junction(repo, source, links_on):
    wt = worktree.create(repo, "forced").path
    junction(source, wt / "node_modules")  # untracked: only force takes it
    (wt / "a.txt").write_text("changed\n", encoding="utf-8")
    kept = worktree_remove.remove(repo, wt, explicit=True)
    assert kept["code"] == worktree_remove.CHANGES
    done = worktree_remove.remove(repo, wt, explicit=True, force=True)
    assert done["state"] == "removed"
    assert done["discarded"]["tracked"] == ["a.txt"]
    assert "node_modules" in done["discarded"]["untracked"][0]
    _survived(source)


def test_temp_untracked_cleanup_removes_the_junction_itself(repo, source, links_on):
    wt = worktree.create(repo, "temp", purpose=worktree.PURPOSE_TEMP).path
    junction(source, wt / "shared")
    (wt / "made").mkdir()
    junction(source, wt / "made" / "inner")
    (wt / "made" / "f.txt").write_text("x", encoding="utf-8")
    done = worktree_remove.delete_entries(wt, ["shared/marker.txt", "shared", "made",
                                               "../escape"])
    # A path under a link is skipped (deleting there reaches the target).
    assert done["skipped"] == ["shared/marker.txt", "../escape"]
    assert done["removed"] == ["shared", "made"]
    assert not os.path.lexists(wt / "shared") and not os.path.lexists(wt / "made")
    _survived(source)


def _hold(monkeypatch, name):
    """``os.unlink`` of files named ``name`` fails, as a held file does;
    answers the function that lets go."""
    real_unlink = os.unlink

    def busy(p, *a, **kw):
        if os.path.basename(str(p)) == name:
            raise PermissionError(13, "held by another process", str(p))
        return real_unlink(p, *a, **kw)

    monkeypatch.setattr(worktree_remove.os, "unlink", busy)
    monkeypatch.setattr(worktree_remove.os, "chmod", lambda *a, **kw: None)
    return lambda: monkeypatch.setattr(worktree_remove.os, "unlink", real_unlink)


def _marker(wt: Path):
    admin = worktree._admin_dir(wt)
    path = admin / worktree_remove.REMOVING
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def test_a_partial_removal_run_again_keeps_the_target(repo, source, links_on, monkeypatch):
    wt = worktree.create(repo, "partial").path
    _ignored_junction(wt, source)
    (wt / "build" / "held.bin").write_text("x", encoding="utf-8")
    let_go = _hold(monkeypatch, "held.bin")
    first = worktree_remove.remove(repo, wt)
    assert first["state"] == "partial" and "resumed" not in first
    assert first["left"] and first["left"][0].endswith("held.bin")
    assert "partial" in git("worktree", "list", cwd=repo)  # still registered
    _survived(source)
    mark = _marker(wt)
    assert mark["session"] == "w1" and mark["force"] is False and mark["at"]
    # The first pass deleted tracked files and the .gitignore: a second change
    # check would keep the checkout for ever, so the rerun skips only that --
    # and a link that appeared since is still removed as itself.
    assert not (wt / "a.txt").exists() and not (wt / ".gitignore").exists()
    junction(source, wt / "build" / "again")
    let_go()
    second = worktree_remove.remove(repo, wt)
    assert second["state"] == "removed", second
    assert second["resumed"] == mark
    assert [Path(p).name for p in second["links"]] == ["again"]
    assert not os.path.lexists(wt)
    _survived(source)


def test_a_rerun_still_stops_at_the_boundary(repo, source, links_on, monkeypatch):
    """(b) the marker skips the change check, never the walk's guards."""
    wt = worktree.create(repo, "rerun").path
    (wt / "build").mkdir()
    (wt / "build" / "held.bin").write_text("x", encoding="utf-8")
    let_go = _hold(monkeypatch, "held.bin")
    assert worktree_remove.remove(repo, wt)["state"] == "partial"
    let_go()
    junction(source, wt / "build" / "shared")
    real = links.classify
    monkeypatch.setattr(worktree_remove.links, "classify",
                        lambda p, st=None: links.DIR if real(p, st) == links.DIR_LINK
                        else real(p, st))
    done = worktree_remove.remove(repo, wt)
    assert done["code"] == worktree_remove.OUTSIDE and done["resumed"]
    _survived(source)


def test_the_marker_is_written_only_after_the_checks_pass(repo, monkeypatch):
    """(a) a checkout kept for its changes, a dry run, and one kept for its
    owner carry no marker; a forced removal records that it was forced."""
    wt = worktree.create(repo, "marked").path
    (wt / "a.txt").write_text("edited\n", encoding="utf-8")
    assert worktree_remove.remove(repo, wt)["code"] == worktree_remove.CHANGES
    assert worktree_remove.remove(repo, wt, explicit=True, force=True,
                                  dry_run=True)["dry_run"]
    assert worktree_remove.remove(repo, wt, session="w2")["code"] == worktree_remove.OWNER
    assert _marker(wt) is None
    (wt / "build").mkdir()
    (wt / "build" / "held.bin").write_text("x", encoding="utf-8")
    let_go = _hold(monkeypatch, "held.bin")
    forced = worktree_remove.remove(repo, wt, explicit=True, force=True)
    assert forced["state"] == "partial" and forced["discarded"]["tracked"] == ["a.txt"]
    assert _marker(wt)["force"] is True
    let_go()
    again = worktree_remove.remove(repo, wt)
    assert again["state"] == "removed" and again["resumed"]["force"] is True


@pytest.mark.skipif(not WINDOWS, reason="MAX_PATH is a Windows limit")
def test_a_junction_below_a_path_longer_than_max_path(repo, source, links_on):
    wt = worktree.create(repo, "long").path
    _ignored_junction(wt, source)
    # A directory chain past 260 characters, made through \\?\ paths, with a
    # junction at its far end: mklink cannot make it there, so it is made
    # short and the chain is moved under it.
    deep = worktree_remove._ext(str(wt / "build"))
    for i in range(12):
        deep = os.path.join(deep, f"d{i:02d}-" + "x" * 20)
    os.makedirs(deep)
    short = wt / "build" / "s"
    junction(source, short / "far")
    os.rename(worktree_remove._ext(str(short)), os.path.join(deep, "s"))
    far = os.path.join(deep, "s", "far")
    assert len(far) > 300 and links.is_junction(far)
    with open(os.path.join(deep, "f.txt"), "w", encoding="utf-8") as f:
        f.write("x")
    done = worktree_remove.remove(repo, wt)
    assert done["state"] == "removed", done
    assert not os.path.lexists(wt)
    assert len(done["links"]) == 2
    _survived(source)


def _stale(repo, root: Path, name: str):
    """A temporary checkout milestone.py's integrate left in the old C:/cm
    root: registered, beside a ``.owner.json`` of a process that has ended."""
    path = root / name
    git("worktree", "add", "--detach", str(path), "HEAD", cwd=repo)
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    Path(str(path) + worktree_remove.LEGACY_OWNER_SUFFIX).write_text(json.dumps(
        {"pid": proc.pid, "host": socket.gethostname(), "session": "s0",
         "started": time.time() - worktree_remove.TEMP_STALE_SECONDS - 60}), encoding="utf-8")
    return path


def test_the_temp_reaper_takes_the_junction_itself(repo, source, links_on, tmp_path):
    """The reaper (claunch-t9ska.3, was milestone's stale cleanup): a legacy
    C:/cm checkout of a dead run, a junction inside, a tracked edit."""
    root = tmp_path / "cm"
    root.mkdir()
    gone = _stale(repo, root, "c-aaaaaa")
    junction(source, gone / "shared")              # untracked: the dead run's
    (gone / "a.txt").write_text("edited\n", encoding="utf-8")
    cleaned = worktree_remove.reap_temp(repo)
    assert [Path(p).name for p in cleaned] == ["c-aaaaaa"]
    assert not os.path.lexists(gone)
    _survived(source)


def test_milestones_own_drop_takes_the_junction_itself(repo, source, links_on, tmp_path):
    path = tmp_path / "cm" / "c-cccccc"
    git("worktree", "add", "--detach", str(path), "HEAD", cwd=repo)
    junction(source, path / "shared")
    milestone._drop_checkout(str(repo), str(path))
    assert not os.path.lexists(path)
    assert "c-cccccc" not in git("worktree", "list", cwd=repo)
    _survived(source)


def test_a_misjudged_link_stops_at_the_boundary(repo, source, links_on, monkeypatch):
    """Requirement 4: should the link test ever call a junction a directory,
    the walk stops at the first directory that resolves outside the
    checkout, before it deletes anything there."""
    wt = worktree.create(repo, "fooled").path
    at = _ignored_junction(wt, source)
    real = links.classify

    def fooled(p, st=None):
        kind = real(p, st)
        return links.DIR if kind == links.DIR_LINK else kind

    monkeypatch.setattr(worktree_remove.links, "classify", fooled)
    done = worktree_remove.remove(repo, wt)
    assert done["state"] == "kept" and done["code"] == worktree_remove.OUTSIDE
    _survived(source)
    monkeypatch.setattr(worktree_remove.links, "classify", real)
    assert links.is_link(at)


def test_a_directory_symlink_is_removed_as_itself(repo, source, links_on, tmp_path):
    probe = tmp_path / "probe"
    try:
        os.symlink(str(source), str(probe), target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("no symlink right here (WinError 1314)")
        raise
    os.unlink(probe) if not WINDOWS else os.rmdir(probe)
    wt = worktree.create(repo, "symlinked").path
    at = wt / "build" / "sym"
    at.parent.mkdir()
    os.symlink(str(source), str(at), target_is_directory=True)
    done = worktree_remove.remove(repo, wt)
    assert done["state"] == "removed", done
    _survived(source)


# --------------------------------------------------------------------------- #
# I9: whose checkout
# --------------------------------------------------------------------------- #

def test_a_sweep_takes_only_its_own_sessions_checkout(repo):
    mine = worktree.create(repo, "mine").path
    theirs = worktree.create(repo, "theirs", owner="w2").path
    unknown = worktree.create(repo, "unknown", owner="").path
    assert worktree_remove.remove(repo, theirs)["code"] == worktree_remove.OWNER
    assert "owner unknown" in worktree_remove.remove(repo, unknown)["reason"]
    assert worktree_remove.remove(repo, mine)["state"] == "removed"
    assert theirs.is_dir() and unknown.is_dir()


def test_an_explicit_removal_takes_an_unowned_one_and_refuses_another_sessions(repo):
    theirs = worktree.create(repo, "theirs", owner="w2").path
    unknown = worktree.create(repo, "unknown", owner="").path
    assert worktree_remove.remove(repo, unknown, explicit=True)["state"] == "removed"
    assert worktree_remove.remove(repo, theirs, explicit=True)["code"] == worktree_remove.OWNER
    # A person's shell, outside any session, may.
    assert worktree_remove.remove(repo, theirs, explicit=True, session="")["state"] == "removed"


def test_a_scope_owner_record_names_the_owner(repo):
    path = repo.parent / "scope-x"
    git("worktree", "add", "-b", "scope/x", str(path), cwd=repo)
    admin = Path(git("rev-parse", "--absolute-git-dir", cwd=path).strip())
    (admin / worktree_remove.SCOPE_OWNER).write_text(json.dumps({"session": "w1"}),
                                                     encoding="utf-8")
    assert worktree_remove.SCOPE_OWNER == milestone.SCOPE_OWNER
    assert worktree_remove.owner_of(path) == "w1"
    assert worktree_remove.remove(repo, path)["state"] == "removed"


# --------------------------------------------------------------------------- #
# I11: what is never lost
# --------------------------------------------------------------------------- #

def test_a_modified_tracked_file_keeps_the_checkout(repo):
    wt = worktree.create(repo, "edited").path
    (wt / "a.txt").write_text("edited\n", encoding="utf-8")
    done = worktree_remove.remove(repo, wt)
    assert done["code"] == worktree_remove.CHANGES and "a.txt" in done["reason"]
    assert (wt / "a.txt").read_text(encoding="utf-8") == "edited\n"


def test_untracked_files_are_judged_against_the_creation_snapshot(repo, monkeypatch):
    """A ``??`` file the checkout was made with goes; a new or changed one
    keeps it; an ignored file goes."""
    real = worktree._snapshot

    def with_seed(dest):
        (dest / "seed.txt").write_text("seed\n", encoding="utf-8")
        return real(dest)

    monkeypatch.setattr(worktree, "_snapshot", with_seed)
    wt = worktree.create(repo, "snap").path
    assert [e["path"] for e in worktree.read_snapshot(wt)["entries"]] == ["seed.txt"]
    (wt / "build").mkdir()
    (wt / "build" / "ignored.o").write_text("x", encoding="utf-8")
    (wt / "seed.txt").write_text("seed, edited\n", encoding="utf-8")
    assert worktree_remove.remove(repo, wt)["code"] == worktree_remove.CHANGES
    (wt / "seed.txt").write_text("seed\n", encoding="utf-8")
    (wt / "new.txt").write_text("new\n", encoding="utf-8")
    assert "new.txt" in worktree_remove.remove(repo, wt)["reason"]
    (wt / "new.txt").unlink()
    done = worktree_remove.remove(repo, wt)
    assert done["state"] == "removed", done
    assert not wt.exists()


# --------------------------------------------------------------------------- #
# guards
# --------------------------------------------------------------------------- #

def test_the_main_checkout_and_unregistered_paths_are_refused(repo, tmp_path):
    assert worktree_remove.remove(repo, repo, explicit=True)["code"] == worktree_remove.GUARDED
    stray = tmp_path / "stray"
    stray.mkdir()
    done = worktree_remove.remove(repo, stray, explicit=True)
    assert done["code"] == worktree_remove.NOT_WORKTREE and stray.is_dir()
    assert (repo / "a.txt").is_file()


def test_a_checkout_path_that_is_itself_a_link_is_refused(repo, links_on):
    wt = worktree.create(repo, "real").path
    alias = repo.parent / "alias"
    junction(wt, alias)
    done = worktree_remove.remove(repo, alias, explicit=True)
    assert done["state"] == "kept" and done["code"] == worktree_remove.GUARDED
    assert (wt / "a.txt").is_file()


def test_a_dry_run_removes_nothing(repo):
    wt = worktree.create(repo, "dry").path
    done = worktree_remove.remove(repo, wt, dry_run=True)
    assert done["state"] == "removed" and done["dry_run"] is True
    assert (wt / "a.txt").is_file()


def test_a_read_only_file_is_removed(repo):
    wt = worktree.create(repo, "ro").path
    (wt / "build").mkdir()
    ro = wt / "build" / "pack.idx"
    ro.write_text("x", encoding="utf-8")
    os.chmod(ro, 0o444)
    assert worktree_remove.remove(repo, wt)["state"] == "removed"


def test_a_directory_already_gone_is_pruned(repo):
    wt = worktree.create(repo, "gone").path
    for child in wt.iterdir():
        child.unlink()
    wt.rmdir()
    done = worktree_remove.remove(repo, wt)
    assert done["state"] == "removed"
    assert "worktrees/gone" not in git("worktree", "list", cwd=repo).replace("\\", "/")


@pytest.mark.parametrize("already_gone", [False, True])
def test_a_removal_unregisters_only_its_own_checkout(repo, tmp_path, already_gone):
    """No repository-wide ``git worktree prune`` (claunch-u87as,
    claunch-t9ska.14): another worktree whose directory is out of sight at that
    moment -- here renamed away -- stays registered."""
    other = worktree.create(repo, "other").path
    away = tmp_path / "other-away"
    wt = worktree.create(repo, "mine").path
    if already_gone:
        for child in wt.iterdir():
            child.unlink()
        wt.rmdir()
    other.rename(away)
    try:
        done = worktree_remove.remove(repo, wt)
    finally:
        away.rename(other)
    assert done["state"] == "removed", done
    listed = git("worktree", "list", "--porcelain", cwd=repo).replace("\\", "/")
    assert "worktrees/other" in listed and "worktrees/mine" not in listed
    assert "prunable" not in listed


def test_the_admin_entry_taken_is_the_one_whose_gitdir_names_the_checkout(repo, tmp_path):
    """Two checkouts with one directory name: git names their admin entries
    ``same`` and ``same1``. Removing the second takes the entry whose
    ``gitdir`` file names it, whatever the entry is called, and only it."""
    # under the worktrees root: a recorded checkout goes from there only
    # (claunch-t9ska.12)
    base = worktree.worktrees_dir(repo)
    first = worktree.create(repo, "same", path=base / "a" / "same").path
    second = worktree.create(repo, "same-b", path=base / "b" / "same").path
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir",
                      cwd=repo).strip())

    def entry_of(checkout):
        for entry in (common / "worktrees").iterdir():
            named = Path((entry / "gitdir").read_text(encoding="utf-8").strip())
            if worktree._same_path(named.parent, checkout):
                return entry
        return None

    keep, take = entry_of(first), entry_of(second)
    assert keep is not None and take is not None and keep != take
    assert worktree_remove.remove(repo, second)["state"] == "removed"
    assert not take.exists() and keep.is_dir()
    assert (keep / "gitdir").is_file()
    listed = git("worktree", "list", "--porcelain", cwd=repo)
    assert "prunable" not in listed and len(listed.split("worktree ")) == 3


def test_the_cli_removes_by_name_and_reports_a_refusal(repo, monkeypatch, capsys):
    from claude_launcher import cli_worktree

    wt = worktree.create(repo, "by-name").path
    (wt / "a.txt").write_text("edited\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    args = type("A", (), {"target": "by-name", "dry_run": False, "json": False})
    assert cli_worktree._cmd_remove(args) == cli_worktree.EXIT_REFUSED
    assert "kept" in capsys.readouterr().out
    git("checkout", "--", "a.txt", cwd=wt)
    assert cli_worktree._cmd_remove(args) == cli_worktree.EXIT_OK
    assert not wt.exists()


def _cli(target, dry_run=False):
    from claude_launcher import cli_worktree

    args = type("A", (), {"target": str(target), "dry_run": dry_run, "json": False})
    return cli_worktree._cmd_remove(args)


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_cli_refuses_a_junction_to_another_checkout(repo, tmp_path, dry_run, capsys):
    """claunch-t9ska.4 review: an argument that is a junction outside any
    checkout, or reaches one through a junction, names nothing -- following
    it named the checkout it points at, and removed that."""
    other = worktree.create(repo, "target-b").path
    here = worktree.create(repo, "holder-a").path
    outside = tmp_path / "alias"
    junction(other, outside)
    (here / "build").mkdir()
    junction(other, here / "build" / "to-b")
    for arg in (outside, outside / "a.txt", here / "build" / "to-b"):
        assert _cli(arg, dry_run=dry_run) == 1, arg
        assert "is a link or junction" in capsys.readouterr().err
    assert (other / "a.txt").is_file() and (here / "a.txt").is_file()
    assert "target-b" in git("worktree", "list", cwd=repo)


@pytest.mark.parametrize("dry_run", [True, False])
def test_every_caller_refuses_a_junction_named_as_the_checkout(repo, tmp_path, dry_run):
    """The web page / prune (worktree_inventory.remove), a sweep
    (worktree_remove.remove) and milestone's own cleanup (_drop_checkout)
    take a path, never resolve it: a junction given as the checkout is
    refused, and the checkout it points at stays whole."""
    from claude_launcher.daemon import worktree_inventory as inv

    other = worktree.create(repo, "pointed-at").path
    (other / "build").mkdir()
    (other / "build" / "marker.txt").write_text("keep\n", encoding="utf-8")
    alias = tmp_path / "alias"
    junction(other, alias)
    answer = worktree_remove.remove(repo, alias, explicit=True, force=True, dry_run=dry_run)
    assert answer["state"] == "kept" and answer["code"] == worktree_remove.GUARDED
    assert worktree_remove.remove(repo, alias, dry_run=dry_run)["state"] == "kept"
    if not dry_run:
        with pytest.raises(inv.RemoveError, match="itself a link"):
            inv.remove(str(repo), str(alias), force=True)
        milestone._drop_checkout(str(repo), str(alias))
    assert (other / "build" / "marker.txt").read_text(encoding="utf-8") == "keep\n"
    assert (other / "a.txt").is_file()
    assert "pointed-at" in git("worktree", "list", cwd=repo)


def test_the_cli_takes_a_directory_inside_the_checkout(repo, monkeypatch):
    wt = worktree.create(repo, "inner").path
    (wt / "sub").mkdir()
    assert _cli(wt / "sub" / ".." / "sub") == 0
    assert not wt.exists()


# --------------------------------------------------------------------------- #
# invariant 3: no deletion tool that can follow a link
# --------------------------------------------------------------------------- #

def test_the_removal_paths_use_no_following_deletion():
    root = Path(__file__).resolve().parents[1] / "src" / "claude_launcher"
    text = (root / "worktree_remove.py").read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines()
                     if not line.lstrip().startswith(("#", "*", "``", "-")))
    body = code.split('"""', 2)[2]  # past the module docstring
    for banned in ("rmtree", "Remove-Item", "rd /s", '"clean"', '"remove"', "--force",
                   "is_junction", "isdir", "is_dir("):
        assert banned not in body, banned
    import inspect

    from claude_launcher import cli_worktree

    for fn in (cli_worktree._resolve_checkout, cli_worktree._cmd_remove):
        src = inspect.getsource(fn)
        src = src.split('"""', 2)[2] if src.count('"""') >= 2 else src
        for banned in ("isdir", "is_dir(", "show-toplevel", "resolve(", "realpath"):
            assert banned not in src, (fn.__name__, banned)
    for rel in ("milestone.py", "cli_worktree.py", "daemon/worktree_inventory.py"):
        other = (root / rel).read_text(encoding="utf-8")
        assert '"worktree", "remove"' not in other, rel
        assert "rmtree" not in other, rel
