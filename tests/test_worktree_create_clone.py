"""worktree.create with a ``clone:`` block (claunch-t9ska.2, a2).

What a2 adds around :mod:`claude_launcher.worktree_clone` (a1): reading the
block (I4, the legacy spec, ``purposes``), where a checkout goes (I15, I6,
purpose subdirectories), the path length check (I16), the git order around
the copy (I14), the post-check that holds a new checkout to its start
commit, the post steps by purpose, the ``??`` snapshot and the creation
record that ``claunch worktree info`` and the Worktrees list read.

The block-clone tests need ``CLAUNCH_REFS_TMP`` on a ReFS volume and skip
visibly without it (I13); the full-copy tests run the same engine on any
Windows volume.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from claude_launcher import cli_worktree, worktree
from claude_launcher.daemon import worktree_inventory
from test_worktree_clone import PWSH, WINDOWS, _shared_clusters, refs_root  # noqa: F401

pytestmark = pytest.mark.worktree

needs_engine = pytest.mark.skipif(not WINDOWS or not PWSH,
                                  reason="the copy engine needs Windows PowerShell or pwsh")


def git(cwd: Path, *args: str, check: bool = True) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
         "-C", str(cwd), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if check:
        assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def make_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    (root / ".gitignore").write_text("Binaries/\n", encoding="utf-8")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    (root / "b.txt").write_text("bee\n", encoding="utf-8")
    (root / "c.txt").write_text("sea\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "one")
    (root / "Binaries").mkdir()
    (root / "Binaries" / "x.bin").write_text("built\n", encoding="utf-8")
    return root


def configure(repo: Path, text: str) -> None:
    path = repo / worktree.CREATE_CONFIG
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def record_of(path: Path) -> dict:
    return json.loads((worktree._admin_dir(path) / worktree.CREATE_RECORD).read_text(encoding="utf-8"))


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.delenv(worktree.SESSION_ENV, raising=False)
    monkeypatch.delenv(worktree.WORKTREE_DIR_ENV, raising=False)
    return make_repo(tmp_path / "Game")


@pytest.fixture
def no_refs(monkeypatch):
    """Pin the method to what a non-ReFS volume gives, whatever tmp_path is on."""
    from claude_launcher.worktree_clone import method
    monkeypatch.setattr(method, "volume_of", lambda p: method.Volume("C:\\", "NTFS"))
    monkeypatch.setattr(worktree, "volume_filesystem", lambda p: "NTFS")


# --- the yaml (I4, legacy spec, purposes, path_margin) ------------------------------


def test_clone_and_create_together_are_refused_and_nothing_is_made(repo):
    configure(repo, "clone: {}\ncreate:\n  command: [x]\n")
    with pytest.raises(worktree.WorktreeError, match="both clone: and create:"):
        worktree.create(repo, "both")
    assert not (worktree.worktrees_dir(repo) / "both").exists()
    assert worktree.creation_mode(repo)["mode"] == worktree.MODE_INVALID


def test_the_legacy_spec_is_read_with_a_warning(repo, no_refs):
    (repo / worktree.LEGACY_SPEC).write_text(
        "version: 1\nexclude: [Binaries]\njunctions: []\nplain_copy: []\n", encoding="utf-8")
    cfg = worktree.load_config(repo)
    assert cfg.kind == "clone" and not cfg.error and cfg.spec.exclude == ["Binaries"]
    assert any("deprecated" in w for w in cfg.warnings)
    wt = worktree.create(repo, "legacy")
    assert not (wt.path / "Binaries").exists()
    assert any("deprecated" in w for w in record_of(wt.path)["warnings"])


def test_a_legacy_spec_with_an_unknown_step_type_is_refused(repo):
    (repo / worktree.LEGACY_SPEC).write_text(
        "version: 1\npost_steps:\n  - type: ue5_generate_solution\n", encoding="utf-8")
    assert "ue5_generate_solution" in worktree.load_config(repo).error


def test_a_create_hook_wins_over_the_legacy_spec(repo):
    (repo / worktree.LEGACY_SPEC).write_text("version: 1\n", encoding="utf-8")
    configure(repo, "create:\n  command: [x]\n")
    assert worktree.load_config(repo).kind == "create"


@pytest.mark.parametrize("purposes", ["[]", "[nightly]", "session"])
def test_bad_step_purposes_are_refused(repo, purposes):
    configure(repo, f"clone:\n  post_steps:\n    - type: shell\n      command: x\n"
                    f"      purposes: {purposes}\n")
    assert "purposes" in worktree.load_config(repo).error


@pytest.mark.parametrize("margin", ["-1", "true", "2.5", "x"])
def test_a_bad_path_margin_is_refused(repo, margin):
    configure(repo, f"clone: {{}}\npath_margin: {margin}\n")
    assert "path_margin" in worktree.load_config(repo).error


# --- where (I15, I6, purposes) -------------------------------------------------------


def test_the_default_root_is_unchanged(repo):
    assert worktree.worktrees_dir(repo) == repo / ".claude" / "worktrees"


def test_an_absolute_override_holds_one_directory_per_repository(repo, tmp_path, monkeypatch):
    trees = tmp_path / "trees"
    monkeypatch.setenv(worktree.WORKTREE_DIR_ENV, str(trees))
    assert worktree.worktrees_dir(repo) == trees / "Game"
    wt = worktree.create(repo, "one")
    assert wt.path == trees / "Game" / "one"
    assert (trees / "Game" / worktree.REPO_MARK).read_text(encoding="utf-8").strip() \
        == worktree._repo_identity(repo)
    # a second repository named Game gets its own hashed directory
    other = make_repo(tmp_path / "elsewhere" / "Game")
    theirs = worktree.worktrees_dir(other)
    assert theirs.parent == trees and theirs.name.startswith("Game-") and len(theirs.name) == 11
    wt2 = worktree.create(other, "one")
    assert wt2.path == theirs / "one"
    assert worktree.worktrees_dir(repo) == trees / "Game"          # unchanged for the first
    assert str(trees) in worktree_inventory.default_bases(str(repo))  # pre-I15 checkouts still listed


def test_the_mark_is_claimed_exclusively(repo, tmp_path):
    """Two repositories creating their first checkout at once: O_EXCL makes
    one the owner, and the other moves to its hashed directory."""
    d = tmp_path / "trees" / "Game"
    d.mkdir(parents=True)
    (d / worktree.REPO_MARK).write_text("someone-else\n", encoding="utf-8")
    got = worktree._claim_repo_dir(d, repo)
    assert got != d and got.name.startswith("Game-")
    assert (got / worktree.REPO_MARK).read_text(encoding="utf-8").strip() == worktree._repo_identity(repo)
    assert worktree._claim_repo_dir(got, repo) == got


def test_an_unmarked_directory_with_content_is_not_claimed(repo, tmp_path, monkeypatch):
    """s469: <value>/<repo name> already holding files with no owner mark is
    nobody's to take -- the hashed name is used and the record says why."""
    trees = tmp_path / "trees"
    (trees / "Game").mkdir(parents=True)
    (trees / "Game" / "someone.txt").write_text("x\n", encoding="utf-8")
    monkeypatch.setenv(worktree.WORKTREE_DIR_ENV, str(trees))
    base = worktree.worktrees_dir(repo)
    assert base.parent == trees and base.name.startswith("Game-")
    wt = worktree.create(repo, "one")
    assert wt.path == base / "one"
    assert not (trees / "Game" / worktree.REPO_MARK).exists()
    assert any("no " + worktree.REPO_MARK in w for w in record_of(wt.path)["warnings"])
    # the claim itself refuses the directory too
    assert worktree._claim_repo_dir(trees / "Game", repo) == base


