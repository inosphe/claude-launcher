import ast
import asyncio
import itertools
import json
import logging
import os
from pathlib import Path
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import artifact_cleanup_mcp as mcp
from claude_launcher.daemon import artifact_cleanup as ac, artifact_cleanup_api


@pytest.fixture
def setup(tmp_path, monkeypatch):
    root = tmp_path / "basetemp"
    root.mkdir()
    sessions = tmp_path / "sessions"
    for name in ("s1", "s10", "s1-child"):
        (sessions / name / "scratch").mkdir(parents=True)
    monkeypatch.setattr(ac.basetemp, "default_root", lambda: root)
    monkeypatch.setattr(ac.paths, "session_dir", lambda s: sessions / s)
    monkeypatch.setattr(ac.paths, "sessions_root", lambda: sessions)
    monkeypatch.setattr(ac.paths, "session_scratch_dir", lambda s: sessions / s / "scratch")
    monkeypatch.setattr(ac, "_foreign_names", lambda: set())
    registry = {s: SimpleNamespace(exited=False, sdef=SimpleNamespace(name=s, cwd=str(tmp_path)))
                for s in ("s1", "s10", "s1-child")}
    manager = SimpleNamespace(get=lambda s: registry[s], list=lambda: list(registry.values()))
    return ac.Cleanup(manager), root, sessions, registry


def completed(path):
    path.mkdir()
    (path / "payload").write_text("test data")
    (path / ac.basetemp.RUN_SUMMARY).write_text(json.dumps({
        "finished_at": "2026-10-12T00:00:00Z", "started_at": "2026-10-11T23:59:00Z",
        "exit_code": 0, "workers": 2, "counts": {"passed": 3},
    }))
    return path


def test_plan_reads_and_apply_deletes_only_owned_completed_runs(setup):
    service, root, sessions, _ = setup
    mine = completed(root / "s1c1012000000")
    others = [completed(root / n) for n in ("s10c1012000000", "s1-childc1012000000")]
    unknown = root / "s1-unfinished"
    unknown.mkdir()
    plan = service.plan("s1")
    assert mine.exists()
    assert len(plan["items"]) == 2
    result = service.apply("s1", plan["plan_id"])
    assert not mine.exists() and all(p.exists() for p in others) and unknown.exists()
    assert (result["removed"], result["cleanup_pending"]) == (1, 1)
    receipt = json.loads(Path(result["receipt"]).read_text(encoding="utf-8"))
    assert receipt["items"][0]["path"]
    removed = next(x for x in receipt["items"] if x["status"] == "removed")
    assert removed["run"]["counts"] == {"passed": 3}
    assert removed["bytes"] > 0
    with pytest.raises(ac.CleanupError):
        service.apply("s1", plan["plan_id"])


def test_a_row_apply_takes_one_item_and_keeps_the_plan_for_the_rest(setup):
    """claunch-i0vje.1: a reader deletes one candidate, not the whole set."""
    service, root, _, _ = setup
    first = completed(root / "s1c1012000000")
    second = completed(root / "s1c1012000001")
    plan = service.plan("s1")
    ready = [index for index, row in enumerate(plan["items"]) if row["status"] == "ready"]
    assert len(ready) == 2
    taken = Path(plan["items"][ready[0]]["path"])
    left = Path(plan["items"][ready[1]]["path"])
    assert {taken, left} == {first, second}

    result = service.apply("s1", plan["plan_id"], [ready[0]])
    # The counts describe this call: the row left alone is not "pending".
    assert (result["removed"], result["cleanup_pending"]) == (1, 0)
    assert not taken.exists() and left.exists()
    receipt = json.loads(Path(result["receipt"]).read_text(encoding="utf-8"))
    assert [row["status"] for row in receipt["items"]].count("removed") == 1
    assert any(row["status"] == "ready" for row in receipt["items"])

    # The same plan still serves the row it did not touch.
    again = service.apply("s1", plan["plan_id"], [ready[1]])
    assert again["removed"] == 1 and not left.exists()

    # Asking for a row that was already taken deletes nothing and is not an
    # error: the plan is what remembers it was removed.
    nothing = service.apply("s1", plan["plan_id"], [ready[0]])
    assert (nothing["removed"], nothing["cleanup_pending"]) == (0, 0)


def test_rows_must_name_positions_in_the_plan(setup):
    """An ambiguous row list deletes nothing; the plan survives it."""
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    completed(root / "s1c1012000001")
    plan = service.plan("s1")
    for rows in ([2], [-1], [0.0], ["0"], [True], [0, 0], [], "0", {"path": str(mine)}):
        with pytest.raises(ac.CleanupError):
            service.apply("s1", plan["plan_id"], rows)
    assert mine.exists()
    # A refused row list is not an apply: the plan is still there.
    taken = service.apply("s1", plan["plan_id"], [0])
    assert taken["removed"] == 1 and not mine.exists()


def test_a_whole_apply_still_spends_the_plan(setup):
    """Naming no row is the old contract: the plan is used up by the apply."""
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    plan = service.plan("s1")
    assert service.apply("s1", plan["plan_id"])["removed"] == 1 and not mine.exists()
    with pytest.raises(ac.CleanupError, match="unknown"):
        service.apply("s1", plan["plan_id"])
    with pytest.raises(ac.CleanupError, match="unknown"):
        service.apply("s1", plan["plan_id"], [0])


def test_a_row_apply_drops_a_standing_whole_plan_schedule(setup):
    """The clock replans and takes everything; a hand-picked row wins."""
    service, root, sessions, _ = setup
    mine = completed(root / "s1c1012000000")
    completed(root / "s1c1012000001")
    plan = service.plan("s1")
    service.schedule("s1", "measurement window unavailable")
    assert service.scheduled_record("s1") is not None
    assert service.apply("s1", plan["plan_id"], [0])["removed"] == 1
    assert not mine.exists()
    assert service.scheduled_record("s1") is None


def test_modified_and_foreign_artifacts_are_preserved(setup, monkeypatch):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    plan = service.plan("s1")
    (mine / "payload").write_text("changed user data")
    assert service.apply("s1", plan["plan_id"])["removed"] == 0
    monkeypatch.setattr(ac, "_foreign_names", lambda: {"s1"})
    plan = service.plan("s1")
    assert plan["items"][0]["status"] == "cleanup_pending"
    assert mine.exists()


def test_plan_cannot_be_used_by_another_session_or_after_expiry(setup, monkeypatch):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    plan = service.plan("s1")
    with pytest.raises(ac.CleanupError, match="foreign"):
        service.apply("s10", plan["plan_id"])
    monkeypatch.setattr(ac.time, "time", lambda: plan["created_at"] + 601)
    with pytest.raises(ac.CleanupError, match="expired"):
        service.apply("s1", plan["plan_id"])
    assert mine.exists()


def test_evidence_write_failure_prevents_deletion(setup, monkeypatch):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    plan = service.plan("s1")
    def fail(_):
        raise OSError("disk full")
    monkeypatch.setattr(service, "_save", fail)
    with pytest.raises(OSError, match="disk full"):
        service.apply("s1", plan["plan_id"])
    assert mine.exists()


def test_the_general_test_dir_is_listed_but_never_deleted_mid_life(setup):
    """``<root>/<session>`` ($CLAUNCH_TEST_DIR) shows in the plan, and stays.

    It carries mixed, possibly in-use artifacts (a browser profile) rather
    than one completed run, so the round-close cleanup keeps it pending;
    its lifecycle is the exit reaper's, not this tool's.
    """
    service, root, _, _ = setup
    general = root / "s1"
    (general / "browser-profile").mkdir(parents=True)
    (general / "browser-profile" / "prefs.js").write_text("x", encoding="utf-8")
    plan = service.plan("s1")
    item = next(i for i in plan["items"] if i["path"] == str(general))
    assert item["status"] == "cleanup_pending"
    assert "claunch-run.json" in item["reason"]
    result = service.apply("s1", plan["plan_id"])
    assert general.exists()
    assert all(i["status"] != "removed" for i in result["items"])


def test_deletion_failure_has_real_reason_and_saved_intent(setup, monkeypatch):
    import shutil
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    plan = service.plan("s1")
    def fail(path):
        receipt = json.loads((ac.paths.session_dir("s1") / "cleanup" / (plan["plan_id"] + ".json")).read_text(encoding="utf-8"))
        assert receipt["items"][0]["status"] == "deleting"
        raise PermissionError("denied by filesystem")
    monkeypatch.setattr(shutil, "rmtree", fail)
    result = service.apply("s1", plan["plan_id"])
    assert result["items"][0]["reason"] == "denied by filesystem"
    assert mine.exists()


def link(path, target):
    try:
        path.symlink_to(target, target_is_directory=Path(target).is_dir())
    except OSError:
        pytest.skip("symlink privilege unavailable")
    return path


def test_target_root_link_stays_pending_and_external_files_survive(setup, tmp_path):
    service, root, _, _ = setup
    outside = completed(tmp_path / "external")
    link(root / "s1c1012000000", outside)
    plan = service.plan("s1")
    assert plan["items"][0]["status"] == "cleanup_pending"
    assert "link or reparse point" in plan["items"][0]["reason"]
    assert service.apply("s1", plan["plan_id"])["removed"] == 0
    assert (outside / "payload").exists()


