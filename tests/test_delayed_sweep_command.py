"""The delayed sweep queue's ``command`` jobs (claunch-8nhve): one shell
command in a checkout of a merge, its exit code the verdict -- no sweep
script, never ``skipped``, never batched."""
from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import delayed_sweep as mod
from claude_launcher.daemon import paths
from claude_launcher.daemon.delayed_sweep import Clock, command_notice


@pytest.fixture(autouse=True)
def isolated_instance_paths(tmp_path, monkeypatch):
    monkeypatch.setenv(paths.INSTANCE_BASE_ENV, str(tmp_path / ".home"))
    monkeypatch.setenv(paths.INSTANCE_ENV, "")


def git(repo, *args):
    return mod.git(repo, *args)


def _py(code):
    assert not set(code) & set('"$`'), code
    return f'"{sys.executable}" -c "{code}"'


PASS = _py("print('built')")
FAIL = _py("import sys; print('error C2065'); sys.exit(3)")


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    for args in (("init", "-q", "-b", "master"), ("config", "user.email", "t@t"),
                 ("config", "user.name", "t")):
        git(path, *args)
    (path / "base").write_text("base")
    git(path, "add", ".")
    git(path, "commit", "-qm", "base")
    return path


def merge(repo, name):
    git(repo, "switch", "-qc", name)
    (repo / name).write_text(name)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", name)
    git(repo, "switch", "-q", "master")
    git(repo, "merge", "--no-ff", "-qm", "merge " + name, name)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def q(tmp_path):
    return mod.Queue(tmp_path / "q" / "jobs.sqlite3")


def test_a_command_job_is_refused_without_a_command_or_on_a_one_parent_commit(repo, q):
    sha = merge(repo, "a")
    with pytest.raises(ValueError, match="needs a command"):
        q.enqueue_command(repo, sha, "s1", "sched", "  ")
    with pytest.raises(ValueError, match="two-parent merge"):
        q.enqueue_command(repo, git(repo, "rev-parse", "a"), "s1", "sched", PASS)


def test_one_job_per_commit_whatever_its_kind(repo, q, tmp_path):
    sha = merge(repo, "a")
    job = q.enqueue_command(repo, sha, "s1", "sched", PASS)
    assert job["kind"] == "command" and job["status"] == "queued" and job["tool"] == ""
    # The same command again is the same job.
    assert q.enqueue_command(repo, sha, "s1", "sched", PASS)["id"] == job["id"]
    with pytest.raises(ValueError, match="already has a command job"):
        q.enqueue_command(repo, sha, "s1", "sched", FAIL)
    with pytest.raises(ValueError, match="already has a command job"):
        q.enqueue(repo, sha, "s1", "leader", tmp_path / "no-sweep.py")
    other = merge(repo, "b")
    q.enqueue(repo, other, "s2", "leader", tmp_path / "no-sweep.py")
    with pytest.raises(ValueError, match="already has a sweep job"):
        q.enqueue_command(repo, other, "s2", "sched", PASS)


def test_a_version_1_queue_file_gains_the_command_columns(tmp_path):
    path = tmp_path / "old.sqlite3"
    mod.Queue(path)
    db = sqlite3.connect(path)
    for column in ("kind", "timeout", "checkout", "dirty_since", "dirty_notified"):
        db.execute(f"ALTER TABLE jobs DROP COLUMN {column}")
    db.execute("PRAGMA user_version = 1")
    db.commit()
    db.close()
    mod.Queue(path)
    db = sqlite3.connect(path)
    columns = {r[1] for r in db.execute("PRAGMA table_info(jobs)")}
    assert {"kind", "timeout", "checkout", "dirty_since", "dirty_notified"} <= columns
    assert db.execute("PRAGMA user_version").fetchone()[0] == mod.SCHEMA_VERSION == 2
    db.close()


def test_a_passing_command_passes_with_no_sweep_script_and_tells_nobody(repo, q, tmp_path):
    assert not (repo / "tools" / "sweep.py").exists()
    sha = merge(repo, "a")
    job = q.enqueue_command(repo, sha, "s1", "sched",
                            _py("import os, sys; sys.exit(not os.path.isfile('a'))"))
    assert q.claim()["id"] == job["id"]
    mod.run_one(q, job["id"], tmp_path / "scratch")
    row = q.get(job["id"])
    assert row["status"] == "passed", row
    assert row["notified"] == 1
    log = Path(row["receipt"])
    assert log.name == "command.log" and "$ " in log.read_text()
    # The temporary checkout is gone.
    assert "ds-" not in git(repo, "worktree", "list")


