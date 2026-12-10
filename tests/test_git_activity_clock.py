"""The leader checkout's git activity on a fixed thread (daemon/git_activity_clock.py,
claunch-llc2m).

T1 reflog subjects classify into the reported kinds; fetches and rebase steps do not
T2 a checkout met for the first time posts nothing -- its history is not replayed
T3 checkout, merge, pull and push in the leader's checkout become one message, in
   order, in the session's thread titled TITLE, written as the session (a notice)
T4 the next pass reuses that thread; a pass with nothing new posts nothing
T5 a clock started again on the same state file (a daemon restart) posts nothing
   twice and still posts what happened since
T6 a closed fixed thread is not written to: a new one is opened
T7 git_activity_clock=false skips the pass; the defaults are declared
"""

import subprocess

import pytest

from claude_launcher import store as cfg_store
from claude_launcher.daemon import git_activity_clock as G
from claude_launcher.threads import store as S

SESSION = "lead"


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t",
                    "-c", "commit.gpgsign=false", *args],
                   check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    """A bare remote, the leader's clone and another clone that pushes."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(remote)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "master", str(seed)], check=True)
    _git(seed, "commit", "-q", "--allow-empty", "-m", "root")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-q", "origin", "master")
    main = tmp_path / "main"
    subprocess.run(["git", "clone", "-q", str(remote), str(main)], check=True)
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
    return {"main": main, "other": other}


@pytest.fixture
def threads(tmp_path):
    return S.ThreadStore(tmp_path / "threads.sqlite3")


def _clock(tmp_path, main, threads, cfg=None):
    return G.Clock(threads=threads, cfg={} if cfg is None else cfg,
                   leaders=lambda: [{"session": SESSION, "cwd": str(main)}],
                   state=G.State(tmp_path / "state" / G.STATE_FILE))


def _fixed(threads, closed=False):
    return [t for t in threads.list(SESSION, closed=closed)["threads"] if t["title"] == G.TITLE]


def _bodies(threads, tid):
    return [m["body"] for m in threads.read(tid)["messages"] if m.get("body")]


def test_t1_classify():
    assert G.classify("HEAD", "checkout: moving from master to feat") == "checkout"
    assert G.classify("HEAD", "merge feat: Merge made by the 'ort' strategy.") == "merge"
    assert G.classify("HEAD", "commit (merge): Merge branch 'x'") == "merge"
    assert G.classify("HEAD", "pull --ff-only: Fast-forward") == "pull"
    assert G.classify("HEAD", "rebase (finish): returning to refs/heads/x") == "rebase"
    assert G.classify("HEAD", "rebase (pick): one") is None
    assert G.classify("HEAD", "rebase (start): checkout master") is None
    assert G.classify("HEAD", "reset: moving to HEAD~1") == "reset"
    assert G.classify("HEAD", "commit: one") == "commit"
    assert G.classify("refs/remotes/origin/master", "update by push") == "push"
    assert G.classify("refs/remotes/origin/master", "fetch: fast-forward") is None
    assert G.classify("refs/remotes/origin/master", "pull --ff-only: fast-forward") is None


def test_t2_t3_t4_first_sight_then_activity(tmp_path, repo, threads):
    main, other = repo["main"], repo["other"]
    clock = _clock(tmp_path, main, threads)

    first = clock.pass_once()
    assert first["posted"] == {} and first["errors"] == {}
    assert _fixed(threads) == []

    # checkout + commit + checkout + merge
    _git(main, "checkout", "-q", "-b", "feat")
    _git(main, "commit", "-q", "--allow-empty", "-m", "feat work")
    _git(main, "checkout", "-q", "master")
    _git(main, "merge", "-q", "--no-ff", "-m", "merge feat", "feat")
    # pull: another clone pushed
    _git(other, "commit", "-q", "--allow-empty", "-m", "theirs")
    _git(other, "push", "-q", "origin", "master")
    _git(main, "pull", "-q", "--no-rebase", "--no-edit", "origin", "master")
    # push
    _git(main, "push", "-q", "origin", "master")

    second = clock.pass_once()
    key = f"{SESSION}\t{main}"
    kinds = second["posted"][key]
    assert [k for k in kinds if k != "commit"] == ["checkout", "checkout", "merge", "pull", "push"]
    fixed = _fixed(threads)
    assert len(fixed) == 1
    tid = fixed[0]["id"]
    msgs = threads.read(tid)["messages"]
    assert len(msgs) == 1
    assert msgs[0]["author"] == S.AGENT       # the session's own message: a notice card
    body = msgs[0]["body"]
    assert str(main) in body and "브랜치 `master`" in body
    assert "**push** `origin/master`" in body
    assert "`master` → `feat`" in body

    # T4: nothing new -> nothing posted; new activity -> same thread
    assert clock.pass_once()["posted"] == {}
    _git(main, "checkout", "-q", "feat")
    third = clock.pass_once()
    assert third["posted"][key] == ["checkout"]
    assert [t["id"] for t in _fixed(threads)] == [tid]
    assert len(_bodies(threads, tid)) == 2


def test_t5_restart_keeps_position(tmp_path, repo, threads):
    main = repo["main"]
    _clock(tmp_path, main, threads).pass_once()
    _git(main, "checkout", "-q", "-b", "feat")
    _clock(tmp_path, main, threads).pass_once()
    tid = _fixed(threads)[0]["id"]
    assert len(_bodies(threads, tid)) == 1

    # "daemon down": activity happens, then a fresh clock on the same state file
    _git(main, "checkout", "-q", "master")
    again = _clock(tmp_path, main, threads)
    rec = again.pass_once()
    assert rec["posted"][f"{SESSION}\t{main}"] == ["checkout"]
    assert len(_bodies(threads, tid)) == 2
    assert _clock(tmp_path, main, threads).pass_once()["posted"] == {}


def test_t6_closed_thread_is_not_reused(tmp_path, repo, threads):
    main = repo["main"]
    clock = _clock(tmp_path, main, threads)
    clock.pass_once()
    _git(main, "checkout", "-q", "-b", "feat")
    clock.pass_once()
    old = _fixed(threads)[0]["id"]
    threads.set_status(S.USER, old, "closed")
    _git(main, "checkout", "-q", "master")
    clock.pass_once()
    now = _fixed(threads)
    assert len(now) == 1 and now[0]["id"] != old
    assert len(_bodies(threads, old)) == 1


def test_t7_off_and_defaults(tmp_path, repo, threads):
    rec = _clock(tmp_path, repo["main"], threads, cfg={"git_activity_clock": False}).pass_once()
    assert rec["skipped"] == "git_activity_clock is off"
    assert cfg_store.DAEMON_DEFAULTS["git_activity_clock"] is True
    assert cfg_store.DAEMON_DEFAULTS["git_activity_interval"] == 30.0
    assert G.config({"git_activity_interval": -1})["interval"] == G.TICK