def test_an_empty_unmarked_directory_is_claimed(repo, tmp_path, monkeypatch):
    trees = tmp_path / "trees"
    (trees / "Game").mkdir(parents=True)
    monkeypatch.setenv(worktree.WORKTREE_DIR_ENV, str(trees))
    assert worktree.create(repo, "one").path == trees / "Game" / "one"
    assert (trees / "Game" / worktree.REPO_MARK).is_file()


def test_an_override_on_another_volume_falls_back_for_a_block_clone_target(repo, tmp_path, monkeypatch):
    configure(repo, "clone: {}\n")
    monkeypatch.setenv(worktree.WORKTREE_DIR_ENV, str(tmp_path / "trees"))
    monkeypatch.setattr(worktree, "_same_volume", lambda a, b: False)
    monkeypatch.setattr(worktree, "volume_filesystem", lambda p: "ReFS")
    base, warnings = worktree.worktree_root(repo)
    assert base == repo / ".claude" / "worktrees"
    assert warnings and "another volume" in warnings[0]
    # not a block-clone target: the override stands
    monkeypatch.setattr(worktree, "volume_filesystem", lambda p: "NTFS")
    assert worktree.worktree_root(repo) == (tmp_path / "trees" / "Game", [])


def test_purposes_get_short_subdirectories(repo):
    assert worktree.create(repo, "s1").path == worktree.worktrees_dir(repo) / "s1"
    sc = worktree.create(repo, "5tq.44", purpose=worktree.PURPOSE_SCOPE)
    assert sc.path == worktree.worktrees_dir(repo) / "sc" / "5tq.44"
    assert record_of(sc.path)["scope"] == "5tq.44"
    t = worktree.create(repo, "", purpose=worktree.PURPOSE_TEMP, detach=True)
    assert t.path.parent == worktree.worktrees_dir(repo) / "t" and len(t.path.name) == 6
    assert git(t.path, "branch", "--show-current") == ""
    assert record_of(t.path)["purpose"] == "temp"
    with pytest.raises(worktree.WorktreeError, match="purpose"):
        worktree.create(repo, "x", purpose="nightly")