def test_pytest_current_links_to_siblings_are_unlinked_and_tree_removed(setup):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    sibling = mine / "test_a0"
    sibling.mkdir()
    (sibling / "data").write_text("x" * 100)
    link(mine / "test_acurrent", sibling)  # absolute, as pytest makes it
    plan = service.plan("s1")
    item = plan["items"][0]
    assert item["status"] == "ready", item
    # The link adds no file and no bytes: the sibling is counted once.
    assert item["files"] == 3
    assert item["bytes"] == sum(f.stat().st_size for f in mine.rglob("*")
                                if f.is_file() and not f.is_symlink())
    result = service.apply("s1", plan["plan_id"])
    assert result["removed"] == 1 and not mine.exists()


def test_links_out_of_the_tree_are_unlinked_and_their_targets_kept(setup, tmp_path, monkeypatch):
    service, root, _, _ = setup
    outside = completed(tmp_path / "external")
    (outside / "big").write_bytes(b"0" * 4096)
    mine = completed(root / "s1c1012000000")
    link(mine / "dirlink", outside)
    link(mine / "filelink", outside / "big")
    item = service.plan("s1")["items"][0]
    assert item["status"] == "ready", item
    assert item["files"] == 2 and item["bytes"] < 4096
    removed = []
    real = ac._unlink_links
    def spy(path):
        real(path)
        removed.append(sorted(p.name for p in path.iterdir()))
    monkeypatch.setattr(ac, "_unlink_links", spy)
    result = service.apply("s1", service.plan("s1")["plan_id"])
    assert result["removed"] == 1 and not mine.exists()
    # Links were gone before rmtree ran; the targets are untouched.
    assert removed == [[ac.basetemp.RUN_SUMMARY, "payload"]]
    assert (outside / "payload").exists() and (outside / "big").stat().st_size == 4096


def test_link_retargeted_after_plan_is_a_change(setup, tmp_path):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    (mine / "a").mkdir()
    (mine / "b").mkdir()
    current = link(mine / "current", mine / "a")
    plan = service.plan("s1")
    assert plan["items"][0]["status"] == "ready"
    current.unlink()
    current.symlink_to(mine / "b", target_is_directory=True)
    result = service.apply("s1", plan["plan_id"])
    assert result["removed"] == 0
    assert result["items"][0]["reason"] == "artifact changed since plan"
    assert (mine / "current").is_symlink()


def test_linked_run_receipt_is_not_completion_evidence(setup, tmp_path):
    service, root, _, _ = setup
    donor = completed(tmp_path / "donor")
    mine = root / "s1c1012000000"
    mine.mkdir()
    link(mine / ac.basetemp.RUN_SUMMARY, donor / ac.basetemp.RUN_SUMMARY)
    item = service.plan("s1")["items"][0]
    assert item["status"] == "cleanup_pending"
    assert item["reason"] == "test run receipt is not a regular file"


def test_scratch_unknown_browser_is_preserved_and_gone_gitdir_is_removed(setup):
    service, root, sessions, _ = setup
    scratch = sessions / "s1" / "scratch"
    (scratch / "browser").mkdir()
    mine = completed(root / "s1c1012000000")
    nested = mine / "nested"
    nested.mkdir()
    # "elsewhere" resolves next to the file and does not exist: the gitdir is
    # gone, so this is no longer anyone's worktree (claunch-f9ene.1.1 DECISION).
    (nested / ".git").write_text("gitdir: elsewhere")
    result = service.apply("s1", service.plan("s1")["plan_id"])
    assert result["removed"] == 1 and result["cleanup_pending"] == 1
    assert (scratch / "browser").exists() and not mine.exists()


def nested_gitfile(mine, gitdir):
    nested = mine / "nested"
    nested.mkdir()
    (nested / ".git").write_text(f"gitdir: {gitdir}\n")
    return nested


def test_nested_gitfile_pointing_at_an_existing_gitdir_outside_is_preserved(setup, tmp_path):
    service, root, _, _ = setup
    outside = tmp_path / "other-repo" / ".git" / "worktrees" / "nested"
    outside.mkdir(parents=True)
    mine = completed(root / "s1c1012000000")
    nested_gitfile(mine, outside)
    result = service.apply("s1", service.plan("s1")["plan_id"])
    assert result["removed"] == 0 and mine.exists() and outside.exists()
    assert result["items"][0]["reason"].startswith("nested linked worktree:")


def test_nested_gitdir_reaching_outside_through_a_link_in_the_tree_is_preserved(setup, tmp_path):
    service, root, _, _ = setup
    outside = tmp_path / "other-repo"
    (outside / "gitdir").mkdir(parents=True)
    mine = completed(root / "s1c1012000000")
    link(mine / "escape", outside)
    # Textually inside the tree; really the existing gitdir of another repo.
    nested_gitfile(mine, "../escape/gitdir")
    result = service.apply("s1", service.plan("s1")["plan_id"])
    assert result["removed"] == 0 and mine.exists()
    assert "nested linked worktree" in result["items"][0]["reason"]
    assert (outside / "gitdir").exists()


@pytest.mark.parametrize("content", [b"", b"not a gitfile", b"gitdir: ", b"gitdir: \xff\xfe",
                                     b"gitdir: gone\nsecond line\n"])
def test_nested_gitfile_that_names_no_gitdir_is_preserved(setup, content):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    (mine / "nested").mkdir()
    broken = mine / "nested" / ".git"
    broken.write_bytes(content)
    try:
        result = service.apply("s1", service.plan("s1")["plan_id"])
        assert result["removed"] == 0 and mine.exists()
    finally:
        # Left behind, this file keeps the whole basetemp cleanup_pending.
        broken.unlink(missing_ok=True)


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permissions")
def test_gitdir_that_cannot_be_looked_at_is_not_taken_for_gone(setup, tmp_path):
    service, root, _, _ = setup
    sealed = tmp_path / "sealed"
    (sealed / "gitdir").mkdir(parents=True)
    mine = completed(root / "s1c1012000000")
    nested_gitfile(mine, sealed / "gitdir")
    sealed.chmod(0)
    try:
        result = service.apply("s1", service.plan("s1")["plan_id"])
    finally:
        sealed.chmod(0o755)
    assert result["removed"] == 0 and mine.exists()
    assert "nested linked worktree" in result["items"][0]["reason"]


def test_worktree_fixtures_whose_gitdir_is_in_the_same_tree_are_removed(setup):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    repo = mine / "test_registered_preview0" / "repo"
    repo.mkdir(parents=True)
    git(repo, "init")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.test",
        "commit", "--allow-empty", "-m", "init")
    git(repo, "worktree", "add", "--detach", str(mine / "test_registered_preview0" / "wt"))
    assert (mine / "test_registered_preview0" / "wt" / ".git").is_file()
    if os.name == "nt":
        # git writes loose objects read-only; apply() records that as pending and
        # never changes permissions, so the fixture is made removable up front.
        for walked, _, names in os.walk(repo / ".git"):
            for name in names:
                os.chmod(os.path.join(walked, name), 0o666)
    plan = service.plan("s1")
    assert plan["items"][0]["status"] == "ready", plan["items"][0]
    result = service.apply("s1", plan["plan_id"])
    assert result["removed"] == 1 and not mine.exists()


def test_gitdir_rewritten_after_plan_is_a_change_even_with_size_and_mtime_kept(setup, tmp_path):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    gitfile = nested_gitfile(mine, "gone-a") / ".git"
    before = gitfile.stat()
    plan = service.plan("s1")
    assert plan["items"][0]["status"] == "ready"
    gitfile.write_text("gitdir: gone-b\n")
    os.utime(gitfile, ns=(before.st_atime_ns, before.st_mtime_ns))
    result = service.apply("s1", plan["plan_id"])
    assert result["removed"] == 0 and mine.exists()
    assert result["items"][0]["reason"] == "artifact changed since plan"


def test_gitdir_that_appears_outside_after_plan_is_preserved(setup, tmp_path):
    service, root, _, _ = setup
    outside = tmp_path / "late"
    mine = completed(root / "s1c1012000000")
    nested_gitfile(mine, outside)
    plan = service.plan("s1")
    assert plan["items"][0]["status"] == "ready"
    outside.mkdir()
    result = service.apply("s1", plan["plan_id"])
    assert result["removed"] == 0 and mine.exists()
    assert "nested linked worktree" in result["items"][0]["reason"]


@pytest.mark.skipif(os.name != "nt", reason="Windows junction")
def test_windows_junction_is_preserved_without_traversing_it(setup, tmp_path):
    service, root, _, _ = setup
    external = completed(tmp_path / "external")
    target = root / "s1c1012000000"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(target), str(external)],
                   capture_output=True, check=True)
    result = service.apply("s1", service.plan("s1")["plan_id"])
    assert result["removed"] == 0
    assert "reparse" in result["items"][0]["reason"]
    assert (external / "payload").exists()


def test_active_session_occupancy_and_late_foreign_owner_prevent_cleanup(setup, monkeypatch):
    service, root, _, registry = setup
    mine = completed(root / "s1c1012000000")
    plan = service.plan("s1")
    registry["s10"].sdef.cwd = str(mine)
    result = service.apply("s1", plan["plan_id"])
    assert result["removed"] == 0 and "session uses" in result["items"][0]["reason"]
    registry["s10"].sdef.cwd = str(root.parent)
    plan = service.plan("s1")
    monkeypatch.setattr(ac, "_foreign_names", lambda: {"s1"})
    assert service.apply("s1", plan["plan_id"])["removed"] == 0
    assert mine.exists()


