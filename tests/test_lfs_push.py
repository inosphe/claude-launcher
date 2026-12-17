"""LFS objects reach the server before the ref does (claunch-r1mxf).

``milestone publish`` pushed with ``--no-verify``, so git-lfs's pre-push hook
never uploaded anything and a pushed commit's LFS bodies stayed in the local
store (shelter-zero-2, th-40922e). Each push site now calls
:func:`lfs_push.ensure_objects` first: a tree without ``filter=lfs`` pays one
``git grep``; an LFS tree has its changed objects uploaded by oid, and a
failed upload pushes no ref.

The fake tests replace only the ``git lfs`` calls (``lfs_push._run`` for
argv starting with ``lfs``); the real-git-lfs tests skip when git-lfs is not
installed.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import lfs_push, milestone, prflow, reposync
from test_milestone import PLANNER, git

BRANCH = PLANNER["integration_branch"]
OID_A = "a" * 64
OID_B = "b" * 64


def _lfs_installed() -> bool:
    if shutil.which("git") is None:
        return False
    return subprocess.run(["git", "lfs", "version"], capture_output=True).returncode == 0


needs_lfs = pytest.mark.skipif(not _lfs_installed(), reason="git-lfs is not installed")


def _commit(cwd: Path, name: str, body: str, msg: str) -> str:
    (cwd / name).write_text(body, encoding="utf-8")
    git(cwd, "add", name)
    git(cwd, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg)
    return git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def remote_and_clone(tmp_path):
    """A bare ``origin`` with ``master`` and a worker clone on ``scope/s1``."""
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(bare)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True,
                   capture_output=True)
    git(work, "checkout", "-q", "-b", "master")
    _commit(work, "base.txt", "base\n", "base")
    git(work, "push", "-q", "origin", "master")
    git(work, "checkout", "-q", "-b", "scope/s1")
    planner = {**PLANNER, "repo": str(work)}
    return SimpleNamespace(bare=bare, work=work, planner=planner)


class FakeLfs:
    """Answers every ``git lfs ...`` call of :mod:`lfs_push`; other git calls
    run for real. ``calls`` records ``(argv, stdin)`` in order."""

    def __init__(self, monkeypatch, *, version=0, ls="", push=0, push_err="",
                 media=None, present=None, fetch_brings=()):
        self.calls = []
        self.version, self.ls, self.push, self.push_err = version, ls, push, push_err
        self.media, self.fetch_brings = media, set(fetch_brings)
        oids = [ln.split(" ", 1)[0] for ln in ls.splitlines() if ln.strip()]
        for oid in (oids if present is None else present):
            self.put(oid)
        real = lfs_push._run

        def fake(cwd, args, *, timeout, stdin=None, env=None):
            if args[0] != "lfs":
                return real(cwd, args, timeout=timeout, stdin=stdin, env=env)
            self.calls.append((list(args), stdin, timeout))
            sub = args[1]
            if sub == "version":
                return subprocess.CompletedProcess(args, self.version, "git-lfs/fake\n",
                                                   "not a git command" * bool(self.version))
            if sub == "ls-files":
                return subprocess.CompletedProcess(args, 0, self.ls, "")
            if sub == "env":
                return subprocess.CompletedProcess(args, 0, f"LocalMediaDir={self.media}\n", "")
            if sub == "fetch":
                for oid in self.fetch_brings:
                    self.put(oid)
                return subprocess.CompletedProcess(args, 0, "", "")
            if sub == "push":
                return subprocess.CompletedProcess(args, self.push, "", self.push_err)
            raise AssertionError(f"unexpected git lfs {args}")

        monkeypatch.setattr(lfs_push, "_run", fake)

    def put(self, oid):
        d = Path(self.media) / oid[:2] / oid[2:4]
        d.mkdir(parents=True, exist_ok=True)
        (d / oid).write_text("body", encoding="utf-8")

    def subs(self):
        return [argv[1] for argv, _, _ in self.calls]


def _lfs_tree(work: Path) -> str:
    """Commit a ``.gitattributes`` naming ``filter=lfs`` (plain files: the
    fake answers every git-lfs question)."""
    (work / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n",
                                         encoding="utf-8")
    git(work, "add", ".gitattributes")
    return _commit(work, "a.bin", "pointer\n", "lfs file")


def _remote_has(bare: Path, ref: str) -> bool:
    return subprocess.run(["git", "-C", str(bare), "rev-parse", "--verify", "-q", ref],
                          capture_output=True).returncode == 0


# --------------------------------------------------------------------------- #
# lfs_push.ensure_objects
# --------------------------------------------------------------------------- #

def test_a_tree_without_lfs_attributes_never_calls_git_lfs(remote_and_clone, monkeypatch):
    r = remote_and_clone
    sha = _commit(r.work, "s1.txt", "x\n", "plain")
    fake = FakeLfs(monkeypatch)
    assert lfs_push.ensure_objects(str(r.work), "origin", sha) == {"lfs": False}
    assert fake.calls == []


def test_the_oids_go_on_stdin_once_each_with_the_merge_base(remote_and_clone, monkeypatch):
    r = remote_and_clone
    sha = _lfs_tree(r.work)
    base = git(r.work, "rev-parse", "origin/master")
    fake = FakeLfs(monkeypatch, ls=f"{OID_A} * a.bin\n{OID_B} - b.bin\n{OID_A} * c.bin\n",
                   media=r.work.parent / "media")
    out = lfs_push.ensure_objects(str(r.work), "origin", sha,
                                  base_refs=("refs/remotes/origin/scope/s1",
                                             "refs/remotes/origin/master"),
                                  timeout=77)
    assert out == {"lfs": True, "base": base, "oids": 2}
    assert fake.subs() == ["version", "ls-files", "env", "push"]
    assert fake.calls[1][0] == ["lfs", "ls-files", "-l", base, sha]
    argv, stdin, timeout = fake.calls[3]
    assert argv == ["lfs", "push", "--object-id", "--stdin", "origin"]
    assert stdin == f"{OID_A}\n{OID_B}\n" and timeout == 77


def test_without_a_tracking_ref_the_whole_tree_is_listed(remote_and_clone, monkeypatch):
    r = remote_and_clone
    sha = _lfs_tree(r.work)
    fake = FakeLfs(monkeypatch, ls="")
    out = lfs_push.ensure_objects(str(r.work), "origin", sha,
                                  base_refs=("refs/remotes/origin/nope",))
    assert out == {"lfs": True, "base": "", "oids": 0}
    assert fake.calls[1][0] == ["lfs", "ls-files", "-l", sha]
    assert "push" not in fake.subs()


def test_a_body_missing_here_is_fetched_by_its_path_first(remote_and_clone, monkeypatch):
    r = remote_and_clone
    sha = _lfs_tree(r.work)
    fake = FakeLfs(monkeypatch, ls=f"{OID_A} * a.bin\n{OID_B} - dir/b c.bin\n",
                   media=r.work.parent / "media", present=[OID_A], fetch_brings=[OID_B])
    out = lfs_push.ensure_objects(str(r.work), "origin", sha)
    assert out["fetched"] == 1 and out["oids"] == 2
    assert fake.subs() == ["version", "ls-files", "env", "fetch", "push"]
    assert fake.calls[3][0] == ["lfs", "fetch", "origin", sha, "-I", "dir/b c.bin"]
    # the push still names every oid: the server skips the ones it holds
    assert fake.calls[4][1] == f"{OID_A}\n{OID_B}\n"


def test_a_body_on_neither_side_fails_naming_oid_and_path(remote_and_clone, monkeypatch):
    r = remote_and_clone
    sha = _lfs_tree(r.work)
    fake = FakeLfs(monkeypatch, ls=f"{OID_A} * a.bin\n{OID_B} - b.bin\n",
                   media=r.work.parent / "media", present=[OID_A])
    with pytest.raises(lfs_push.LfsPushError,
                       match=f"neither in the local store nor on origin: {OID_B} \\(b.bin\\)"):
        lfs_push.ensure_objects(str(r.work), "origin", sha)
    assert "push" not in fake.subs()


def test_include_lists_are_split_and_skip_comma_paths(monkeypatch):
    monkeypatch.setattr(lfs_push, "INCLUDE_CHUNK", 12)
    assert lfs_push._chunks(["aaaa", "bbbb", "cc,dd", "eeee"]) == ["aaaa,bbbb", "eeee"]


def test_lfs_attributes_without_git_lfs_is_a_clear_failure(remote_and_clone, monkeypatch):
    r = remote_and_clone
    sha = _lfs_tree(r.work)
    FakeLfs(monkeypatch, version=1)
    with pytest.raises(lfs_push.LfsPushError, match="git-lfs is not installed"):
        lfs_push.ensure_objects(str(r.work), "origin", sha)


def test_upload_timeout_is_never_shorter_than_the_floor():
    assert lfs_push.upload_timeout(None) is None
    assert lfs_push.upload_timeout(120) == lfs_push.MIN_UPLOAD_TIMEOUT
    assert lfs_push.upload_timeout(99999) == 99999


# --------------------------------------------------------------------------- #
# milestone.publish
# --------------------------------------------------------------------------- #

def test_publish_uploads_lfs_objects_before_the_ref(remote_and_clone, monkeypatch):
    r = remote_and_clone
    sha = _lfs_tree(r.work)
    order = []
    fake = FakeLfs(monkeypatch, ls=f"{OID_A} * a.bin\n", media=r.work.parent / "media")
    real_git = milestone._git

    def spy(cwd, *args, check=True):
        if args and args[0] == "push":
            order.append(("git push", list(fake.subs())))
        return real_git(cwd, *args, check=check)

    monkeypatch.setattr(milestone, "_git", spy)
    out = milestone.publish(r.planner, str(r.work), "scope/s1")
    assert order == [("git push", ["version", "ls-files", "env", "push"])]
    base = git(r.work, "rev-parse", "origin/master")
    assert out["lfs"] == {"lfs": True, "base": base, "oids": 1}
    assert out["sha"] == sha
    # publish's own git push has no timeout, so the upload has none either
    assert fake.calls[3][2] is None


def test_a_failed_upload_pushes_no_ref(remote_and_clone, monkeypatch):
    r = remote_and_clone
    _lfs_tree(r.work)
    FakeLfs(monkeypatch, ls=f"{OID_A} * a.bin\n", push=2, push_err="batch refused: 403",
            media=r.work.parent / "media")
    with pytest.raises(milestone.MilestoneError, match="batch refused: 403"):
        milestone.publish(r.planner, str(r.work), "scope/s1")
    assert not _remote_has(r.bare, "refs/heads/scope/s1")


def test_publish_of_a_plain_repository_is_unchanged(remote_and_clone, monkeypatch):
    r = remote_and_clone
    sha = _commit(r.work, "s1.txt", "x\n", "plain")
    fake = FakeLfs(monkeypatch)
    out = milestone.publish(r.planner, str(r.work), "scope/s1")
    assert out["lfs"] == {"lfs": False} and out["sha"] == sha
    assert fake.calls == []
    assert _remote_has(r.bare, "refs/heads/scope/s1")


# --------------------------------------------------------------------------- #
# the other push sites: an upload failure stops the ref push
# --------------------------------------------------------------------------- #

def _refuse(monkeypatch):
    def boom(*a, **k):
        raise lfs_push.LfsPushError("upload refused")
    monkeypatch.setattr(lfs_push, "ensure_objects", boom)


def test_prflow_push_stops_on_an_upload_failure(remote_and_clone, monkeypatch):
    r = remote_and_clone
    sha = _commit(r.work, "s1.txt", "x\n", "plain")
    from claude_launcher import local_sync
    monkeypatch.setattr(local_sync, "require_pr", lambda *a, **k: None)
    _refuse(monkeypatch)
    with pytest.raises(prflow.PrError, match="upload refused"):
        prflow.push(str(r.work), "origin", sha, "feature/x")
    assert not _remote_has(r.bare, "refs/heads/feature/x")


def test_reposync_pushes_stop_on_an_upload_failure(remote_and_clone, monkeypatch):
    r = remote_and_clone
    sha = _commit(r.work, "s1.txt", "x\n", "plain")
    from claude_launcher import local_sync
    monkeypatch.setattr(local_sync, "require_pr", lambda *a, **k: None)
    _refuse(monkeypatch)
    plan = SimpleNamespace(repo=str(r.work), remote="origin", branch="sync/x")
    with pytest.raises(reposync.SyncError, match="upload refused"):
        reposync._push(plan, sha)
    git(r.work, "branch", "shared-x", sha)
    with pytest.raises(reposync.SyncError, match="upload refused"):
        reposync.publish_branch(str(r.work), "origin", "shared-x", "m1")
    assert git(r.bare, "for-each-ref", "--format=%(refname)") == "refs/heads/master"


def test_milestone_land_pr_push_stops_on_an_upload_failure():
    # the PR branch push sits behind the board and forge; the call is checked
    # in the source so the ordering cannot drift from the publish path
    import inspect
    src = inspect.getsource(milestone)
    at = src.index('_git(worktree, "push", "--quiet", remote, f"{head}:refs/heads/{branch}")')
    assert "lfs_push.ensure_objects(worktree, remote, head" in src[at - 600:at]


# --------------------------------------------------------------------------- #
# real git-lfs
# --------------------------------------------------------------------------- #

def _lfs_clone(r) -> str:
    git(r.work, "lfs", "install", "--local")
    git(r.work, "lfs", "track", "*.bin")
    git(r.work, "add", ".gitattributes")
    return _commit(r.work, "a.bin", "real lfs body\n", "lfs file")


def _oid(work: Path, sha: str, name: str) -> str:
    for line in git(work, "lfs", "ls-files", "-l", sha).splitlines():
        if line.endswith(" " + name):
            return line.split(" ", 1)[0]
    raise AssertionError(f"{name} is not an LFS file at {sha}")


def _on_server(bare: Path, oid: str) -> bool:
    return (bare / "lfs" / "objects" / oid[:2] / oid[2:4] / oid).is_file()


@needs_lfs
def test_real_publish_puts_the_object_on_the_server(remote_and_clone):
    r = remote_and_clone
    sha = _lfs_clone(r)
    oid = _oid(r.work, sha, "a.bin")
    out = milestone.publish(r.planner, str(r.work), "scope/s1")
    assert out["lfs"]["oids"] == 1
    assert _on_server(r.bare, oid)


@needs_lfs
def test_real_publish_fills_an_object_a_hookless_push_left_behind(remote_and_clone):
    """The hook (and ``git lfs push <remote> <ref>``) skips objects of commits
    a tracking ref reaches; publish names them by oid against the integration
    branch's own remote tip, so the gap is filled."""
    r = remote_and_clone
    git(r.work, "checkout", "-q", "-b", BRANCH, "master")
    milestone.publish(r.planner, str(r.work), BRANCH, integration=True)
    sha = _lfs_clone(r)
    oid = _oid(r.work, sha, "a.bin")
    git(r.work, "push", "-q", "--no-verify", "origin", f"{sha}:refs/heads/scope/hookless")
    assert not _on_server(r.bare, oid)
    out = milestone.publish(r.planner, str(r.work), BRANCH, integration=True)
    assert out["lfs"]["oids"] == 1
    assert _on_server(r.bare, oid)


