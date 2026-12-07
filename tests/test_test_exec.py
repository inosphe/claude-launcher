"""The run parts shared by the window borrow and the test worker (claunch-i5bqz.2)."""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from claude_launcher import test_exec
from claude_launcher.daemon import window_borrow

from _pool_daemon import git, make_repo


class FakeProc:
    def __init__(self, pid=4321):
        self.pid = pid
        self.killed = 0

    def kill(self):
        self.killed += 1


def test_the_borrower_uses_the_same_functions():
    for name in ("vet_borrow", "setup_command", "suite_env", "_run_proc", "_lent_cwd",
                 "_kill", "_uncancelled", "OUTPUT_TAIL", "JUNIT_MAX"):
        assert getattr(window_borrow, name) is getattr(test_exec, name), name


def test_kill_tree_on_posix_kills_the_process_group():
    calls = []
    proc = FakeProc()
    test_exec.kill_tree(proc, os_name="posix", killpg=lambda pid, sig: calls.append((pid, sig)),
                        run=lambda *a, **k: pytest.fail("no taskkill on POSIX"))
    assert calls == [(4321, test_exec.SIGKILL)] and proc.killed == 0


def test_kill_tree_on_posix_ignores_a_process_already_gone():
    def gone(pid, sig):
        raise ProcessLookupError(pid)

    test_exec.kill_tree(FakeProc(), os_name="posix", killpg=gone)


def test_kill_tree_on_windows_runs_taskkill_on_the_tree_then_kills():
    calls = []
    proc = FakeProc(77)
    test_exec.kill_tree(proc, os_name="nt", run=lambda argv, **kw: calls.append(argv),
                        killpg=lambda *a: pytest.fail("no process groups on Windows"))
    assert calls == [["taskkill", "/T", "/F", "/PID", "77"]]
    assert proc.killed == 1


def test_kill_tree_on_windows_still_kills_when_taskkill_is_missing():
    def missing(argv, **kw):
        raise FileNotFoundError("taskkill")

    proc = FakeProc()
    test_exec.kill_tree(proc, os_name="nt", run=missing)
    assert proc.killed == 1


def test_run_proc_times_out_and_kills_with_the_given_kill(tmp_path):
    killed = []

    def kill(proc):
        killed.append(proc.pid)
        test_exec.kill_tree(proc)

    state = {}
    with pytest.raises(test_exec.RunTimeout):
        asyncio.run(test_exec._run_proc([sys.executable, "-c", "import time; time.sleep(30)"],
                                        cwd=tmp_path, env=None, state=state,
                                        timeout=0.5, kill=kill))
    assert killed and killed[0] == state["proc"].pid


def test_run_proc_returns_code_and_output(tmp_path):
    code, out = asyncio.run(test_exec._run_proc([sys.executable, "-c", "print('hi'); raise SystemExit(3)"],
                                                cwd=tmp_path, env=None, state={}))
    assert code == 3 and "hi" in out


def test_fetch_add_tree_and_remove_on_a_real_repository(tmp_path):
    repo, sha, tree = make_repo(tmp_path)
    test_exec.fetch_commit(str(repo), "origin", sha, None)  # present: no fetch
    with pytest.raises(RuntimeError, match="could not be fetched"):
        test_exec.fetch_commit(str(repo), "origin", "f" * 40, "main")
    workdir = tmp_path / "run"
    workdir.mkdir()
    checkout = workdir / "checkout"
    test_exec.add_detached(str(repo), checkout, sha)
    assert test_exec.tree_of(checkout) == tree
    assert (checkout / "tests" / "test_ok.py").exists()
    test_exec.remove_checkout(str(repo), workdir, checkout)
    assert not workdir.exists()
    assert len(git(repo, "worktree", "list").splitlines()) == 1


def test_fetch_brings_a_commit_from_the_remote(tmp_path):
    upstream, sha, _ = make_repo(tmp_path / "up")
    clone = tmp_path / "clone"
    subprocess.run(["git", "init", "-q", str(clone)], check=True)
    git(clone, "remote", "add", "origin", str(upstream))
    assert not test_exec.has_commit(str(clone), sha)
    test_exec.fetch_commit(str(clone), "origin", sha, "main")
    assert test_exec.has_commit(str(clone), sha)


def test_fetch_takes_a_snapshot_commit_from_a_pool_ref_that_is_no_branch(tmp_path):
    """claunch-i5bqz.19: the job's ``ref`` is ``refs/claunch/pool/<job id>``, a
    commit no branch reaches (a snapshot of a working directory); the worker
    brings it by that name."""
    from claude_launcher import pool_ref

    upstream, head, _ = make_repo(tmp_path / "up")
    git(upstream, "config", "user.email", "t@t")
    git(upstream, "config", "user.name", "t")
    (upstream / "snap.txt").write_text("changed\n", encoding="utf-8")
    made = pool_ref.make(str(upstream), "tok")
    assert made["snapshot"] is True and made["commit"] != head
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git(upstream, "push", "-q", str(bare), f"{made['commit']}:refs/claunch/pool/j1.1")
    clone = tmp_path / "clone"
    subprocess.run(["git", "init", "-q", str(clone)], check=True)
    git(clone, "remote", "add", "origin", str(bare))
    test_exec.fetch_commit(str(clone), "origin", made["commit"], "refs/claunch/pool/j1.1")
    assert test_exec.has_commit(str(clone), made["commit"])


def test_run_proc_stamps_the_time_of_the_last_output(tmp_path):
    """The worker reports ``output_idle`` from this stamp (claunch-i5bqz.23)."""
    state = {}
    code, out = asyncio.run(test_exec._run_proc(
        [sys.executable, "-u", "-c", "import time; print('a'); time.sleep(0.3); print('b')"],
        cwd=tmp_path, env=None, state=state))
    assert code == 0 and out.split() == ["a", "b"]
    assert isinstance(state["last_output"], float)


def test_the_suite_runs_in_its_own_process_group_on_both_platforms():
    """On Windows a suite that shares the worker's console passes a console
    control event on to the worker (claunch-ud8ih)."""
    import subprocess

    assert test_exec._proc_group_kwargs("posix") == {"start_new_session": True}
    nt = test_exec._proc_group_kwargs("nt")
    assert nt == {"creationflags": 0x08000000 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)}
    assert nt["creationflags"] & 0x200
    assert nt["creationflags"] & 0x08000000  # CREATE_NO_WINDOW: own console