def test_foreign_registry_read_errors_are_not_treated_as_empty(tmp_path, monkeypatch):
    base = tmp_path / "home"
    foreign = base / "daemons" / "other"
    foreign.mkdir(parents=True)
    monkeypatch.setattr(ac.paths, "base_home", lambda: base)
    monkeypatch.setattr(ac.paths, "daemon_dir", lambda: base / "daemon")
    registry = foreign / "sessions.json"
    registry.write_text(json.dumps([{"def": {"name": "s1"}, "was_running": False}]))
    assert ac._foreign_names() == {"s1"}
    registry.write_text("not json")
    with pytest.raises(ValueError):
        ac._foreign_names()


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_registered_preview_removal_preserves_ref_and_dirty_worktree(setup, tmp_path):
    service, _, sessions, registry = setup
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "--allow-empty", "-m", "init")
    registry["s1"].sdef.cwd = str(repo)
    clean = sessions / "s1" / "scratch" / "s1-preview-clean"
    dirty = sessions / "s1" / "scratch" / "s1-preview-dirty"
    for path in (clean, dirty):
        git(repo, "worktree", "add", "--detach", str(path))
    git(repo, "update-ref", "refs/claunch/preview/test", "HEAD")
    (dirty / "user.txt").write_text("keep me")
    result = service.apply("s1", service.plan("s1")["plan_id"])
    assert result["removed"] == 1 and not clean.exists()
    assert (dirty / "user.txt").read_text() == "keep me"
    git(repo, "show-ref", "--verify", "refs/claunch/preview/test")


def test_preview_worktree_keeps_rejecting_nested_gitfiles(setup, tmp_path):
    service, _, sessions, registry = setup
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "--allow-empty", "-m", "init")
    registry["s1"].sdef.cwd = str(repo)
    preview = sessions / "s1" / "scratch" / "s1-preview-nested"
    git(repo, "worktree", "add", "--detach", str(preview))
    git(repo, "update-ref", "refs/claunch/preview/test", "HEAD")
    nested_gitfile(preview, "gone")  # would pass the basetemp rule
    result = service.apply("s1", service.plan("s1")["plan_id"])
    assert result["removed"] == 0 and preview.exists()
    assert result["items"][0]["reason"] == f"nested linked worktree: {preview / 'nested'}"


@pytest.mark.parametrize("reference", ["absent", "removed_after_plan", "preserved"])
def test_detached_preview_requires_persistent_reachability(setup, tmp_path, reference):
    service, _, sessions, registry = setup
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    commit = ("-c", "user.name=Test", "-c", "user.email=test@example.test",
              "commit", "--allow-empty", "-m")
    git(repo, *commit, "base")
    registry["s1"].sdef.cwd = str(repo)
    preview = sessions / "s1" / "scratch" / "s1-preview-unique"
    git(repo, "worktree", "add", "--detach", str(preview))
    git(preview, *commit, "detached-only")
    head = ac._git(preview, "rev-parse", "HEAD").strip()
    ref = "refs/claunch/preview/unique"
    if reference != "absent":
        git(repo, "update-ref", ref, head)
    plan = service.plan("s1")
    if reference == "absent":
        assert plan["items"][0]["status"] == "cleanup_pending"
    else:
        assert plan["items"][0]["preserving_refs"] == [ref]
    if reference == "removed_after_plan":
        git(repo, "update-ref", "-d", ref)
    result = service.apply("s1", plan["plan_id"])
    if reference == "preserved":
        assert result["removed"] == 1 and not preview.exists()
        assert ac._git(repo, "rev-parse", ref).strip() == head
    else:
        assert result["removed"] == 0 and preview.exists()
        assert "no preserving persistent ref" in result["items"][0]["reason"]


def test_mcp_binds_session_and_rejects_paths(monkeypatch):
    calls = []
    client = SimpleNamespace(post=lambda *a, **kw: calls.append((a, kw)) or {})
    monkeypatch.setattr(mcp.daemon_client, "connect_with_diagnosis", lambda: (client, ""))
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    mcp.call_tool("artifact_cleanup", {})
    mcp.call_tool("artifact_cleanup", {"plan_id": "token"})
    assert calls[1][0][1] == {"session": "s1", "plan_id": "token"}
    for args in ({"path": "C:/"}, {"session": "s2"}, {"plan_id": []}):
        with pytest.raises(mcp.CleanupMcpError):
            mcp.call_tool("artifact_cleanup", args)
    monkeypatch.delenv("CLAUNCH_SESSION")
    with pytest.raises(mcp.CleanupMcpError):
        mcp.call_tool("artifact_cleanup", {})


def _plan_with_selection(n):
    return {"plan_id": "t", "session": "s1", "items": [
        {"path": "/b/s1-a", "status": "ready", "bytes": 10, "files": 2, "kind": "test",
         "run": {"tree": "abc", "selection": [f"tests/test_{i}.py" for i in range(n)], "seconds": 9}},
        {"path": "/b/s1-b", "status": "cleanup_pending", "reason": "unknown"}]}


def test_mcp_names_long_run_lists_by_length_and_full_restores_them(monkeypatch):
    plan = _plan_with_selection(300)
    calls = []
    client = SimpleNamespace(post=lambda *a, **kw: calls.append((a, kw)) or plan)
    monkeypatch.setattr(mcp.daemon_client, "connect_with_diagnosis", lambda: (client, ""))
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    brief = mcp.call_tool("artifact_cleanup", {})
    run = brief["items"][0]["run"]
    assert run == {"tree": "abc", "selection_count": 300, "seconds": 9}
    assert brief["items"][0]["path"] == "/b/s1-a" and brief["items"][1] == plan["items"][1]
    assert mcp.call_tool("artifact_cleanup", {"full": True}) == plan
    # full is the reader's view only: the daemon is asked for the same thing
    assert calls[0][0][1] == calls[1][0][1] == {"session": "s1"}
    mcp.call_tool("artifact_cleanup", {"plan_id": "t", "full": True})
    assert calls[2][0][1] == {"session": "s1", "plan_id": "t"}


def test_mcp_keeps_short_run_lists_and_answers_without_items(monkeypatch):
    short = _plan_with_selection(mcp.LIST_BRIEF)
    answers = iter([short, {"status": "scheduled", "reason": "busy"}])
    client = SimpleNamespace(post=lambda *a, **kw: next(answers))
    monkeypatch.setattr(mcp.daemon_client, "connect_with_diagnosis", lambda: (client, ""))
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    assert mcp.call_tool("artifact_cleanup", {}) == short
    assert mcp.call_tool("artifact_cleanup", {"plan_id": "t"}) == {"status": "scheduled", "reason": "busy"}


def test_api_holds_exclusive_window_and_reports_busy(setup, monkeypatch):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    class Window:
        busy = True
        held = False
        async def acquire(self, cls, **kwargs):
            assert cls == "sweep" and kwargs["wait"] == 0 and kwargs["session"] is None
            if self.busy:
                return {"granted": False, "reason": "test running"}
            self.held = True
            return {"granted": True, "grant_id": "cleanup"}
        def release(self, token):
            assert self.held and token == "cleanup"
            self.held = False
    window = Window()
    original = ac.Cleanup.apply
    def checked_apply(self, *args):
        assert window.held
        return original(self, *args)
    monkeypatch.setattr(ac.Cleanup, "apply", checked_apply)
    async def scenario():
        app = web.Application()
        app["manager"], app["window"] = service.manager, window
        artifact_cleanup_api.install(app)
        async with TestClient(TestServer(app)) as client:
            async def post(body):
                return await client.post("/api/artifact-cleanup", json=body)
            assert (await post({"session": "s1", "path": "C:/"})).status == 400
            assert (await post([])).status == 400
            plan = await (await post({"session": "s1"})).json()
            request = {"session": "s1", "plan_id": plan["plan_id"]}
            result = await (await post(request)).json()
            # A refusal is now kept as a schedule, not dropped: no later turn
            # exists for the caller to retry from (claunch-q4cqy.2).
            assert result["status"] == "scheduled" and mine.exists()
            assert result["reason"] == "test running"
            assert service._schedule_record("s1")["last_reason"] == "test running"
            window.busy = False
            result = await (await post(request)).json()
            assert result["removed"] == 1 and not window.held
            # The schedule served its purpose; a later pass finds nothing to do.
            assert service.run_scheduled("s1")["status"] == "none"
    asyncio.run(scenario())