def _drop_body(work: Path, oid: str) -> None:
    store = Path(git(work, "rev-parse", "--git-common-dir"))
    if not store.is_absolute():
        store = work / store
    (store / "lfs" / "objects" / oid[:2] / oid[2:4] / oid).unlink()


@needs_lfs
def test_real_body_missing_here_but_on_the_server_is_fetched_and_passes(remote_and_clone):
    r = remote_and_clone
    sha = _lfs_clone(r)
    oid = _oid(r.work, sha, "a.bin")
    # the object reaches the server under another branch first
    git(r.work, "lfs", "push", "--object-id", "origin", oid)
    _drop_body(r.work, oid)
    out = milestone.publish(r.planner, str(r.work), "scope/s1")
    assert out["lfs"]["fetched"] == 1
    assert _remote_has(r.bare, "refs/heads/scope/s1")


@needs_lfs
def test_real_body_on_neither_side_fails_and_pushes_no_ref(remote_and_clone):
    r = remote_and_clone
    sha = _lfs_clone(r)
    oid = _oid(r.work, sha, "a.bin")
    _drop_body(r.work, oid)
    with pytest.raises(milestone.MilestoneError, match=f"{oid} \\(a.bin\\)"):
        milestone.publish(r.planner, str(r.work), "scope/s1")
    assert not _remote_has(r.bare, "refs/heads/scope/s1")
    assert not _on_server(r.bare, oid)