def test_a_failing_command_fails_and_records_deferred_failed(repo, q, tmp_path, monkeypatch):
    comments = []
    monkeypatch.setattr(mod, "board_for", lambda repo: SimpleNamespace(
        comment=lambda iid, text: comments.append((iid, text))))
    sha = merge(repo, "a")
    job = q.enqueue_command(repo, sha, "s1", "sched", FAIL)
    q.claim()
    mod.run_one(q, job["id"], tmp_path / "scratch")
    row = q.get(job["id"])
    assert row["status"] == "failed" and row["notified"] == 0
    assert row["detail"].startswith("exit 3") and "error C2065" in row["detail"]
    assert row["remeasures"] == 0
    [(iid, text)] = comments
    assert iid == "s1"
    assert text.startswith(f"{mod.DEFERRED_FAILED} @ {sha}") and job["id"] in text
    assert row["receipt"] in text


def test_a_command_past_its_timeout_fails(repo, q, tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "board_for", lambda repo: SimpleNamespace(comment=lambda *a: None))
    sha = merge(repo, "a")
    job = q.enqueue_command(repo, sha, "s1", "sched", _py("import time; time.sleep(30)"),
                            timeout=1)
    q.claim()
    mod.run_one(q, job["id"], tmp_path / "scratch")
    row = q.get(job["id"])
    assert row["status"] == "failed" and row["detail"].startswith("timed out after 1s")


def test_a_command_job_is_never_skipped(repo, q):
    job = q.enqueue_command(repo, merge(repo, "a"), "s1", "sched", PASS)
    with pytest.raises(ValueError, match="never skipped"):
        q.finish(job["id"], "skipped")
    assert not q.skip_for_script(job["id"], "sweep script missing: x", "queued")
    assert q.get(job["id"])["status"] == "queued"


def test_command_jobs_are_never_batched_and_are_claimed_unformed(repo, q):
    first = q.enqueue_command(repo, merge(repo, "a"), "s1", "sched", PASS)
    second = q.enqueue_command(repo, merge(repo, "b"), "s2", "sched", PASS)
    assert q.dispatch(size=2, settle=0) == []
    assert q.claim(batch=(2, 0))["id"] == first["id"]
    assert q.get(second["id"])["status"] == "queued"
    assert q.get(second["id"])["covered_by"] is None


def _checkout(repo, tmp_path):
    where = tmp_path / "long-lived"
    git(repo, "worktree", "add", "-q", "--detach", str(where), "master")
    return where


def test_a_long_lived_checkout_is_detached_at_the_merge(repo, q, tmp_path):
    where = _checkout(repo, tmp_path)
    sha = merge(repo, "a")
    merge(repo, "b")
    job = q.enqueue_command(repo, sha, "s1", "sched",
                            _py("import os, sys; sys.exit(os.path.isfile('b'))"),
                            checkout=str(where))
    q.claim()
    mod.run_one(q, job["id"], tmp_path / "scratch")
    assert q.get(job["id"])["status"] == "passed"
    assert git(where, "rev-parse", "HEAD") == sha
    assert where.is_dir()


def test_a_dirty_or_busy_checkout_waits_without_counting_an_attempt(repo, q, tmp_path):
    where = _checkout(repo, tmp_path)
    (where / "base").write_text("edited")
    sha = merge(repo, "a")
    job = q.enqueue_command(repo, sha, "s1", "sched", PASS, checkout=str(where))
    for _ in range(mod.RETRY_LIMIT + 1):
        claimed = q.claim()
        assert claimed["id"] == job["id"]
        mod.run_one(q, job["id"], tmp_path / "scratch")
        row = q.get(job["id"])
        assert row["status"] == "retry" and row["failures"] == 0
        assert row["detail"].startswith(mod.CHECKOUT_DIRTY)
        assert row["dirty_since"] > 0
        with q.connect() as db:
            db.execute("UPDATE jobs SET available=0 WHERE id=?", (job["id"],))
    assert (where / "base").read_text() == "edited"
    git(where, "checkout", "--", "base")
    with mod.checkout_lock(where):
        q.claim()
        mod.run_one(q, job["id"], tmp_path / "scratch")
        row = q.get(job["id"])
        assert row["status"] == "retry" and row["failures"] == 0
        assert row["detail"].startswith(mod.CHECKOUT_BUSY) and row["dirty_since"] == 0
    with q.connect() as db:
        db.execute("UPDATE jobs SET available=0 WHERE id=?", (job["id"],))
    q.claim()
    mod.run_one(q, job["id"], tmp_path / "scratch")
    assert q.get(job["id"])["status"] == "passed"


def _deliveries():
    notices = []

    async def deliver(notice):
        notices.append(notice)
        return True
    manager = SimpleNamespace(get=lambda owner: SimpleNamespace(exited=False, deliver=deliver))
    return manager, notices