def test_api_takes_row_positions_and_still_refuses_paths(setup):
    """``rows`` names plan positions; a busy window is refused, not scheduled.

    A schedule replans and applies the whole plan when the window frees, which
    would delete the rows the reader left alone -- so a row apply never takes
    that road.
    """
    service, root, _, _ = setup
    first = completed(root / "s1c1012000000")
    second = completed(root / "s1c1012000001")
    class Window:
        busy = False
        async def acquire(self, cls, **kwargs):
            if self.busy:
                return {"granted": False, "reason": "test running"}
            return {"granted": True, "grant_id": "cleanup"}
        def release(self, token):
            assert token == "cleanup"
    window = Window()
    async def scenario():
        app = web.Application()
        app["manager"], app["window"] = service.manager, window
        artifact_cleanup_api.install(app)
        async with TestClient(TestServer(app)) as client:
            async def post(body):
                return await client.post("/api/artifact-cleanup", json=body)
            assert (await post({"session": "s1", "path": "C:/"})).status == 400
            assert (await post({"session": "s1", "rows": [0]})).status == 400
            plan = await (await post({"session": "s1"})).json()
            bad = await post({"session": "s1", "plan_id": plan["plan_id"], "rows": "0"})
            assert bad.status == 400
            window.busy = True
            busy = await (await post({"session": "s1", "plan_id": plan["plan_id"],
                                      "rows": [0]})).json()
            assert busy["status"] == "cleanup_pending"
            assert busy["reason"] == "test running"
            assert service.scheduled_record("s1") is None
            assert first.exists() and second.exists()
            window.busy = False
            result = await (await post({"session": "s1", "plan_id": plan["plan_id"],
                                        "rows": [0]})).json()
            assert (result["removed"], result["cleanup_pending"]) == (1, 0)
            assert not first.exists() and second.exists()
            # The answer is the plan itself, so the page can redraw the rest.
            assert [row["status"] for row in result["items"]][1] == "ready"
    asyncio.run(scenario())


def test_scratch_artifacts_are_listed_whatever_their_name(setup, tmp_path):
    # claunch-30rkn: preview-r2 and bt-preview matched no name rule, so the
    # plan came back empty while 400MB of them sat in the session's scratch.
    service, _, sessions, registry = setup
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "--allow-empty", "-m", "init")
    git(repo, "update-ref", "refs/claunch/preview/test", "HEAD")
    registry["s1"].sdef.cwd = str(repo)
    scratch = sessions / "s1" / "scratch"
    preview = scratch / "preview-r2"
    git(repo, "worktree", "add", "--detach", str(preview))
    (scratch / "bt-preview" / "popen-gw0").mkdir(parents=True)
    completed(scratch / "runs-1")
    (scratch / "notes").mkdir()
    (scratch / "report.md").write_text("kept")
    link(scratch / "linked", preview)
    plan = service.plan("s1")
    rows = {Path(row["path"]).name: row for row in plan["items"]}
    assert set(rows) == {"preview-r2", "bt-preview", "runs-1"}
    assert rows["preview-r2"]["status"] == "ready" and rows["runs-1"]["status"] == "ready"
    assert rows["bt-preview"]["status"] == "cleanup_pending"
    assert ac.basetemp.RUN_SUMMARY in rows["bt-preview"]["reason"]
    result = service.apply("s1", plan["plan_id"])
    assert result["removed"] == 2 and not preview.exists()
    assert (scratch / "bt-preview").exists() and (scratch / "notes").exists()
    git(repo, "show-ref", "--verify", "refs/claunch/preview/test")


def test_scratch_without_a_repository_keeps_the_name_rule(setup):
    service, _, sessions, _ = setup
    scratch = sessions / "s1" / "scratch"
    (scratch / "preview-r3").mkdir()
    assert service.plan("s1")["items"] == []


def test_plan_over_its_time_budget_keeps_the_rest_unmeasured(setup):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    plan = service.plan("s1", budget=-1)
    assert plan["items"][0]["status"] == "cleanup_pending"
    assert "time budget" in plan["items"][0]["reason"]
    assert service.apply("s1", plan["plan_id"])["removed"] == 0 and mine.exists()


def test_fingerprint_names_entries_as_relative_paths(setup, tmp_path, monkeypatch):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    (mine / "a" / "b").mkdir(parents=True)
    (mine / "a" / "b" / "f").write_text("x")
    link(mine / "a" / "link", tmp_path)
    nested_gitfile(mine / "a", "gone")
    fed = []
    real = ac.hashlib.sha256
    class Recorder:
        def __init__(self):
            self.inner = real()
        def update(self, data):
            fed.append(data.decode())
            self.inner.update(data)
        def hexdigest(self):
            return self.inner.hexdigest()
    monkeypatch.setattr(ac.hashlib, "sha256", Recorder)
    ac._snapshot(mine)
    # String slicing replaced Path.relative_to (claunch-30rkn); the names fed
    # to the fingerprint must be the ones relative_to would have produced.
    expected = []
    for walked, dirs, names in os.walk(mine):
        dirs[:] = [d for d in dirs if not (Path(walked) / d).is_symlink()]
        expected += [str((Path(walked) / n).relative_to(mine)) for n in dirs + names]
    expected += [str((mine / "a" / "link").relative_to(mine))]
    # Parts hash their entries separately and the snapshot joins the part
    # digests and the root's stat; only the entry tuples name a path.
    entries = [ast.literal_eval(line) for line in fed if line.startswith("(")]
    named = {entry[0] for entry in entries if isinstance(entry[0], str)}
    assert named == set(expected)


def test_api_plans_once_per_session_and_never_across_sessions(setup, monkeypatch):
    import threading
    service, _, _, _ = setup
    release = threading.Event()
    walking = threading.Event()
    walks = []
    original = ac.Cleanup.plan
    def slow_plan(self, session, *args):
        walks.append(session)
        if session == "s1":
            walking.set()
            assert release.wait(10)
        return original(self, session, *args)
    monkeypatch.setattr(ac.Cleanup, "plan", slow_plan)
    async def scenario():
        # The retry has to be *inside* the route's single-flight window before
        # the first plan is released; scheduling the client task is not that
        # (claunch-1kyme.1). The watcher reads each body, so the route's own
        # ``request.json()`` is answered from the cache and its lookup runs
        # without yielding between the count and the planning dict. Reading
        # only the first arrival left a hole: with the loop slow to deliver
        # the retry, the first plan was already gone from ``planning`` when
        # the retry arrived, so it started a second walk -- 4 of 30 idle runs
        # failed on different plan ids.
        s1_arrivals = 0
        both_inside = asyncio.Event()
        @web.middleware
        async def watch(request, handler):
            nonlocal s1_arrivals
            body = await request.json()
            if isinstance(body, dict) and body.get("session") == "s1":
                s1_arrivals += 1
                if s1_arrivals == 2:
                    both_inside.set()
            return await handler(request)
        app = web.Application(middlewares=[watch])
        app["manager"], app["window"] = service.manager, None
        artifact_cleanup_api.install(app)
        async with TestClient(TestServer(app)) as client:
            async def post(session):
                return await (await client.post("/api/artifact-cleanup", json={"session": session})).json()
            first = asyncio.ensure_future(post("s1"))
            # The retry is only a retry while s1's walk is running.
            await asyncio.wait_for(_until(walking), 5)
            retry = asyncio.ensure_future(post("s1"))
            await asyncio.wait_for(both_inside.wait(), 5)
            # s1's walk is stuck; s10's plan is answered regardless.
            other = await asyncio.wait_for(post("s10"), 5)
            assert other["session"] == "s10"
            assert not first.done() and not retry.done()
            release.set()
            a, b = await asyncio.wait_for(asyncio.gather(first, retry), 5)
            assert a["plan_id"] == b["plan_id"]
            assert (await client.post("/api/artifact-cleanup", json={"session": []})).status == 400
    asyncio.run(scenario())
    assert sorted(walks) == ["s1", "s10"]


async def _until(event):
    """Wait for a threading.Event from inside the test's loop."""
    while not event.is_set():
        await asyncio.sleep(0.01)


# ---- scheduled applies (claunch-q4cqy.2) -----------------------------------
#
# An apply refused because the measurement window is busy used to end there: the
# caller's turn was over and auto-release has no later turn. Four sessions in one
# evening left ~1.15 GB that way. The daemon now keeps the request and replans it
# when the window frees up.


def test_a_busy_window_schedules_instead_of_ending(setup, monkeypatch):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")

    class Window:
        busy = True
        async def acquire(self, cls, **kwargs):
            assert cls == "sweep" and kwargs["wait"] == 0
            if self.busy:
                return {"granted": False, "reason": "the window is held by targeted:s9"}
            return {"granted": True, "grant_id": "cleanup"}
        def release(self, token):
            assert token == "cleanup"

    window = Window()

    async def scenario():
        app = web.Application()
        app["manager"], app["window"] = service.manager, window
        artifact_cleanup_api.install(app)
        async with TestClient(TestServer(app)) as client:
            plan = await (await client.post("/api/artifact-cleanup", json={"session": "s1"})).json()
            body = {"session": "s1", "plan_id": plan["plan_id"]}
            result = await (await client.post("/api/artifact-cleanup", json=body)).json()
            assert result["status"] == "scheduled"
            assert "the window is held" in result["reason"]
            assert result["already"] is False  # this call started the clock
            # The plan did not run; the tree is untouched.
            assert mine.exists()
            # The daemon's later pass finds the request and deletes with a free window.
            window.busy = False
            ran = service.run_scheduled("s1")
            assert ran["status"] == "ran" and ran["removed"] == 1
            assert not mine.exists()
            assert service.scheduled() == []

    asyncio.run(scenario())


def test_scheduling_twice_keeps_the_first_clock_and_attempt_count(setup, monkeypatch):
    service, _, _, _ = setup
    monkeypatch.setattr(ac, "SCHEDULE_TTL", 3600.0)
    first = service.schedule("s1", "busy")
    monkeypatch.setattr(ac.Cleanup, "plan", lambda self, session, **kw: (_ for _ in ()).throw(
        ac.CleanupError("still busy")))
    assert service.run_scheduled("s1")["status"] == "cleanup_pending"
    second = service.schedule("s1", "busy again")
    assert second["created_at"] == first["created_at"]
    assert second["expires_at"] == first["expires_at"]
    assert second["attempts"] == 1 and second["last_reason"] == "busy again"