def test_pool_prepare_stops_on_an_upload_failure(remote_and_clone, monkeypatch):
    from claude_launcher.daemon import pool_scheduler
    r = remote_and_clone
    sha = _commit(r.work, "s1.txt", "x\n", "plain")
    tree = git(r.work, "rev-parse", f"{sha}^{{tree}}")
    sched = pool_scheduler.PoolScheduler(
        None, SimpleNamespace(path=str(r.work.parent / "pool" / "pool.json")),
        config=lambda: {**pool_scheduler.settings({}), "push_timeout": 30.0})
    _refuse(monkeypatch)
    info = {"toplevel": str(r.work), "ref": {"commit": sha, "tree": tree}}
    with pytest.raises(pool_scheduler.Refused, match="upload refused"):
        sched.prepare(info, "job-1")
    assert git(r.bare, "for-each-ref", "--format=%(refname)") == "refs/heads/master"


def test_pool_prepare_uploads_to_the_workspaces_pool_remote(remote_and_clone, monkeypatch):
    """The objects go to the remote the pool ref goes to: a workspace whose
    ``pool_remotes`` entry names ``mirror`` uploads there, not to origin."""
    from claude_launcher.daemon import pool_scheduler
    r = remote_and_clone
    mirror = r.work.parent / "mirror.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(mirror)], check=True)
    git(r.work, "remote", "add", "mirror", str(mirror))
    sha = _commit(r.work, "s1.txt", "x\n", "plain")
    tree = git(r.work, "rev-parse", f"{sha}^{{tree}}")
    sched = pool_scheduler.PoolScheduler(
        None, SimpleNamespace(path=str(r.work.parent / "pool" / "pool.json")),
        config=lambda: {**pool_scheduler.settings({}), "push_timeout": 30.0,
                        "remotes": {"ws1": "mirror"}})
    monkeypatch.setattr(sched, "workspace_of", lambda top: "ws1")
    seen = []

    def record(cwd, remote, commit, **kw):
        seen.append((remote, commit, kw.get("base_refs")))
        return {"lfs": False}
    monkeypatch.setattr(lfs_push, "ensure_objects", record)
    info = {"toplevel": str(r.work), "ref": {"commit": sha, "tree": tree}}
    sched.prepare(info, "job-1")
    assert [(rm, c) for rm, c, _ in seen] == [("mirror", sha)]
    assert all(ref.startswith("refs/remotes/mirror/") for ref in seen[0][2])
    assert git(r.bare, "for-each-ref", "--format=%(refname)") == "refs/heads/master"
    assert git(mirror, "for-each-ref", "--format=%(refname)").startswith("refs/claunch/pool/")