def test_the_owner_is_told_once_when_a_checkout_stays_dirty(repo, q, tmp_path):
    job = q.enqueue_command(repo, merge(repo, "a"), "s1", "sched", PASS,
                            checkout=str(_checkout(repo, tmp_path)))
    q.claim()
    assert q.wait_checkout(job["id"], mod.CHECKOUT_DIRTY, "x has uncommitted changes",
                           now=1.0)
    with q.connect() as db:
        db.execute("UPDATE jobs SET available=9e12 WHERE id=?", (job["id"],))
    manager, notices = _deliveries()
    asyncio.run(Clock(manager, q).tick())
    asyncio.run(Clock(manager, q).tick())
    [notice] = [n for n in notices if "checkout dirty" in n]
    assert job["id"] in notice and "once per wait" in notice


def test_a_failure_notice_names_the_command_and_its_log_and_a_pass_tells_nobody(repo, q):
    bad = q.enqueue_command(repo, merge(repo, "a"), "s1", "sched", FAIL)
    good = q.enqueue_command(repo, merge(repo, "b"), "s2", "sched", PASS)
    q.finish(bad["id"], "failed", "/logs/command.log", "exit 3\nerror C2065")
    q.finish(good["id"], "passed", "/logs/ok.log")
    manager, notices = _deliveries()
    asyncio.run(Clock(manager, q).tick())
    [notice] = notices
    assert f"command: {FAIL}" in notice and "log: /logs/command.log" in notice
    assert f"--fixes {bad['id']}" in notice and "deferred-clear" in notice
    assert "handle-regression" not in notice
    assert "detail: exit 3" in command_notice(q.get(bad["id"]))


def test_a_failure_is_cleared_by_a_later_pass_of_the_same_command(repo, q):
    bad = q.enqueue_command(repo, merge(repo, "a"), "s1", "sched", FAIL)
    q.finish(bad["id"], "failed", "log", "exit 3")
    head = git(repo, "rev-parse", "HEAD")
    assert [j["id"] for j in q.unresolved_failures(repo, head)] == [bad["id"]]
    other = q.enqueue_command(repo, merge(repo, "b"), "s2", "sched", PASS)
    q.finish(other["id"], "passed", "log")
    # Another command passing clears nothing.
    assert [j["id"] for j in q.unresolved_failures(repo, git(repo, "rev-parse", "HEAD"))] \
        == [bad["id"]]
    fix = q.enqueue_command(repo, merge(repo, "c"), "s3", "sched", FAIL)
    q.finish(fix["id"], "passed", "log")
    assert q.unresolved_failures(repo, git(repo, "rev-parse", "HEAD")) == []
    # A head that does not contain the failure is not held by it.
    git(repo, "switch", "-qc", "side", "a^1")
    assert q.unresolved_failures(repo, git(repo, "rev-parse", "HEAD")) == []


def test_a_failure_off_the_heads_history_holds_nothing(repo, q):
    bad = q.enqueue_command(repo, merge(repo, "a"), "s1", "sched", FAIL)
    q.finish(bad["id"], "failed", "log", "exit 3")
    git(repo, "branch", "side")
    git(repo, "reset", "-q", "--hard", "HEAD^1")
    merge(repo, "b")
    # Nothing passed anywhere: only the ancestor rule keeps master free.
    assert q.unresolved_failures(repo, git(repo, "rev-parse", "HEAD")) == []
    assert [j["id"] for j in q.unresolved_failures(repo, git(repo, "rev-parse", "side"))] \
        == [bad["id"]]


def test_a_pass_that_is_no_descendant_in_the_head_clears_nothing(repo, q):
    early = q.enqueue_command(repo, merge(repo, "a"), "s1", "sched", FAIL)
    q.finish(early["id"], "passed", "log")
    bad = q.enqueue_command(repo, merge(repo, "b"), "s2", "sched", FAIL)
    q.finish(bad["id"], "failed", "log", "exit 3")
    # A pass of the same command before the failure does not clear it.
    head = git(repo, "rev-parse", "HEAD")
    assert [j["id"] for j in q.unresolved_failures(repo, head)] == [bad["id"]]
    # A pass on a descendant that another branch holds clears only that branch.
    git(repo, "switch", "-qc", "other")
    git(repo, "switch", "-qc", "x")
    (repo / "x").write_text("x")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "x")
    git(repo, "switch", "-q", "other")
    git(repo, "merge", "--no-ff", "-qm", "merge x", "x")
    elsewhere = q.enqueue_command(repo, git(repo, "rev-parse", "HEAD"), "s3", "sched", FAIL)
    q.finish(elsewhere["id"], "passed", "log")
    assert [j["id"] for j in q.unresolved_failures(repo, head)] == [bad["id"]]
    assert q.unresolved_failures(repo, git(repo, "rev-parse", "other")) == []