def test_a_schedule_gives_up_at_its_attempt_bound(setup, monkeypatch):
    service, _, _, _ = setup
    monkeypatch.setattr(ac, "SCHEDULE_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(ac.Cleanup, "plan", lambda self, session, **kw: (_ for _ in ()).throw(
        ac.CleanupError("still busy")))
    service.schedule("s1", "busy")
    assert service.run_scheduled("s1")["status"] == "cleanup_pending"
    assert service.run_scheduled("s1")["status"] == "cleanup_pending"
    result = service.run_scheduled("s1")
    assert result["status"] == "expired" and result["attempts"] == 2
    assert service._schedule_record("s1") is None


def test_a_schedule_for_an_ended_session_is_abandoned(setup):
    service, root, _, registry = setup
    service.schedule("s1", "busy")
    registry["s1"].exited = True
    result = service.run_scheduled("s1")
    assert result["status"] == "abandoned"
    assert service._schedule_record("s1") is None
    assert service.scheduled() == []


def test_scheduled_lists_live_sessions_only(setup):
    service, _, _, registry = setup
    service.schedule("s1", "busy")
    service.schedule("s10", "busy")
    registry["s10"].exited = True
    assert service.scheduled() == ["s1"]


def test_the_clock_runs_a_due_schedule_when_the_window_frees(setup):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")

    class Window:
        def __init__(self):
            self.held = False
        async def acquire(self, cls, **kwargs):
            if self.held:
                return {"granted": False, "reason": "busy"}
            self.held = True
            return {"granted": True, "grant_id": "clock"}
        def release(self, token):
            assert self.held and token == "clock"
            self.held = False

    window = Window()
    service.schedule("s1", "the window is held by targeted:s9")

    async def scenario():
        app = {"window": window}
        task = asyncio.ensure_future(
            artifact_cleanup_api.scheduled_clock(app, service, interval=0.01))
        try:
            # The pass runs in a worker thread: wait for the schedule to be
            # dropped, not just for the directory to disappear.
            for _ in range(500):
                if not mine.exists() and service.scheduled() == []:
                    break
                await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not mine.exists() and not window.held
        assert service.scheduled() == []

    asyncio.run(scenario())


def test_re_scheduling_after_expiry_starts_a_fresh_clock(setup, monkeypatch):
    # claunch-q4cqy.2 review, finding 1: inheriting an expired record's
    # expires_at answered "scheduled" for a request the daemon would drop on
    # its next pass, so nothing ever ran.
    service, _, _, _ = setup
    monkeypatch.setattr(ac, "SCHEDULE_TTL", 3600.0)
    first = service.schedule("s1", "busy")
    stale = service._schedule_record("s1")
    stale["expires_at"] = time.time() - 1
    stale["attempts"] = 3
    service._write_schedule(stale)
    again = service.schedule("s1", "busy again")
    assert again["expires_at"] > time.time()
    assert again["expires_at"] != first["expires_at"]
    assert again["attempts"] == 0
    assert service.scheduled() == ["s1"]
    assert service.run_scheduled("s1")["status"] == "ran"


def test_scheduled_drops_an_expired_record(setup):
    # Finding 2: nothing else walks the cleanup folder, so an expired record
    # stayed on disk forever.
    service, _, _, _ = setup
    service.schedule("s1", "busy")
    stale = service._schedule_record("s1")
    stale["expires_at"] = time.time() - 1
    service._write_schedule(stale)
    assert service.scheduled() == []
    assert service._schedule_record("s1") is None
    assert not service._schedule_file("s1").exists()


def test_scheduled_drops_an_expired_record_of_an_ended_session(setup):
    # claunch-trh9f.18.1: the pass read only the manager's live sessions, so an
    # expired record of a session that ended first was never reached -- and
    # nothing else walks the cleanup folder, so it outlived the session.
    service, _, _, registry = setup
    service.schedule("s1", "busy")
    stale = service._schedule_record("s1")
    stale["expires_at"] = time.time() - 1
    service._write_schedule(stale)
    registry["s1"].exited = True
    assert service.scheduled() == []
    assert not service._schedule_file("s1").exists()


def test_scheduled_drops_an_expired_record_of_a_held_session(setup):
    service, _, _, registry = setup
    service.schedule("s1", "busy")
    stale = service._schedule_record("s1")
    stale["expires_at"] = time.time() - 1
    service._write_schedule(stale)
    registry["s1"].held_at = time.time()
    assert service.scheduled() == []
    assert not service._schedule_file("s1").exists()


def test_scheduled_drops_an_expired_record_of_a_session_the_manager_forgot(setup):
    # A removed session is not in manager.list() at all, so no loop over that
    # list could ever drop the record it left behind.
    service, _, _, registry = setup
    service.schedule("s1", "busy")
    stale = service._schedule_record("s1")
    stale["expires_at"] = time.time() - 1
    service._write_schedule(stale)
    registry.pop("s1")
    assert service.scheduled() == []
    assert not service._schedule_file("s1").exists()


def test_scheduled_keeps_a_valid_record_of_an_ended_session(setup):
    # The deletion is bounded by expiry alone: a record that has not expired
    # belongs to a request the exit funnel may still run, so it stays.
    service, _, _, registry = setup
    service.schedule("s1", "busy")
    registry["s1"].exited = True
    assert service.scheduled() == []
    assert service._schedule_record("s1") is not None
    assert service._schedule_file("s1").exists()


def test_scheduled_leaves_a_record_that_names_another_session(setup):
    # The walk finds a directory and reads the record through the session name
    # it came from, so a file whose own session key disagrees is not that
    # session's record and is left for whoever it belongs to.
    service, _, sessions, _ = setup
    folder = sessions / "s2" / "cleanup"
    folder.mkdir(parents=True)
    (folder / ac.SCHEDULE_NAME).write_text(json.dumps({
        "session": "s3", "created_at": 0, "expires_at": time.time() - 1,
        "attempts": 0, "last_reason": "busy",
    }), encoding="utf-8")
    assert service.scheduled() == []
    assert (folder / ac.SCHEDULE_NAME).exists()


def test_scheduled_skips_a_record_whose_expiry_cannot_be_read(setup):
    # claunch-tnmbk: the sweep read expires_at with float() inside the pass, so
    # one hand-edited value ("soon") raised ValueError out of scheduled() and
    # scheduled_clock's catch skipped that whole minute -- for every session,
    # again on the next one, with no self-healing. The unreadable record is
    # treated as not expired (dropping it on a value nobody can read would be a
    # guess) and the pass goes on.
    service, _, _, registry = setup
    service.schedule("s1", "busy")
    corrupt = service._schedule_record("s1")
    corrupt["expires_at"] = "soon"
    service._write_schedule(corrupt)

    service.schedule("s10", "busy")
    stale = service._schedule_record("s10")
    stale["expires_at"] = time.time() - 1
    service._write_schedule(stale)

    service.schedule("s1-child", "busy")
    ended = service._schedule_record("s1-child")
    ended["expires_at"] = "whenever"
    service._write_schedule(ended)
    registry["s1-child"].exited = True

    # "s1" sorts first, so the sweep reached "s10" only by surviving it.
    assert service.scheduled() == ["s1"]
    assert service._schedule_file("s1").exists()
    assert not service._schedule_file("s10").exists()
    assert service._schedule_file("s1-child").exists()


def _messages(caplog):
    return [record.getMessage() for record in caplog.records]


def _unreadable_schedule(service, session, value="soon"):
    """Rewrite ``session``'s record with an ``expires_at`` nobody can read."""
    record = service._schedule_record(session)
    record["expires_at"] = value
    service._write_schedule(record)
    return record


def test_a_sweep_names_an_unreadable_expiry_once_per_record(setup, caplog):
    # claunch-tnmbk.2: every 60-second pass logged the same INFO line for the
    # same record, and an ended or held session's record is neither run nor
    # dropped -- so the line accumulated until a person fixed the value. Plan A
    # keeps one line per record (it names the record, the only pointer left
    # once repeats stop) and suppresses the rest.
    service, _, _, _ = setup
    service.schedule("s1", "busy")
    _unreadable_schedule(service, "s1")

    with caplog.at_level(logging.INFO, logger=ac.__name__):
        service.scheduled()
        service.scheduled()

    first = [m for m in _messages(caplog) if "has an unreadable expires_at" in m]
    assert len(first) == 1
    assert "schedule for s1" in first[0] and "'soon'" in first[0]


def test_other_records_and_a_run_still_write_their_lines(setup, caplog):
    # Suppression is per record, not a mute on the subject: a second record
    # with a different unreadable value keeps its own line, and
    # ``run_scheduled``'s "running it now" is a different event (a run, not a
    # swept pass) that must not be swallowed by the sweep's mark.
    service, _, _, _ = setup
    for name, value in (("s1", "soon"), ("s10", "whenever")):
        service.schedule(name, "busy")
        _unreadable_schedule(service, name, value)

    with caplog.at_level(logging.INFO, logger=ac.__name__):
        service.scheduled()
        service.scheduled()
        service.run_scheduled("s1")

    messages = _messages(caplog)
    assert len([m for m in messages
                if "has an unreadable expires_at ('soon') -- left alone" in m]) == 1
    assert len([m for m in messages
                if "has an unreadable expires_at ('whenever') -- left alone" in m]) == 1
    assert len([m for m in messages if "-- running it now" in m]) == 1


