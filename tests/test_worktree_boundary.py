"""claunch-t9ska.12: where ``worktree_remove.remove`` may take a checkout.

DESIGN option 2 (th-a0dbf0 m-c3727f93): a checkout with a creation record
goes only from under the worktrees root; one without a record is judged by
its git registration, compared as written (no link resolved), and the answer
says so (``judged_by: registration``). DECISION (iii) (m-c6758b1b): a
record marked ``named_path`` -- a path a person or the planner chose --
goes from that path as written. Plus two criteria added to the issue: the
admin entry taken is the one whose ``gitdir`` names the checkout as written,
and the deletion walk never enters a linked worktree below its top.

Real git worktrees and real junctions (``mklink /J``) throughout.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from claude_launcher import worktree, worktree_remove
from claude_launcher.worktree_clone import links

pytestmark = pytest.mark.worktree

WINDOWS = sys.platform == "win32"
SRC = Path(__file__).resolve().parent.parent / "src" / "claude_launcher"


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          check=True).stdout


def _build_repo(root):
    git("init", "-q", "-b", "master", cwd=root)
    git("config", "user.email", "t@example.com", cwd=root)
    git("config", "user.name", "t", cwd=root)
    (root / "a.txt").write_text("hi\n", encoding="utf-8")
    git("add", "-A", cwd=root)
    git("commit", "-qm", "init", cwd=root)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv(worktree.WORKTREE_DIR_ENV, raising=False)
    monkeypatch.setenv(worktree.SESSION_ENV, "w1")
    monkeypatch.setattr(worktree_remove, "RETRY_SECONDS", 0)


@pytest.fixture
def repo(tmp_path, repo_template):
    return repo_template("worktree-boundary", _build_repo, tmp_path / "repo")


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


def _listed(repo: Path) -> list:
    out = git("worktree", "list", "--porcelain", cwd=repo)
    return [os.path.normcase(os.path.abspath(line[len("worktree "):]))
            for line in out.splitlines() if line.startswith("worktree ")]


def _is_listed(repo: Path, path: Path) -> bool:
    return os.path.normcase(os.path.abspath(path)) in _listed(repo)


def _plain_worktree(repo: Path, at: Path) -> Path:
    """A worktree ``git worktree add`` made with no creation record, as the
    scope checkouts under scratch were made before the record existed."""
    at.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "-q", "--detach", str(at), "master", cwd=repo)
    return at


# --------------------------------------------------------------------------- #
# (a) a creation record: under the worktrees root only
# --------------------------------------------------------------------------- #

def test_a_recorded_checkout_under_the_worktrees_root_is_removed_by_its_record(repo):
    wt = worktree.create(repo, "mine").path
    done = worktree_remove.remove(repo, wt)
    assert done["state"] == "removed", done
    assert done["judged_by"] == worktree_remove.BY_RECORD
    assert not wt.exists() and not _is_listed(repo, wt)


def test_a_recorded_checkout_left_outside_by_a_changed_worktree_dir_is_kept(
        repo, tmp_path, monkeypatch):
    """CLAUNCH_WORKTREE_DIR changed after the checkout was made: the record
    says claunch made it, the root no longer holds it, so it stays and the
    answer says what to do."""
    monkeypatch.setenv(worktree.WORKTREE_DIR_ENV, str(tmp_path / "before"))
    wt = worktree.create(repo, "moved").path
    (wt / "work.txt").write_text("mine\n", encoding="utf-8")
    git("add", "work.txt", cwd=wt)
    git("commit", "-qm", "work", cwd=wt)
    monkeypatch.setenv(worktree.WORKTREE_DIR_ENV, str(tmp_path / "after"))
    done = worktree_remove.remove(repo, wt, explicit=True, force=True)
    assert done["state"] == "kept" and done["code"] == worktree_remove.OUTSIDE_ROOT, done
    assert "CLAUNCH_WORKTREE_DIR" in done["reason"]
    assert (wt / "work.txt").read_text(encoding="utf-8") == "mine\n"
    assert _is_listed(repo, wt)
    monkeypatch.setenv(worktree.WORKTREE_DIR_ENV, str(tmp_path / "before"))
    assert worktree_remove.remove(repo, wt, explicit=True, force=True)["state"] == "removed"


def test_a_recorded_checkout_named_through_a_junction_is_kept(repo, tmp_path):
    """The record's checkout reached through a junction to its parent, from
    outside the root: as written it is not under the root, so it stays, and
    so do its files. (A junction at the path itself is refused before:
    ``guarded``.)"""
    wt = worktree.create(repo, "real").path
    (wt / "notes.txt").write_text("keep\n", encoding="utf-8")
    via = tmp_path / "elsewhere" / "via"
    junction(wt.parent, via)
    done = worktree_remove.remove(repo, via / wt.name, explicit=True, force=True)
    assert done["state"] == "kept" and done["code"] == worktree_remove.OUTSIDE_ROOT, done
    assert (wt / "notes.txt").read_text(encoding="utf-8") == "keep\n"
    assert links.is_link(via) and _is_listed(repo, wt)
    at_itself = tmp_path / "elsewhere" / "itself"
    junction(wt, at_itself)
    done = worktree_remove.remove(repo, at_itself, explicit=True, force=True)
    assert done["state"] == "kept" and done["code"] == worktree_remove.GUARDED, done
    assert (wt / "notes.txt").read_text(encoding="utf-8") == "keep\n"


# --------------------------------------------------------------------------- #
# (b) no record: the git registration as written
# --------------------------------------------------------------------------- #

def test_a_legacy_scratch_scope_checkout_goes_by_its_registration(repo, tmp_path):
    """A scope checkout under a session's scratch made before the creation
    record: no record, registered, owner in the legacy file -- scope_prune
    keeps taking it, and the answer says how it was judged."""
    import json

    wt = _plain_worktree(repo, tmp_path / "sessions" / "s1" / "scratch" / "scope-x-1")
    admin = worktree_remove._admin(wt)
    (admin / worktree_remove.SCOPE_OWNER).write_text(json.dumps({"session": "w1"}),
                                                    encoding="utf-8")
    done = worktree_remove.remove(repo, wt)
    assert done["state"] == "removed", done
    assert done["judged_by"] == worktree_remove.BY_REGISTRATION
    assert "no creation record" in done["reason"]
    assert not wt.exists() and not _is_listed(repo, wt)


@pytest.mark.parametrize("adopted", [True, False, None])
def test_only_an_adopted_record_is_judged_by_registration(repo, tmp_path, adopted):
    """milestone._claim_scope's record for a reused legacy checkout says
    ``adopted``: judged by registration and removed. The same record
    without that mark is a creation record, and outside the root it stays
    (s1433 msg-cd3c0b8b2799)."""
    wt = _plain_worktree(repo, tmp_path / "scratch" / "scope-z")
    record = {"mode": "", "purpose": "scope", "owner": "w1", "scope": "z"}
    if adopted is not None:
        record["adopted"] = adopted
    worktree._write_record(wt, record)
    done = worktree_remove.remove(repo, wt, explicit=True, force=True)
    if adopted:
        assert done["state"] == "removed", done
        assert done["judged_by"] == worktree_remove.BY_REGISTRATION
        assert not _is_listed(repo, wt)
    else:
        assert done["state"] == "kept" and done["code"] == worktree_remove.OUTSIDE_ROOT, done
        assert done["judged_by"] == worktree_remove.BY_RECORD
        assert wt.is_dir() and _is_listed(repo, wt)


def test_reusing_a_legacy_scope_checkout_keeps_it_removable(repo, tmp_path):
    """The real writer: milestone._claim_scope on a checkout with no record."""
    from claude_launcher import milestone

    wt = _plain_worktree(repo, tmp_path / "scratch" / "scope-q")
    milestone._claim_scope(str(wt), "q", "w1")
    assert worktree._read_record(wt).get("adopted") is True
    done = worktree_remove.remove(repo, wt)
    assert done["state"] == "removed" and done["judged_by"] == "registration", done


@pytest.mark.parametrize("where", ["delayed-sweep-0123/2/checkout", "merge-train/t-1/wt"])
def test_unrecorded_checkouts_outside_the_root_are_still_cleaned(repo, tmp_path, where):
    """The 169 unrecorded checkouts outside the root this machine lists
    (delayed-sweep attempts, merge-train trees, ...): a caller's explicit,
    forced removal still takes them, judged by registration (s1433
    msg-964300edeab7)."""
    wt = _plain_worktree(repo, tmp_path / "scratch" / where)
    (wt / "junk.txt").write_text("x\n", encoding="utf-8")
    done = worktree_remove.remove(repo, wt, explicit=True, force=True)
    assert done["state"] == "removed", done
    assert done["judged_by"] == worktree_remove.BY_REGISTRATION
    assert not wt.exists() and not _is_listed(repo, wt)


def test_an_unrecorded_checkout_named_through_a_junction_is_not_a_worktree(repo, tmp_path):
    """git records the resolved path; the junction's path is not it, so the
    registration as written does not match and nothing is deleted."""
    wt = _plain_worktree(repo, tmp_path / "scratch" / "scope-y")
    (wt / "notes.txt").write_text("keep\n", encoding="utf-8")
    via = tmp_path / "other" / "via"
    junction(wt, via)
    done = worktree_remove.remove(repo, via, explicit=True, force=True)
    assert done["state"] == "kept" and done["code"] == worktree_remove.NOT_WORKTREE, done
    assert done["judged_by"] == worktree_remove.BY_REGISTRATION
    assert (wt / "notes.txt").read_text(encoding="utf-8") == "keep\n"
    assert _is_listed(repo, wt)


def test_a_lease_checkout_has_no_record_and_goes_by_its_registration(repo, tmp_path):
    """test_exec's lease checkout is made without a creation record
    (claunch-t9ska.15 moves it later); its recovery still removes it."""
    from claude_launcher import test_exec

    workdir = tmp_path / "lease" / "w-1"
    checkout = workdir / "checkout"
    head = git("rev-parse", "HEAD", cwd=repo).strip()
    test_exec.add_detached(str(repo), checkout, head)
    assert worktree._read_record(checkout) == {}
    done = worktree_remove.remove(str(repo), checkout, explicit=True, force=True)
    assert done["state"] == "removed", done
    assert done["judged_by"] == worktree_remove.BY_REGISTRATION
    assert not _is_listed(repo, checkout)


# --------------------------------------------------------------------------- #
# (iii) named_path: the path a person or the planner chose, as written
# --------------------------------------------------------------------------- #

def test_a_named_path_goes_from_that_path_only(repo, tmp_path):
    chosen = tmp_path / "chosen" / "integ"
    wt = worktree.create(repo, "integ", path=chosen, named_path=True).path
    record = worktree._read_record(wt)
    assert record["named_path"] is True
    assert record["path_named"] == os.path.abspath(str(chosen))

    via = tmp_path / "via-link"
    junction(chosen.parent, via)
    kept = worktree_remove.remove(repo, via / chosen.name, explicit=True, force=True)
    assert kept["state"] == "kept" and kept["code"] == worktree_remove.OUTSIDE_ROOT, kept
    assert wt.is_dir() and _is_listed(repo, wt)
    links.remove_link(str(via))

    done = worktree_remove.remove(repo, chosen, explicit=True, force=True)
    assert done["state"] == "removed", done
    assert done["judged_by"] == worktree_remove.BY_NAMED_PATH
    assert not wt.exists() and not _is_listed(repo, wt)


def test_a_path_chosen_without_named_path_is_kept_outside_the_root(repo, tmp_path):
    wt = worktree.create(repo, "picked", path=tmp_path / "picked").path
    done = worktree_remove.remove(repo, wt, explicit=True, force=True)
    assert done["state"] == "kept" and done["code"] == worktree_remove.OUTSIDE_ROOT, done
    assert wt.is_dir() and _is_listed(repo, wt)


def test_named_path_needs_a_path():
    with pytest.raises(worktree.WorktreeError):
        worktree.create(Path("."), "x", named_path=True)


def _calls_naming_a_path(tree: ast.AST):
    """``(function, line)`` of every call that passes ``named_path=`` or
    ``named=`` with anything but the literal ``False``."""
    found = []

    class Visit(ast.NodeVisitor):
        def __init__(self):
            self.where = []

        def visit_FunctionDef(self, node):
            self.where.append(node.name)
            self.generic_visit(node)
            self.where.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node):
            for kw in node.keywords:
                if kw.arg in ("named_path", "named") and not (
                        isinstance(kw.value, ast.Constant) and kw.value.value is False):
                    found.append(".".join(self.where) or "<module>")
            self.generic_visit(node)

    Visit().visit(tree)
    return found


def test_only_the_integration_and_verify_checkouts_name_a_path():
    """DECISION (iii) condition 1: ``named_path`` reaches ``worktree.create``
    from ``milestone._checkout`` alone, and ``_checkout`` is given ``named``
    by ``ensure_worktree`` (the integration checkout) and ``verify_checkout``
    alone."""
    callers: dict = {}
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for where in _calls_naming_a_path(tree):
            callers.setdefault(str(path.relative_to(SRC)).replace("\\", "/"), []).append(where)
    assert callers == {"milestone.py": ["_checkout", "ensure_worktree",
                                        "verify_checkout"]}, callers


# --------------------------------------------------------------------------- #
# _unregister: the entry that names the checkout as written
# --------------------------------------------------------------------------- #

def test_unregister_takes_the_entry_written_for_the_checkout_not_one_through_a_junction(
        repo, tmp_path):
    """Two admin entries resolve to one directory: one names it, the other
    names a junction to it (and sorts first). Removing the checkout takes
    its own entry only (s1433 Q1, msg-964300edeab7)."""
    target = _plain_worktree(repo, tmp_path / "wt" / "zz")
    other = _plain_worktree(repo, tmp_path / "wt" / "aa")
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir",
                      cwd=repo).strip())
    entries = {e.name: e for e in (common / "worktrees").iterdir()}
    assert set(entries) == {"zz", "aa"}
    via = tmp_path / "via-zz"
    junction(target, via)
    (entries["aa"] / "gitdir").write_text(str(via / ".git") + "\n", encoding="utf-8")

    done = worktree_remove.remove(repo, target, explicit=True, force=True)
    assert done["state"] == "removed", done
    assert not entries["zz"].exists()
    assert (entries["aa"] / "gitdir").read_text(encoding="utf-8").strip() == str(via / ".git")
    assert other.is_dir()


def test_unregister_with_no_entry_written_for_it_takes_nothing(repo, tmp_path):
    target = _plain_worktree(repo, tmp_path / "wt" / "only")
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir",
                      cwd=repo).strip())
    entry = common / "worktrees" / "only"
    via = tmp_path / "via-only"
    junction(target, via)
    (entry / "gitdir").write_text(str(via / ".git") + "\n", encoding="utf-8")
    assert "no admin entry names it" in worktree_remove._unregister(repo, target)
    assert entry.is_dir()


# --------------------------------------------------------------------------- #
# the last line of defence: the walk never enters a linked worktree
# --------------------------------------------------------------------------- #

def test_delete_directory_leaves_a_deep_linked_worktree_whole(repo, tmp_path):
    top = tmp_path / "session" / "scratch"
    deep = _plain_worktree(repo, top / "a" / "b" / "c" / "d" / "e" / "f" / "wt")
    (deep / "unsaved.txt").write_text("not committed\n", encoding="utf-8")
    (top / "a" / "plain.txt").write_text("x\n", encoding="utf-8")

    done = worktree_remove.delete_directory(top)
    assert done["removed"] is False, done
    assert [os.path.normcase(p) for p in done["nested"]] == [os.path.normcase(str(deep))]
    assert "linked worktree" in done["reason"]
    assert (deep / "unsaved.txt").read_text(encoding="utf-8") == "not committed\n"
    assert (deep / ".git").is_file() and _is_listed(repo, deep)
    assert not (top / "a" / "plain.txt").exists()


def test_a_checkout_holding_a_linked_worktree_is_removed_partially(repo, tmp_path):
    outer = worktree.create(repo, "outer").path
    inner = _plain_worktree(repo, outer / "build" / "inner")
    (inner / "unsaved.txt").write_text("x\n", encoding="utf-8")
    done = worktree_remove.remove(repo, outer, explicit=True, force=True)
    assert done["state"] == "partial", done
    assert (inner / "unsaved.txt").is_file() and _is_listed(repo, inner)
    assert _is_listed(repo, outer)


def test_a_submodule_like_gitdir_is_still_deleted(tmp_path):
    """A ``gitdir:`` file whose admin has no ``commondir`` (a submodule's) is
    no linked worktree: the walk deletes it as an ordinary tree."""
    top = tmp_path / "t"
    sub = top / "sub"
    admin = tmp_path / "modules" / "sub"
    admin.mkdir(parents=True)
    sub.mkdir(parents=True)
    (sub / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    (sub / "f.txt").write_text("x\n", encoding="utf-8")
    done = worktree_remove.delete_directory(top)
    assert done["removed"] is True and done["nested"] == [], done
    assert not top.exists()


# --------------------------------------------------------------------------- #
# reposync and delayed_sweep: temporary checkouts under the root
# --------------------------------------------------------------------------- #

def test_reposync_rebases_in_a_temporary_checkout_under_the_root(repo, tmp_path, monkeypatch):
    from claude_launcher import reposync

    seen = {}
    real = worktree.create

    def spy(root, name, **kw):
        seen["path"] = kw["path"]
        return real(root, name, **kw)

    monkeypatch.setattr(worktree, "create", spy)
    head = git("rev-parse", "HEAD", cwd=repo).strip()
    plan = reposync.Plan.__new__(reposync.Plan)
    plan.repo, plan.local, plan.upstream = str(repo), head, head
    assert reposync._rebased_tip(plan, str(tmp_path / "scratch")) == head
    where = Path(seen["path"])
    assert where.parent == worktree.worktrees_dir(repo) / worktree.PURPOSE_DIRS[worktree.PURPOSE_TEMP]
    assert where.name.startswith("rs-")
    assert not where.exists() and not _is_listed(repo, where)
    assert not (tmp_path / "scratch").exists()