def test_an_explicit_path_is_used_as_given(repo, tmp_path):
    dest = tmp_path / "exactly" / "here"
    wt = worktree.create(repo, "explicit", path=dest)
    assert wt.path == dest and record_of(dest)["path_explicit"] is True


def test_the_owner_is_the_session_unless_given(repo, monkeypatch):
    monkeypatch.setenv(worktree.SESSION_ENV, "s-owner")
    assert record_of(worktree.create(repo, "o1").path)["owner"] == "s-owner"
    assert record_of(worktree.create(repo, "o2", owner="other").path)["owner"] == "other"


# --- path length (I16) ---------------------------------------------------------------


def test_a_too_deep_checkout_is_refused_before_anything_is_made(repo, monkeypatch):
    dest = worktree.worktrees_dir(repo) / "deep"
    monkeypatch.setattr(worktree, "PATH_LIMIT", len(str(dest)) + 1 + len(".gitignore") - 1)
    with pytest.raises(worktree.WorktreeError, match="path limit"):
        worktree.create(repo, "deep")
    assert not dest.exists()
    assert len(git(repo, "worktree", "list").splitlines()) == 1


def test_the_length_is_measured_on_the_start_tree(repo, monkeypatch):
    """s469: the checkout holds the tree of its start, not the source's index."""
    first = git(repo, "rev-parse", "HEAD")
    deep = "d" * 40 + "/" + "f" * 40 + ".txt"
    (repo / deep).parent.mkdir()
    (repo / deep).write_text("deep\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "deep")
    dest_old = worktree.worktrees_dir(repo) / "old"
    # room for the old tree (longest: .gitignore), none for the deep file
    monkeypatch.setattr(worktree, "PATH_LIMIT", len(str(dest_old)) + 1 + len(".gitignore"))
    assert worktree.create(repo, "old", start=first).path == dest_old
    with pytest.raises(worktree.WorktreeError, match="path limit"):
        worktree.create(repo, "new")                     # HEAD holds the deep file
    # a staged deep file in the source is not in the start tree
    git(repo, "checkout", "-q", first)
    (repo / deep).parent.mkdir(exist_ok=True)
    (repo / deep).write_text("deep\n", encoding="utf-8")
    git(repo, "add", "-A")
    assert worktree.create(repo, "ol2", start=first).created


def test_path_margin_turns_a_near_miss_into_a_warning(repo, monkeypatch):
    configure(repo, "path_margin: 30\n")
    dest = worktree.worktrees_dir(repo) / "near"
    monkeypatch.setattr(worktree, "PATH_LIMIT", len(str(dest)) + 1 + len(".gitignore") + 10)
    wt = worktree.create(repo, "near")
    warnings = record_of(wt.path)["warnings"]
    assert any("path_margin 30" in w and "build products" in w for w in warnings)


# --- git method, failure, post steps, snapshot ---------------------------------------


def test_git_method_copies_untracked_and_ignored_and_records_it(repo, no_refs):
    configure(repo, "clone: {}\n")
    (repo / "note.txt").write_text("untracked\n", encoding="utf-8")
    wt = worktree.create(repo, "g1", owner="me")
    assert wt.create_mode == "git"
    assert (wt.path / "Binaries" / "x.bin").is_file() and (wt.path / "note.txt").is_file()
    rec = record_of(wt.path)
    assert rec["mode"] == "git" and rec["owner"] == "me" and rec["purpose"] == "session"
    assert rec["errors"] == 0 and any(w.startswith("git mode") for w in rec["warnings"])
    snap = worktree.read_snapshot(wt.path)
    (note,) = [e for e in snap["entries"] if e["path"] == "note.txt"]
    assert note["size"] == len("untracked\n".encode()) or note["size"] > 0
    assert len(note["sha1"]) == 40 and "mtime_ns" in note
    assert rec["untracked"] == len(snap["entries"])


def test_require_cow_refuses_where_cloning_is_impossible(repo, no_refs):
    configure(repo, "clone:\n  require_cow: true\n")
    with pytest.raises(worktree.WorktreeError, match="require_cow"):
        worktree.create(repo, "nocow")
    assert not (worktree.worktrees_dir(repo) / "nocow").exists()


def test_a_failed_copy_leaves_the_checkout_with_its_record(repo, no_refs, monkeypatch):
    configure(repo, "clone: {}\n")

    def broken(source, dest, spec, *, choice=None, **kw):
        return worktree.worktree_clone.CloneResult(choice.method, choice.why, error="engine died")

    monkeypatch.setattr(worktree.worktree_clone, "clone", broken)
    with pytest.raises(worktree.WorktreeError) as caught:
        worktree.create(repo, "broken", owner="me")
    dest = worktree.worktrees_dir(repo) / "broken"
    assert str(dest) in str(caught.value) and "engine died" in str(caught.value)
    rec = record_of(dest)
    assert rec["owner"] == "me" and "engine died" in rec["error"]


def test_snapshot_skips_the_hash_over_the_limit(repo, no_refs, monkeypatch):
    configure(repo, "clone: {}\n")
    (repo / "small.txt").write_text("s\n", encoding="utf-8")
    (repo / "large.txt").write_text("L" * 100, encoding="utf-8")
    monkeypatch.setattr(worktree, "SNAPSHOT_HASH_LIMIT", 50)
    wt = worktree.create(repo, "snap")
    by = {e["path"]: e for e in worktree.read_snapshot(wt.path)["entries"]}
    assert "sha1" in by["small.txt"] and "sha1" not in by["large.txt"]
    assert by["large.txt"]["size"] == 100


def test_a_slow_snapshot_says_so(repo, monkeypatch):
    monkeypatch.setattr(worktree, "SNAPSHOT_SLOW_SECONDS", -1.0)
    rec = record_of(worktree.create(repo, "slow").path)
    assert any(w.startswith("snapshot of") for w in rec["warnings"])


def test_post_steps_run_by_purpose(repo, no_refs):
    configure(repo, (
        "clone:\n  post_steps:\n"
        "    - {type: shell, name: always, command: 'echo hi'}\n"
        "    - {type: shell, name: temp-only, command: 'echo t', purposes: [temp]}\n"))
    names = [s["name"] for s in record_of(worktree.create(repo, "ps").path)["post_steps"]]
    assert names == ["always"]
    t = worktree.create(repo, "pt", purpose=worktree.PURPOSE_TEMP, detach=True)
    assert [s["name"] for s in record_of(t.path)["post_steps"]] == ["temp-only"]


def test_a_failed_required_post_step_fails_the_create_and_keeps_the_record(repo, no_refs):
    configure(repo, "clone:\n  post_steps:\n    - {type: shell, command: 'exit 3', required: true}\n")
    with pytest.raises(worktree.WorktreeError, match="required"):
        worktree.create(repo, "req")
    rec = record_of(worktree.worktrees_dir(repo) / "req")
    assert "required" in rec["error"] and rec["post_steps"][0]["status"] == "failed"


def test_the_inventory_row_and_info_carry_the_record(repo, no_refs, capsys):
    configure(repo, "clone: {}\n")
    wt = worktree.create(repo, "inv", owner="me")
    (row,) = [w for w in worktree_inventory.list_repo(str(repo), [])["worktrees"] if w["name"] == "inv"]
    assert row["create"]["mode"] == "git" and row["create"]["owner"] == "me"
    found = cli_worktree.info_of(str(wt.path / "Binaries"))
    assert found["path"] == str(wt.path) and found["create"]["purpose"] == "session"
    assert found["snapshot"]["untracked"] == record_of(wt.path)["untracked"]
    assert cli_worktree.info_of(str(repo))["error"]


# --- the post-check: a new checkout stands on its start commit ------------------------


def dirty_source(repo: Path) -> None:
    """Staged change (a.txt), unstaged change (b.txt), staged new file (n.txt)."""
    (repo / "a.txt").write_text("staged\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    (repo / "b.txt").write_text("unstaged\n", encoding="utf-8")
    (repo / "n.txt").write_text("new\n", encoding="utf-8")
    git(repo, "add", "n.txt")


def conflicted_source(repo: Path) -> None:
    """A merge stopped on a conflict in c.txt (stages 1-3 in the index)."""
    git(repo, "checkout", "-q", "-b", "side")
    (repo / "c.txt").write_text("side\n", encoding="utf-8")
    git(repo, "commit", "-qam", "side")
    git(repo, "checkout", "-q", "main")
    (repo / "c.txt").write_text("main\n", encoding="utf-8")
    git(repo, "commit", "-qam", "main")
    git(repo, "merge", "side", check=False)
    assert "UU c.txt" in git(repo, "status", "--porcelain")


def assert_at_head(wt: Path) -> None:
    assert git(wt, "status", "--porcelain", "--untracked-files=no") == ""
    assert git(wt, "diff", "HEAD", "--name-only") == ""


@needs_engine
@pytest.mark.parametrize("detach", [False, True], ids=["new-branch", "detached-same-commit"])
def test_full_copy_of_a_dirty_source_is_restored_to_head(repo, no_refs, detach):
    configure(repo, "clone:\n  allow_full_copy: true\n")
    dirty_source(repo)
    wt = worktree.create(repo, "dirty", detach=detach)
    assert wt.create_mode == "full_copy"
    assert_at_head(wt.path)
    assert (wt.path / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert (wt.path / "b.txt").read_text(encoding="utf-8") == "bee\n"
    assert not (wt.path / "n.txt").exists()
    rec = record_of(wt.path)
    assert rec["restored"] == 3 and any("restored to HEAD" in w for w in rec["warnings"])
    # (A) read-tree only when the new HEAD is another commit than the source's
    assert rec["read_tree"].startswith("skipped")


@needs_engine
def test_full_copy_from_a_conflicted_merge_is_restored_to_head(repo, no_refs):
    configure(repo, "clone:\n  allow_full_copy: true\n")
    conflicted_source(repo)
    wt = worktree.create(repo, "merging")
    assert_at_head(wt.path)
    assert (wt.path / "c.txt").read_text(encoding="utf-8") == "main\n"
    assert record_of(wt.path)["restored"] >= 1


@needs_engine
def test_read_tree_runs_when_the_start_is_another_commit(repo, no_refs):
    configure(repo, "clone:\n  allow_full_copy: true\n")
    first = git(repo, "rev-parse", "HEAD")
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    git(repo, "commit", "-qam", "two")
    wt = worktree.create(repo, "older", start=first)
    assert record_of(wt.path)["read_tree"] == "ran", record_of(wt.path).get("warnings")
    assert (wt.path / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert_at_head(wt.path)


@needs_engine
def test_the_post_check_runs_before_the_post_steps(repo, no_refs):
    """A source edit is put back to HEAD; what a post step changes is meant
    and is left alone."""
    configure(repo, (
        "clone:\n  allow_full_copy: true\n  post_steps:\n"
        "    - {type: shell, command: \"Set-Content -NoNewline -Path c.txt -Value stepped\"}\n"))
    (repo / "b.txt").write_text("unstaged\n", encoding="utf-8")
    wt = worktree.create(repo, "order")
    assert (wt.path / "b.txt").read_text(encoding="utf-8") == "bee\n"
    assert (wt.path / "c.txt").read_text(encoding="utf-8") == "stepped"
    assert record_of(wt.path)["restored"] == 1


def test_a_create_hook_checkout_is_checked_but_not_restored(repo, tmp_path):
    hook = tmp_path / "hook.py"
    hook.write_text(
        "import os, subprocess\n"
        "p = os.environ['CLAUNCH_WT_PATH']\n"
        "subprocess.run(['git', 'worktree', 'add', '-b', os.environ['CLAUNCH_WT_BRANCH'], p],"
        " cwd=os.environ['CLAUNCH_WT_ROOT'], check=True, capture_output=True)\n"
        "open(os.path.join(p, 'a.txt'), 'w').write('hooked\\n')\n", encoding="utf-8")
    import sys
    configure(repo, f"create:\n  command: [{json.dumps(sys.executable)}, {json.dumps(str(hook))}]\n")
    wt = worktree.create(repo, "hooked")
    assert (wt.path / "a.txt").read_text(encoding="utf-8") == "hooked\n"
    rec = record_of(wt.path)
    assert rec["restored"] == 0
    assert any("differ from HEAD after the create hook" in w for w in rec["warnings"])
    assert "untracked" in rec and worktree.read_snapshot(wt.path)


# --- block cloning on ReFS (I14) -----------------------------------------------------


BIG = 4 * 1024 * 1024


def test_cow_create_keeps_blocks_shared_and_restores_only_the_dirty(refs_root, monkeypatch):
    monkeypatch.delenv(worktree.WORKTREE_DIR_ENV, raising=False)
    repo = make_repo(refs_root / "Game")
    (repo / "big.bin").write_bytes(os.urandom(BIG))
    (repo / "dirty.bin").write_bytes(os.urandom(BIG))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "big")
    (repo / "Binaries" / "big.dll").write_bytes(os.urandom(BIG))   # ignored
    with open(repo / "dirty.bin", "r+b") as fh:                    # uncommitted edit
        fh.write(b"edited")
    configure(repo, "clone:\n  require_cow: true\n")
    wt = worktree.create(repo, "cow")
    rec = record_of(wt.path)
    assert wt.create_mode == "cow" and rec["fallback"] == 0 and rec["errors"] == 0
    assert rec["restored"] == 1
    assert_at_head(wt.path)
    assert _shared_clusters(wt.path / "big.bin") > 0               # I14
    assert _shared_clusters(wt.path / "Binaries" / "big.dll") > 0
    assert _shared_clusters(wt.path / "dirty.bin") == 0            # restored: rewritten


@pytest.mark.parametrize("method", ["git", pytest.param("full_copy", marks=needs_engine)])
def test_a_tracked_file_the_copy_left_out_is_restored_from_head(repo, no_refs, monkeypatch, method):
    """th-a0dbf0 m-fcc4a291: since claunch-83xc9 clone() skips a tracked file
    that is a file reparse point, and the new checkout lacks it (` D`). The
    post-check puts it back from HEAD and counts it."""
    configure(repo, "clone:\n  allow_full_copy: true\n" if method == "full_copy" else "clone: {}\n")
    real = worktree.worktree_clone.clone

    def leaves_one_out(source, dest, spec, **kw):
        res = real(source, dest, spec, **kw)
        Path(dest, "b.txt").unlink()           # as a skipped reparse point would
        return res

    monkeypatch.setattr(worktree.worktree_clone, "clone", leaves_one_out)
    wt = worktree.create(repo, "missing")
    assert wt.create_mode == method
    assert (wt.path / "b.txt").read_text(encoding="utf-8").replace("\r\n", "\n") == "bee\n"
    assert_at_head(wt.path)
    rec = record_of(wt.path)
    assert rec["restored"] == 1
    assert any(w.startswith("1 tracked file(s)") and "restored to HEAD" in w for w in rec["warnings"])