def test_the_unreadable_record_is_kept_and_still_listed(setup, caplog):
    # The record is the evidence of a request nobody could read; suppressing
    # its log line must not drop it. It stays on disk and in the list a live
    # session's cleanup answers with.
    service, _, _, _ = setup
    service.schedule("s1", "busy")
    _unreadable_schedule(service, "s1")

    with caplog.at_level(logging.INFO, logger=ac.__name__):
        assert service.scheduled() == ["s1"]
        assert service.scheduled() == ["s1"]

    assert service._schedule_record("s1")["expires_at"] == "soon"
    assert service._schedule_file("s1").exists()


def test_a_record_that_becomes_readable_is_reported_at_once(setup, caplog):
    # A state change is not held for the 30-minute window: the moment the
    # value can be read again, one line says so and carries how many repeats
    # the record suppressed while it was broken.
    service, _, _, _ = setup
    service.schedule("s1", "busy")
    _unreadable_schedule(service, "s1")
    service._drop_expired(time.time())
    service._drop_expired(time.time())
    fixed = service._schedule_record("s1")
    fixed["expires_at"] = time.time() + 3600
    service._write_schedule(fixed)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ac.__name__):
        service._drop_expired(time.time())

    messages = _messages(caplog)
    assert any("schedule for s1 now has a readable expires_at" in m for m in messages)
    assert not any("is gone" in m for m in messages)
    assert any("1 repeated line(s) were suppressed" in m for m in messages)


def test_a_record_that_disappears_is_reported_at_once(setup, caplog):
    # "Readable again" and "gone" lead to different follow-ups -- the first is
    # somebody fixing the file, the second is something else removing it -- so
    # the immediate line says which happened.
    service, _, _, _ = setup
    service.schedule("s1", "busy")
    _unreadable_schedule(service, "s1")
    service._drop_expired(time.time())
    service._drop_expired(time.time())
    service._schedule_file("s1").unlink()

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ac.__name__):
        service._drop_expired(time.time())

    messages = _messages(caplog)
    assert any("schedule for s1 is gone" in m for m in messages)
    assert not any("now has a readable" in m for m in messages)
    assert any("1 repeated line(s) were suppressed" in m for m in messages)


def test_the_suppressed_lines_are_summarized_with_counts(setup, caplog, monkeypatch):
    # The periodic line is what says "still not fixed", with the numbers a
    # reader needs to judge the cadence: how many records remain and how many
    # repeats the window swallowed.
    monkeypatch.setattr(ac, "UNREADABLE_SUMMARY_SECONDS", 1800.0)
    service, _, _, _ = setup
    service.schedule("s1", "busy")
    _unreadable_schedule(service, "s1")

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ac.__name__):
        for offset in (0.0, 60.0, 120.0):
            service._drop_expired(1000.0 + offset)
        assert not any("still have an unreadable" in m for m in _messages(caplog))
        service._drop_expired(1000.0 + 1800.0)

    summary = [m for m in _messages(caplog) if "still have an unreadable" in m]
    assert len(summary) == 1
    assert "1 scheduled record(s)" in summary[0]
    assert "3 repeated line(s)" in summary[0]


def _two_unreadable(service, values=("soon", "whenever")):
    for name, value in zip(("s1", "s10"), values):
        service.schedule(name, "busy")
        _unreadable_schedule(service, name, value)


def test_a_resolution_leaves_the_window_counted_whole(setup, caplog, monkeypatch):
    # claunch-o58gn: M is the number of lines the window suppressed, so a
    # record resolving inside that window does not take its own repeats back
    # out of it -- they were part of the window's noise when they were
    # suppressed. The resolution line reports the record's own total instead
    # (that number answers "how much noise was this record"), and it stays out
    # of the summary. Taking the record's total out of a window counter the
    # last summary had flattened under-reported every record still unreadable
    # (reviewer's 15 read as 7).
    monkeypatch.setattr(ac, "UNREADABLE_SUMMARY_SECONDS", 1800.0)
    service, _, _, _ = setup
    _two_unreadable(service)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ac.__name__):
        # Window 1: three repeats for s1 and two for s10.
        for offset in (0.0, 60.0, 120.0):
            service._drop_expired(1000.0 + offset)
        service._drop_expired(2800.0)          # s1 is the third repeat: summary
        # Window 2: s10 keeps being suppressed after the summary, s1 too.
        for offset in (2860.0, 2920.0):
            service._drop_expired(1000.0 + offset)
        service._schedule_file("s1").unlink()
        service._drop_expired(1000.0 + 2980.0)  # s10 counts; s1 resolves
        service._drop_expired(4600.0)          # next summary

    summaries = [m for m in _messages(caplog) if "still have an unreadable" in m]
    assert len(summaries) == 2
    # Window 1: s1's three repeats and s10's two -- 5 lines.
    assert "2 scheduled record(s)" in summaries[0]
    assert "5 repeated line(s)" in summaries[0]
    # Window 2: s10's five lines (the one after the summary included) and
    # s1's two -- 7 lines, the resolved record's share still in it.
    assert "1 scheduled record(s)" in summaries[1]
    assert "7 repeated line(s)" in summaries[1]
    # The resolved line still carries this record's own total, not the window's.
    assert any("schedule for s1 is gone; 5 repeated line(s)" in m
               for m in _messages(caplog))


def test_a_record_after_the_summary_belongs_to_the_next_window(setup, caplog, monkeypatch):
    # The line the summary reports is a point in the pass, not the whole pass:
    # a record processed after it in the same pass is counted into the next
    # window. Measured on master as 59 + 1 = 60 -- the split moves a line
    # between windows, it never drops one. Pinned here so a fix to the window
    # accounting cannot quietly change it (claunch-o58gn).
    monkeypatch.setattr(ac, "UNREADABLE_SUMMARY_SECONDS", 1800.0)
    service, _, _, _ = setup
    _two_unreadable(service)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ac.__name__):
        for offset in (0.0, 60.0, 120.0):
            service._drop_expired(1000.0 + offset)
        service._drop_expired(2800.0)          # summary on s1, then s10 counts
        service._drop_expired(2860.0)
        service._drop_expired(4600.0)          # next summary

    summaries = [m for m in _messages(caplog) if "still have an unreadable" in m]
    assert len(summaries) == 2
    # s10's line taken after the summary is not in the first window: s1 made
    # three repeats, s10 two, and the summary fired on s1's -- 5, not 6.
    assert "5 repeated line(s)" in summaries[0]
    # It is the second window's first line and nothing was lost: that carry,
    # the following pass's two, and s1's repeat that fired this summary.
    assert "4 repeated line(s)" in summaries[1]


def test_scheduling_over_an_unreadable_expiry_starts_a_fresh_record(setup, monkeypatch):
    # An unreadable clock cannot be inherited: carrying it forward would leave a
    # record that never expires for the sweep and never gives up for the clock.
    service, _, _, _ = setup
    monkeypatch.setattr(ac, "SCHEDULE_TTL", 3600.0)
    first = service.schedule("s1", "busy")
    stale = service._schedule_record("s1")
    stale["expires_at"] = "soon"
    stale["attempts"] = 3
    service._write_schedule(stale)

    again = service.schedule("s1", "busy again")
    assert isinstance(again["expires_at"], float)
    assert again["expires_at"] > time.time()
    assert again["expires_at"] != first["expires_at"]
    assert again["attempts"] == 0


@pytest.mark.parametrize("field, value", [
    # Running the standing request is what heals the record: the run drops
    # it, so a value nobody can read does not keep the session looping
    # forever.
    pytest.param("expires_at", "soon", id="a_record_with_an_unreadable_expiry"),
    # claunch-tnmbk.1: an unreadable count reads as "not tried yet" (the
    # other reading would drop a request that may still be live), and the
    # run that follows writes the record away, so the value cannot keep the
    # same record coming back for good.
    pytest.param("attempts", "many",
                 id="a_record_with_an_unreadable_attempt_count"),
])
def test_run_scheduled_heals_a_record_with_an_unreadable_value(setup, field, value):
    """One rule over the two values read off disk: an unreadable one is read
    as the safe default, the run still happens, and the run is what drops the
    record. Each case's id is the name of the function it came from."""
    service, _, _, _ = setup
    service.schedule("s1", "busy")
    stale = service._schedule_record("s1")
    stale[field] = value
    service._write_schedule(stale)

    assert service.run_scheduled("s1")["status"] == "ran"
    assert service._schedule_record("s1") is None


def test_scheduled_drops_an_expired_record_beside_an_unreadable_attempt_count(setup):
    # claunch-tnmbk.1: the count was read with int() in schedule() and
    # run_scheduled(), so one unreadable value raised ValueError there. A
    # record whose count nobody can read is left where it is -- the sweep does
    # not guess on it -- and it must not stop the pass from dropping another
    # session's expired record.
    service, _, _, _ = setup
    service.schedule("s1", "busy")
    corrupt = service._schedule_record("s1")
    corrupt["attempts"] = "many"
    service._write_schedule(corrupt)

    service.schedule("s10", "busy")
    stale = service._schedule_record("s10")
    stale["expires_at"] = time.time() - 1
    service._write_schedule(stale)

    # "s1" sorts first, so the sweep reached "s10" only by surviving it.
    assert service.scheduled() == ["s1"]
    assert service._schedule_file("s1").exists()
    assert not service._schedule_file("s10").exists()


def test_scheduling_over_an_unreadable_attempt_count_writes_a_readable_one(setup, monkeypatch):
    # The clock and expiry are still readable, so they are inherited; only the
    # count is rewritten, which is what makes the next look at it work.
    service, _, _, _ = setup
    monkeypatch.setattr(ac, "SCHEDULE_TTL", 3600.0)
    first = service.schedule("s1", "busy")
    stale = service._schedule_record("s1")
    stale["attempts"] = "many"
    service._write_schedule(stale)

    again = service.schedule("s1", "busy again")
    assert again["created_at"] == first["created_at"]
    assert again["expires_at"] == first["expires_at"]
    assert again["attempts"] == 0
    assert again["last_reason"] == "busy again"


def test_an_unreadable_attempt_count_still_gives_up_at_the_bound(setup, monkeypatch):
    # Folding an unreadable count to 0 hands out retries; it does not remove the
    # bound. Each run writes a readable count back, so the record still gives up
    # at SCHEDULE_MAX_ATTEMPTS instead of being retried on every pass.
    service, _, _, _ = setup
    monkeypatch.setattr(ac, "SCHEDULE_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(ac.Cleanup, "plan", lambda self, session, **kw: (_ for _ in ()).throw(
        ac.CleanupError("still busy")))
    service.schedule("s1", "busy")
    stale = service._schedule_record("s1")
    stale["attempts"] = "many"
    service._write_schedule(stale)

    assert service.run_scheduled("s1")["status"] == "cleanup_pending"
    assert service._schedule_record("s1")["attempts"] == 1
    assert service.run_scheduled("s1")["status"] == "cleanup_pending"
    result = service.run_scheduled("s1")
    assert result["status"] == "expired" and result["attempts"] == 2
    assert service._schedule_record("s1") is None


def test_a_refusal_that_merely_mentions_a_session_keeps_the_schedule(setup, monkeypatch):
    # Finding 5: "invalid session name in ..." also contains "session", and
    # matching it abandoned a cleanup that could still run.
    service, _, _, _ = setup
    monkeypatch.setattr(ac.Cleanup, "plan", lambda self, session, **kw: (_ for _ in ()).throw(
        ac.CleanupError("invalid session name in C:/scratch")))
    service.schedule("s1", "busy")
    result = service.run_scheduled("s1")
    assert result["status"] == "cleanup_pending"
    assert service._schedule_record("s1") is not None
    assert service.scheduled() == ["s1"]


def test_a_plan_and_a_second_refusal_report_the_standing_schedule(setup):
    # Finding 3: a caller that sees the standing schedule reports it instead of
    # scheduling a retry of its own.
    service, root, _, _ = setup
    completed(root / "s1c1012000000")
    service.schedule("s1", "the window is held by targeted:s9")
    plan = service.plan("s1")
    assert plan["scheduled"]["last_reason"] == "the window is held by targeted:s9"
    assert plan["scheduled"]["attempts"] == 0

    class Window:
        async def acquire(self, cls, **kwargs):
            return {"granted": False, "reason": "the window is held by targeted:s9"}
        def release(self, token):
            raise AssertionError("an ungranted window is never released")

    async def scenario():
        app = web.Application()
        app["manager"], app["window"] = service.manager, Window()
        artifact_cleanup_api.install(app)
        before = service._schedule_record("s1")["created_at"]
        async with TestClient(TestServer(app)) as client:
            body = {"session": "s1", "plan_id": service.plan("s1")["plan_id"]}
            first = await (await client.post("/api/artifact-cleanup", json=body)).json()
            second = await (await client.post("/api/artifact-cleanup", json=body)).json()
            # Both refusals point at the schedule that was already standing;
            # neither starts a second clock.
            assert first["status"] == "scheduled" and first["already"] is True
            assert second["status"] == "scheduled" and second["already"] is True
            assert service._schedule_record("s1")["created_at"] == before
    asyncio.run(scenario())


def test_cancelling_the_clock_waits_for_a_running_cleanup(setup, monkeypatch):
    # Finding 4: cancellation returned the exclusive grant while the deletion
    # thread was still running, so a test could start on half-deleted files.
    service, root, _, _ = setup
    completed(root / "s1c1012000000")
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = ac.Cleanup.run_scheduled

    def slow(self, session):
        started.set()
        try:
            return original(self, session)
        finally:
            release.wait(10)
            finished.set()

    monkeypatch.setattr(ac.Cleanup, "run_scheduled", slow)
    service.schedule("s1", "busy")
    held = {"now": False}

    class Window:
        async def acquire(self, cls, **kwargs):
            held["now"] = True
            return {"granted": True, "grant_id": "clock"}
        def release(self, token):
            # The only assertion that matters: the deletion is over by now.
            assert finished.is_set(), "released before the cleanup thread finished"
            held["now"] = False

    async def scenario():
        task = asyncio.ensure_future(
            artifact_cleanup_api.scheduled_clock({"window": Window()}, service, interval=0.01))
        for _ in range(500):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        task.cancel()
        await asyncio.sleep(0.05)
        assert held["now"] and not finished.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set() and not held["now"]

    asyncio.run(scenario())


def test_scratch_candidate_holds_the_name_rule_and_the_artifact_probe(setup, tmp_path):
    """The rule lives here once (claunch-bgs76.1).

    ``Cleanup._candidates`` and the Artifacts page's listing both ask this
    function; a caller that restates the names would let the plan and the
    page disagree about the same directory.
    """
    _, _, sessions, _ = setup
    scratch = sessions / "s1" / "scratch"
    (scratch / "pytest-of-me").mkdir()
    (scratch / "browser").mkdir()
    (scratch / "s1-preview-r2").mkdir()
    (scratch / "notes").mkdir()
    # Another session's preview name belongs to that session, not to s1.
    (scratch / "s10-preview-r2").mkdir()
    # claunch-30rkn: no name rule matches these, the artifact probe does.
    (scratch / "bt-preview" / "popen-gw0").mkdir(parents=True)
    completed(scratch / "runs-1")

    taken = {
        path.name for path in scratch.iterdir()
        if ac.scratch_candidate(path, "s1", set())
    }
    assert taken == {"pytest-of-me", "browser", "s1-preview-r2", "bt-preview", "runs-1"}
    assert not ac.scratch_candidate(scratch / "notes", "s1", set())


def test_a_descriptor_exhaustion_reason_says_which_limit(setup, monkeypatch):
    """``[Errno 24]`` alone cannot say whether this daemon was capped.

    On 2026-10-25 every item of a plan came back ``cleanup_pending`` with the
    same ``[Errno 24] Too many open files``, and the reason a reader needs —
    the daemon's own soft limit — was in neither the plan nor the error
    (claunch-wo1zj.1). The hint is appended to the reason at both places a
    reason is recorded: measuring an item, and deleting one.
    """
    service, root, _, _ = setup
    completed(root / "s1c1012000000")

    def starve(path, deadline=None, reuse=False):
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(ac, "_snapshot", starve)
    monkeypatch.setattr(ac.open_files, "limits", lambda: (1024, 1048576))

    plan = service.plan("s1")

    assert plan["items"], "nothing to check: the plan had no items"
    for row in plan["items"]:
        assert row["status"] == "cleanup_pending"
        assert "[Errno 24] Too many open files" in row["reason"]
        assert "soft limit of 1024 of 1048576" in row["reason"]


def test_a_reason_that_is_not_descriptor_exhaustion_is_left_alone(setup, monkeypatch):
    """The hint is for ``EMFILE``/``ENFILE`` only, not for every failure."""
    service, root, _, _ = setup
    completed(root / "s1c1012000000")

    def denied(path, deadline=None, reuse=False):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(ac, "_snapshot", denied)

    plan = service.plan("s1")

    assert plan["items"]
    assert all(row["reason"] == "[Errno 13] Permission denied" for row in plan["items"])


# ---- claunch-lrt95.15: the plan's walk statistics, parallel walk, slow note ----

def _tree(base, subdirs=4, files=3):
    base.mkdir()
    (base / "top.txt").write_text("top")
    for i in range(subdirs):
        sub = base / f"d{i}" / "inner"
        sub.mkdir(parents=True)
        for j in range(files):
            (sub / f"f{j}.txt").write_text("x" * (i + j + 1))
    return base


def test_subtrees_are_read_by_several_threads_and_the_fingerprint_does_not_depend_on_it(
        tmp_path, monkeypatch):
    """A cold directory read waits on the disk, so subtrees are read in parallel.

    The fingerprint must equal the one a single thread makes, and a size change
    deep in one subtree must still change it.
    """
    tree = _tree(tmp_path / "tree")
    seen = set()
    real = ac._walk_part

    def spy(*args, **kwargs):
        seen.add(threading.get_ident())
        time.sleep(0.05)  # keeps each subtree busy long enough to overlap
        return real(*args, **kwargs)

    monkeypatch.setattr(ac, "_walk_part", spy)
    monkeypatch.setattr(ac, "SERIAL_FIRST", 0.0)  # read every subtree in the pool
    many = ac._snapshot(tree)
    assert len(seen) > 1
    monkeypatch.setattr(ac, "WALK_WORKERS", 1)
    one = ac._snapshot(tree)
    assert many["fingerprint"] == one["fingerprint"]
    assert (many["files"], many["dirs"]) == (13, 8)
    (tree / "d2" / "inner" / "f0.txt").write_text("changed in place, longer")
    assert ac._snapshot(tree)["fingerprint"] != many["fingerprint"]


def test_plan_logs_one_line_with_session_and_walk_statistics(setup, caplog):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    (mine / "sub").mkdir()
    (mine / "sub" / "more").write_text("abc")
    with caplog.at_level(logging.INFO, logger=ac.log.name):
        service.plan("s1")
    lines = [r.getMessage() for r in caplog.records if "cleanup: plan for" in r.getMessage()]
    assert len(lines) == 1
    assert lines[0].startswith("cleanup: plan for s1: 1 item(s), 1 dir(s), 3 file(s), ")
    assert " walk " in lines[0] and lines[0].endswith("s")


def test_api_names_the_calling_session_on_the_slow_request_line(setup):
    service, root, _, _ = setup
    completed(root / "s1c1012000000")
    notes = []

    @web.middleware
    async def watch(request, handler):
        try:
            return await handler(request)
        finally:
            notes.append(request.get("slow_note"))

    async def scenario():
        app = web.Application(middlewares=[watch])
        app["manager"], app["window"] = service.manager, SimpleNamespace()
        artifact_cleanup_api.install(app)
        async with TestClient(TestServer(app)) as client:
            await client.post("/api/artifact-cleanup", json={"session": "s1"})
            await client.post("/api/artifact-cleanup", json={"session": "s 1\nforged"})

    asyncio.run(scenario())
    assert notes[0] == "cleanup=plan session=s1"
    assert notes[1] == "cleanup=plan session=s1forged"


def test_a_tree_read_within_the_serial_window_is_not_given_to_threads(tmp_path, monkeypatch):
    """A tree in the page cache is read by one thread; threads made it 6x slower."""
    tree = _tree(tmp_path / "tree")
    seen = set()
    real = ac._walk_part

    def spy(*args, **kwargs):
        seen.add(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(ac, "_walk_part", spy)
    monkeypatch.setattr(ac, "SERIAL_FIRST", 3600.0)
    ac._snapshot(tree)
    assert seen == {threading.get_ident()}


# ---- claunch-lrt95.15.1: listings reused between plans, reads cancelled on failure ----

def _counting_scandir(monkeypatch):
    calls = []
    real = os.scandir

    def counting(path):
        calls.append(path if isinstance(path, int) else os.fspath(path))
        return real(path)

    monkeypatch.setattr(ac.os, "scandir", counting)
    return calls


@pytest.fixture
def listing_cache(monkeypatch):
    """A cache that trusts a listing at once, and starts empty."""
    monkeypatch.setattr(ac, "_LISTINGS", {})
    monkeypatch.setattr(ac, "_listing_entries", 0)
    monkeypatch.setattr(ac, "LISTING_SETTLE_NS", -1)


def test_a_reused_listing_gives_the_fingerprint_of_a_full_read_after_every_kind_of_change(
        tmp_path, monkeypatch):
    # The real LISTING_SETTLE_NS stays: it is what makes a reused listing safe.
    monkeypatch.setattr(ac, "_LISTINGS", {})
    monkeypatch.setattr(ac, "_listing_entries", 0)
    tree = _tree(tmp_path / "tree")
    past = time.time_ns() - 3600 * 10**9  # well outside the settle window
    ticks = itertools.count()

    def tick(directory):
        """Give ``directory`` an mtime no earlier change has had.

        A change made after a listing was cached falls on a later clock tick
        than the cached mtime: the listing was cached only once its mtime was
        LISTING_SETTLE_NS old. Here the changes come back to back, and on
        Windows a directory mtime moves in steps of about 0.5 ms, so two of
        them can leave one mtime (130 of 200 add-then-remove pairs did,
        claunch-o4m2x). A distinct past mtime per change stands in for the
        clock moving on, on every platform.
        """
        stamp = past + next(ticks) * 10**9
        os.utime(directory, ns=(stamp, stamp))

    for directory in sorted({p for p in tree.rglob("*") if p.is_dir()} | {tree}):
        tick(directory)
    full = lambda: ac._snapshot(tree)
    reused = lambda: ac._snapshot(tree, reuse=True)
    assert reused()["fingerprint"] == full()["fingerprint"]
    calls = _counting_scandir(monkeypatch)
    again = reused()
    assert calls == []  # no directory is listed again
    assert again["fingerprint"] == full()["fingerprint"]
    inner = tree / "d1" / "inner"
    # A change of file content leaves the directory's entries, and so its mtime,
    # as they were: the size change is the one step that reuses the cached
    # listing and must still see the new size. Its directory is None: no tick.
    steps = {
        "size change in place": (None, lambda: (inner / "f0.txt").write_text("a longer text than before")),
        "file added": (inner, lambda: (inner / "new.txt").write_text("n")),
        "file removed": (inner, lambda: (inner / "f1.txt").unlink()),
        "file renamed": (inner, lambda: (inner / "f2.txt").rename(inner / "g2.txt")),
        "directory added": (tree / "d3", lambda: (tree / "d3" / "extra").mkdir()),
        "directory removed": (tree / "d0" / "inner", lambda: (tree / "d0" / "inner" / "f0.txt").unlink()),
    }
    for label, (directory, change) in steps.items():
        change()
        if directory is not None:
            tick(directory)
        calls.clear()
        cached = reused()
        if directory is None:
            assert os.fspath(inner) not in calls, label  # the cached listing served
        fresh = full()
        keys = ("fingerprint", "bytes", "files", "dirs")
        assert {k: cached[k] for k in keys} == {k: fresh[k] for k in keys}, label

def test_a_listing_read_close_to_the_directory_mtime_is_not_reused(tmp_path, monkeypatch):
    """The clock tick of the mtime may still hold a later change: list again."""
    monkeypatch.setattr(ac, "_LISTINGS", {})
    monkeypatch.setattr(ac, "_listing_entries", 0)
    tree = _tree(tmp_path / "tree")  # just made: its mtime is within the settle time
    ac._snapshot(tree, reuse=True)
    calls = _counting_scandir(monkeypatch)
    ac._snapshot(tree, reuse=True)
    assert len(calls) >= 5


def test_plan_reuses_listings_and_apply_reads_the_disk(setup, monkeypatch, listing_cache):
    service, root, _, _ = setup
    mine = completed(root / "s1c1012000000")
    (mine / "sub").mkdir()
    (mine / "sub" / "more").write_text("abc")
    first = service.plan("s1")
    calls = _counting_scandir(monkeypatch)
    second = service.plan("s1")
    assert [c for c in calls if isinstance(c, str) and c.startswith(os.fspath(mine))] == []
    assert first["items"][0]["fingerprint"] == second["items"][0]["fingerprint"]
    calls.clear()
    reads = []
    real_list = ac._list_dir
    monkeypatch.setattr(ac, "_list_dir", lambda path, st, reuse: (reads.append(reuse), real_list(path, st, reuse))[1])
    service.apply("s1", second["plan_id"])
    assert reads and not any(reads)  # apply listed directories from the disk, never the cache


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs os.mkfifo (POSIX)")
def test_a_failed_subtree_stops_the_reads_that_have_not_started(tmp_path, monkeypatch):
    tree = _tree(tmp_path / "tree", subdirs=12)
    os.mkfifo(tree / "d0" / "inner" / "pipe")  # a special file fails its subtree
    started = []
    real = ac._walk_part

    def spy(base, start, *args, **kwargs):
        started.append(start)
        time.sleep(0.05)
        return real(base, start, *args, **kwargs)

    monkeypatch.setattr(ac, "_walk_part", spy)
    monkeypatch.setattr(ac, "SERIAL_FIRST", 0.0)
    monkeypatch.setattr(ac, "WALK_WORKERS", 1)
    with pytest.raises(ac.CleanupError, match="special file"):
        ac._snapshot(tree)
    assert len(started) < 12


def test_a_read_in_progress_stops_when_the_tree_is_cancelled(tmp_path):
    tree = _tree(tmp_path / "tree")
    cancel = threading.Event()
    cancel.set()
    base = os.fspath(tree)
    with pytest.raises(ac.CleanupError, match="another subtree"):
        ac._walk_part(base, base, False, tree, False, None, False, cancel)


def test_the_cleanup_writes_take_the_windows_retry_not_a_bare_replace(tmp_path, monkeypatch):
    """Both record writes end in a rename a scanner holding the fresh temporary
    turns into ``WinError 5`` on Windows: the plan save raises before a row is
    deleted, and the schedule write raises while the clock is being told to run.
    They go through ``atomic.replace`` so the retry absorbs that (claunch-4iggu.1).
    """
    from claude_launcher import atomic

    service = ac.Cleanup(manager=None)
    monkeypatch.setattr(ac.paths, "session_dir", lambda s: tmp_path / s)
    (tmp_path / "s1").mkdir()
    calls = []
    real = atomic.replace

    def counting(src, dest):
        calls.append(str(dest))
        return real(src, dest)

    monkeypatch.setattr(ac.atomic, "replace", counting)

    service._save({"session": "s1", "plan_id": "abc"})
    service._write_schedule({"session": "s1", "reason": "why"})

    assert calls == [str(tmp_path / "s1" / "cleanup" / "abc.json"),
                     str(tmp_path / "s1" / "cleanup" / "scheduled.json")]
