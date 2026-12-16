from __future__ import annotations

import ast
import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import delayed_sweep as mod, test_window
from claude_launcher.daemon.delayed_sweep import Clock
from claude_launcher.daemon import delayed_sweep as daemon_sweep, instance_manifest as im, paths

TOOL = Path(__file__).resolve().parents[1] / "tools" / "sweep.py"
#: The queue tool's module inside the package (claunch-sr6ex).
QUEUE_MODULE = daemon_sweep.QUEUE_MODULE


@pytest.fixture(autouse=True)
def isolated_instance_paths(tmp_path, monkeypatch):
    monkeypatch.setenv(paths.INSTANCE_BASE_ENV, str(tmp_path / ".home"))
    monkeypatch.setenv(paths.INSTANCE_ENV, "")


def git(repo, *args):
    return mod.git(repo, *args)


def _build_repo(path):
    for args in (("init", "-q"), ("config", "user.email", "test@example.com"),
                 ("config", "user.name", "test")):
        git(path, *args)
    (path / "base").write_text("base")
    git(path, "add", ".")
    git(path, "commit", "-qm", "base")
    git(path, "branch", "-M", "master")


@pytest.fixture
def repo(tmp_path, repo_template):
    return repo_template("delayed-sweep", _build_repo, tmp_path / "repo")


def _ident(kind):
    """``name <email> <seconds> <offset>`` as git would write it for this
    repository: the environment over the repository's own config, which
    ``_build_repo`` sets to test/test@example.com (claunch-mwr5d)."""
    name = os.environ.get(f"GIT_{kind}_NAME", "test")
    email = os.environ.get(f"GIT_{kind}_EMAIL", "test@example.com")
    return f"{name} <{email}> {int(time.time())} {time.strftime('%z')}"


def _write_commit(gitdir, tree, parents, message):
    """Store one commit as a loose object and return its sha."""
    import hashlib
    import zlib
    body = "".join([f"tree {tree}\n", *(f"parent {p}\n" for p in parents),
                    f"author {_ident('AUTHOR')}\n", f"committer {_ident('COMMITTER')}\n",
                    f"\n{message}\n"]).encode()
    raw = b"commit %d\0" % len(body) + body
    sha = hashlib.sha1(raw).hexdigest()
    path = gitdir / "objects" / sha[:2] / sha[2:]
    if not path.exists():
        path.parent.mkdir(exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(zlib.compress(raw))
        os.replace(tmp, path)
    return sha


def _write_ref(gitdir, ref, sha):
    path = gitdir / ref
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".lock")
    tmp.write_text(sha + "\n")
    os.replace(tmp, path)


def _merge_porcelain(repo, name):
    git(repo, "switch", "-qc", name)
    (repo / name).write_text(name)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", name)
    tip = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "master")
    git(repo, "merge", "--no-ff", "-qm", "merge " + name, name)
    return git(repo, "rev-parse", "HEAD"), tip


def merge(repo, name):
    """Branch ``name`` off master with one file and merge it back with
    ``--no-ff``; return (merge sha, branch tip).

    Two git children instead of seven (claunch-mwr5d): ``add .`` and
    ``write-tree`` make the tree from the index exactly as ``commit`` did
    (anything else the test left in the work tree rides along, as before);
    the branch commit and the merge commit (parents master and the branch,
    the same tree) are written here as loose objects, and both refs as loose
    ref files. The index already holds that tree and HEAD stays on master,
    so the checkout ends where ``switch master`` + ``merge`` left it. Any
    state this does not cover -- HEAD off master, master only in
    packed-refs, the branch name taken -- takes the porcelain path instead.
    """
    gitdir = Path(repo) / ".git"
    master = gitdir / "refs" / "heads" / "master"
    branch = gitdir / "refs" / "heads" / name
    if ((gitdir / "HEAD").read_text().strip() != "ref: refs/heads/master"
            or not master.is_file() or branch.exists()):
        return _merge_porcelain(repo, name)
    base = master.read_text().strip()
    (repo / name).write_text(name)
    git(repo, "add", ".")
    tree = git(repo, "write-tree")
    tip = _write_commit(gitdir, tree, [base], name)
    sha = _write_commit(gitdir, tree, [base, tip], "merge " + name)
    _write_ref(gitdir, f"refs/heads/{name}", tip)
    _write_ref(gitdir, "refs/heads/master", sha)
    return sha, tip


#: tmpfs, where it exists: the queue commits once per write, and on this
#: machine's disk each commit's fsync is ~0.1 s -- measured, five merges and
#: their ``enqueue`` took 1.92 s with the database under ``tmp_path`` and
#: 0.37 s under ``/dev/shm``. Nothing here asserts durability across a power
#: loss, so where the bytes live is not what these tests are about.
_TMPFS = Path("/dev/shm")
_queue_dirs: dict = {}


@pytest.fixture(autouse=True)
def _queue_dir(tmp_path):
    """The directory ``queue(tmp_path)`` keeps its database in: a directory of
    this test's own on tmpfs (named for the session, removed afterwards), or
    ``tmp_path`` itself where there is no tmpfs (Windows)."""
    if not (_TMPFS.is_dir() and os.access(_TMPFS, os.W_OK)):
        yield tmp_path
        return
    import shutil
    import tempfile

    owner = os.environ.get("CLAUNCH_SESSION") or "pytest"
    path = Path(tempfile.mkdtemp(dir=str(_TMPFS), prefix=f"{owner}-sweepq-"))
    _queue_dirs[tmp_path] = path
    try:
        yield path
    finally:
        _queue_dirs.pop(tmp_path, None)
        shutil.rmtree(path, ignore_errors=True)


def queue(where):
    """A queue whose database is ``jobs.sqlite3`` in ``where`` -- the test's
    ``tmp_path`` or a directory beneath it -- moved to the same place under
    the test's queue directory (``_queue_dir``). A test that names the file
    again reads it back as ``q.database``."""
    for base, fast in _queue_dirs.items():
        if where == base or base in where.parents:
            where = fast / where.relative_to(base)
            where.mkdir(parents=True, exist_ok=True)
            break
    return mod.Queue(where / "jobs.sqlite3")


def enqueue(q, repo, name, issue=None):
    sha, tip = merge(repo, name)
    return q.enqueue(repo, sha, issue or name, "leader", TOOL), tip


def test_the_fixture_merge_writes_what_a_real_no_ff_merge_writes(tmp_path, repo_template):
    """``merge`` writes its commits itself (claunch-mwr5d); here it is held to
    git's own ``switch -c`` / ``commit`` / ``merge --no-ff`` on twin copies:
    the same trees, the same parent order, the same messages, a clean
    checkout on master, and a repository ``git fsck --strict`` accepts. The
    commit hashes are not compared: they carry author and committer times,
    which differ whenever the two runs straddle a second."""
    real = repo_template("delayed-sweep", _build_repo, tmp_path / "real")
    ours = repo_template("delayed-sweep", _build_repo, tmp_path / "ours")
    seen = {}
    for where, make in ((real, _merge_porcelain), (ours, merge)):
        (where / "left-behind").write_text("a test's own file rides along")
        shas = [make(where, n) for n in ("a", "b")]
        seen[where] = {
            "trees": [git(where, "rev-parse", f"{ref}^{{tree}}")
                      for ref in ("master", "master^1", "refs/heads/a", "refs/heads/b")],
            "parents": [git(where, "rev-parse", f"master^{i}") for i in (1, 2)],
            "messages": [git(where, "show", "-s", "--format=%B", ref)
                         for ref in ("master", "refs/heads/b")],
            "head": git(where, "symbolic-ref", "HEAD"),
            "status": git(where, "status", "--porcelain"),
        }
        assert seen[where]["parents"] == [shas[0][0], shas[1][1]]
        assert git(where, "rev-parse", "master") == shas[1][0]
        assert subprocess.run(["git", "-C", str(where), "fsck", "--strict"],
                              capture_output=True).returncode == 0
    for key in ("trees", "messages", "head", "status"):
        assert seen[ours][key] == seen[real][key], key


def test_a_real_no_ff_merge_is_batched_like_the_fixture_merge(repo, tmp_path):
    """The queue run on merges git itself made (P4 of claunch-j27nu: the rest
    of this module enqueues ``merge``'s hand-written commits)."""
    q = queue(tmp_path)
    jobs = [q.enqueue(repo, _merge_porcelain(repo, n)[0], n, "leader", TOOL)
            for n in "abc"]
    claimed = q.claim(batch=(3, 3600))
    assert claimed["id"] == jobs[-1]["id"]
    assert [q.get(j["id"])["status"] for j in jobs[:-1]] == ["covered"] * 2
    assert git(repo, "rev-parse", claimed["ref"]) == jobs[-1]["sha"]


def test_each_merge_has_an_immutable_cumulative_checkpoint(repo, tmp_path):
    q = queue(tmp_path)
    first, _ = enqueue(q, repo, "a")
    second, _ = enqueue(q, repo, "b")
    assert git(repo, "rev-parse", first["ref"]) == first["sha"]
    assert git(repo, "rev-parse", second["ref"]) == second["sha"]
    assert git(repo, "ls-tree", "--name-only", first["ref"]).split() == ["a", "base"]
    assert git(repo, "ls-tree", "--name-only", second["ref"]).split() == ["a", "b", "base"]
    assert q.enqueue(repo, first["sha"], "a", "leader", TOOL)["id"] == first["id"]
    restored = mod.Queue(q.database)
    assert len(restored.status(repo)["jobs"]) == 2
    assert restored.claim()["id"] == first["id"]


def test_changed_checkpoint_ref_is_refused(repo, tmp_path):
    q = queue(tmp_path)
    first, _ = enqueue(q, repo, "a")
    second, _ = enqueue(q, repo, "b")
    git(repo, "update-ref", first["ref"], second["sha"])
    with pytest.raises(ValueError, match="ref moved"):
        q.enqueue(repo, first["sha"], "a", "leader", TOOL)


def checkpoint_gate(q, record):
    return subprocess.run(
        [sys.executable, str(TOOL.with_name("delayed_sweep.py")),
         "--database", str(q.database), "check-enqueued", "--env", "CHECKPOINT_RECORD"],
        env={**os.environ, "CHECKPOINT_RECORD": json.dumps(record)},
        capture_output=True, text=True,
    )


def test_checkpoint_gate_checks_the_reported_master_and_merge_second_parent(repo, tmp_path):
    q = queue(tmp_path)
    job, tip = enqueue(q, repo, "a")
    item = {"issue": "a", "tip": tip, "merge_sha": job["sha"]}
    record = {"repo": str(repo), "master": job["sha"], "merges": [item]}
    merge(repo, "b")  # master may advance between integration and the gate
    assert checkpoint_gate(q, record).returncode == 0
    result = checkpoint_gate(q, {**record, "master": "master"})
    assert result.returncode == 2
    assert "full commit SHA" in result.stderr
    result = checkpoint_gate(q, {**record, "merges": [{**item, "tip": job["sha"]}]})
    assert result.returncode == 2
    assert "second parent" in result.stderr


def gate(q, action, record, *extra):
    return subprocess.run(
        [sys.executable, str(TOOL.with_name("delayed_sweep.py")),
         "--database", str(q.database), action, "--json", json.dumps(record), *extra],
        capture_output=True, text=True)


def bundle(repo, tmp_path):
    """One branch merged once, carrying two issues: the incident of gds6 run 20261013-173755."""
    q = queue(tmp_path)
    job, tip = enqueue(q, repo, "a", issue="x.6")
    rows = [{"issue": "x.6", "tip": tip, "merge_sha": job["sha"]},
            {"issue": "x.5", "tip": tip, "merge_sha": job["sha"]}]
    return q, job, tip, rows


def test_two_issue_merge_still_fails_the_hard_gate_and_classifies_as_mismatch(repo, tmp_path):
    q, job, tip, rows = bundle(repo, tmp_path)
    record = {"repo": str(repo), "master": job["sha"], "merges": rows}
    assert checkpoint_gate(q, record).returncode == 2  # the ownership check is intentional
    result = gate(q, "check-enqueued", record, "--classify")
    assert result.returncode == 2
    out = json.loads(result.stdout)
    assert out["class"] == "mismatch"
    assert [r["kind"] for r in out["rows"]] == ["ok", "mismatch"]
    # the suggested regrouping keeps the job's own issue and passes the unchanged gate
    suggested = out["suggested"]
    assert suggested["merges"] == [{"issue": "x.6", "tip": tip, "merge_sha": job["sha"], "also": ["x.5"]}]
    assert suggested["master"] == job["sha"]
    assert checkpoint_gate(q, suggested).returncode == 0
    assert gate(q, "check-enqueued", suggested, "--classify").returncode == 0


def test_classify_conflict_missing_and_invalid_are_not_repaired_by_regrouping(repo, tmp_path):
    q, job, tip, rows = bundle(repo, tmp_path)
    # the job's own issue is not in the report: relabelling would hide a wrong attribution
    wrong = {"repo": str(repo), "merges": [{**rows[0], "issue": "other"}]}
    out = json.loads(gate(q, "check-enqueued", wrong, "--classify").stdout)
    assert out["class"] == "conflict" and "x.6" in out["rows"][0]["problem"]
    # a merge with no job is the old recovery path (enqueue the same SHA again)
    sha, tip2 = merge(repo, "b")
    out = json.loads(gate(q, "check-enqueued", {"repo": str(repo), "merges": [
        {"issue": "b", "tip": tip2, "merge_sha": sha}]}, "--classify").stdout)
    assert out["class"] == "missing"
    # a moved fixed ref or a wrong tip is not a reporting error
    out = json.loads(gate(q, "check-enqueued", {"repo": str(repo), "merges": [
        {**rows[0], "tip": job["sha"]}]}, "--classify").stdout)
    assert out["class"] == "invalid" and "second parent" in out["rows"][0]["problem"]
    other, _ = enqueue(q, repo, "c")
    git(repo, "update-ref", job["ref"], other["sha"])
    out = json.loads(gate(q, "check-enqueued", {"repo": str(repo), "merges": rows[:1]}, "--classify").stdout)
    assert out["class"] == "invalid" and "moved" in out["rows"][0]["problem"]
    assert q.status(repo)["jobs"][0]["issue"] == "x.6"  # classifying wrote nothing


def test_classify_never_creates_jobs_or_refs(repo, tmp_path):
    q, job, tip, rows = bundle(repo, tmp_path)
    before = (json.dumps(q.status(repo), sort_keys=True), git(repo, "for-each-ref"))
    gate(q, "check-enqueued", {"repo": str(repo), "merges": rows}, "--classify")
    assert before == (json.dumps(q.status(repo), sort_keys=True), git(repo, "for-each-ref"))


def test_check_merges_wants_one_row_per_merge_and_the_jobs_issue(repo, tmp_path):
    q, job, tip, rows = bundle(repo, tmp_path)
    result = gate(q, "check-merges", {"repo": str(repo), "merges": rows})
    assert result.returncode == 2 and "reported twice" in result.stderr
    ok = {"repo": str(repo), "merges": [{**rows[0], "also": ["x.5"]}]}
    assert gate(q, "check-merges", ok).returncode == 0
    result = gate(q, "check-merges", {"repo": str(repo), "merges": [{**rows[1], "also": []}]})
    assert result.returncode == 2 and "x.6" in result.stderr
    result = gate(q, "check-merges", {"repo": str(repo), "merges": [{**rows[0], "also": ["x.6"]}]})
    assert result.returncode == 2 and "also" in result.stderr
    # before the enqueue exists the gate owns that question, not this advisory check
    sha, tip2 = merge(repo, "b")
    assert gate(q, "check-merges", {"repo": str(repo), "merges": [
        {"issue": "b", "tip": tip2, "merge_sha": sha}]}).returncode == 0


def test_re_enqueue_under_another_issue_is_still_refused(repo, tmp_path):
    q, job, tip, rows = bundle(repo, tmp_path)
    with pytest.raises(ValueError, match="different verification issue"):
        q.enqueue(repo, job["sha"], "x.5", "leader", TOOL)


def test_checkpoint_gate_refuses_a_queued_merge_removed_from_master(repo, tmp_path):
    q = queue(tmp_path)
    job, tip = enqueue(q, repo, "a")
    git(repo, "reset", "--hard", job["sha"] + "^1")
    # Partial-batch failure reports have no master field; every merge must
    # still be contained in master and match its requested branch tip.
    result = checkpoint_gate(q, {"repo": str(repo), "merges": [
        {"issue": "a", "tip": tip, "merge_sha": job["sha"]}]})
    assert result.returncode == 2
    assert "not contained in master" in result.stderr


def test_pending_record_recovers_the_ref_before_claim(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    git(repo, "update-ref", "-d", job["ref"])
    with q.connect() as db:
        db.execute("UPDATE jobs SET status='pending' WHERE id=?", (job["id"],))
    assert mod.Queue(q.database).claim()["id"] == job["id"]
    assert git(repo, "rev-parse", job["ref"]) == job["sha"]


def test_a_failed_sweep_refuses_no_merge_and_holds_back_no_job(repo, tmp_path):
    # claunch-xavjh.4: a failure is a fix issue for a worker, not a pause.
    q = queue(tmp_path)
    bad, _ = enqueue(q, repo, "bad")
    queued, _ = enqueue(q, repo, "normal")
    q.finish(bad["id"], "failed", "receipt", "test_x failed")
    row = q.get(bad["id"])
    assert row["status"] == "failed" and row["notified"] == 0  # the leader is told
    assert q.admit(repo, "normal") is None
    assert q.status(repo)["pauses"] == []
    assert q.claim()["id"] == queued["id"]  # the backlog keeps running


def test_repair_and_release_say_the_pause_was_removed(repo, tmp_path):
    q = queue(tmp_path)
    bad, _ = enqueue(q, repo, "bad")
    q.finish(bad["id"], "failed", "receipt", "x")
    with pytest.raises(ValueError, match="claunch-xavjh.4"):
        q.repair(repo, bad["id"], "fix")
    with pytest.raises(ValueError, match="claunch-xavjh.4"):
        q.release(repo, bad["id"], "why")
    assert q.status(repo)["pauses"] == []


def test_a_pause_row_left_by_older_code_is_shown_and_ignored(repo, tmp_path):
    q = queue(tmp_path)
    bad, _ = enqueue(q, repo, "bad")
    other, _ = enqueue(q, repo, "other")
    q.finish(bad["id"], "failed", "receipt", "x")
    with q.connect() as db:
        db.execute("INSERT INTO pauses(common,job,repair_issue) VALUES (?,?,NULL)",
                   (q.common(repo), bad["id"]))
    assert q.status(repo)["pauses"][0]["job"] == bad["id"]  # still readable
    assert q.admit(repo, "other") is None
    assert q.claim()["id"] == other["id"]


def test_a_failure_of_a_sha_master_cannot_reach_is_not_measured_again(repo, tmp_path):
    q = queue(tmp_path)
    gone, _ = enqueue(q, repo, "gone")
    git(repo, "reset", "-q", "--hard", gone["sha"] + "^1")  # discarded after enqueue
    q.claim()
    q.finish(gone["id"], "failed", "receipt", "old conftest defect", auto_remeasure=True)
    row = q.get(gone["id"])
    assert row["status"] == "failed" and row["remeasures"] == 0
    assert q.status(repo)["pauses"] == []


@pytest.mark.parametrize("first_instance", ["", "review-a"])
def test_jobs_and_verdicts_are_shared_across_daemon_instances(repo, tmp_path, monkeypatch, first_instance):
    base = tmp_path / "shared-home"
    monkeypatch.setenv("CLAUDE_LAUNCHER_HOME", str(base))
    monkeypatch.setenv(paths.INSTANCE_BASE_ENV, str(base))
    monkeypatch.setenv(paths.INSTANCE_ENV, first_instance)
    first = mod.Queue()
    bad, _ = enqueue(first, repo, "bad")
    first.finish(bad["id"], "failed")
    # A named daemon may also have a different home in its manifest.
    monkeypatch.setenv("CLAUDE_LAUNCHER_HOME", str(tmp_path / "other-home"))
    monkeypatch.setenv(paths.INSTANCE_ENV, "review-b")
    second = mod.Queue()
    assert first.database == second.database == base / "daemon/delayed-sweeps.sqlite3"
    assert second.get(bad["id"])["status"] == "failed"
    ordinary, _ = enqueue(second, repo, "ordinary")
    assert first.claim()["id"] == ordinary["id"]


def test_only_the_originating_instance_delivers_the_result(repo, tmp_path, monkeypatch):
    monkeypatch.setenv(paths.INSTANCE_ENV, "review-a")
    q = queue(tmp_path)
    bad, _ = enqueue(q, repo, "bad")
    q.finish(bad["id"], "failed")
    notices = []
    async def deliver(notice):
        notices.append(notice)
        return True
    manager = SimpleNamespace(get=lambda owner: SimpleNamespace(exited=False, deliver=deliver))
    monkeypatch.setenv(paths.INSTANCE_ENV, "review-b")
    asyncio.run(Clock(manager, q).tick())
    assert not notices
    assert not q.get(bad["id"])["notified"]
    monkeypatch.setenv(paths.INSTANCE_ENV, "review-a")
    asyncio.run(Clock(manager, q).tick())
    assert len(notices) == 1
    assert bad["id"] in notices[0]
    assert q.get(bad["id"])["notified"]
    asyncio.run(Clock(manager, q).tick())
    assert len(notices) == 1


def test_a_failure_notice_names_the_revert_candidates(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    bad, _ = enqueue(q, repo, "bad")
    q.finish(bad["id"], "failed", "receipt", json.dumps(["FAILED tests/test_bad.py::t - x"]))
    notices = []
    async def deliver(notice):
        notices.append(notice)
        return True
    manager = SimpleNamespace(get=lambda owner: SimpleNamespace(exited=False, deliver=deliver))
    asyncio.run(Clock(manager, q).tick())
    assert "revert candidates" in notices[0] and bad["sha"][:12] in notices[0]


def test_retries_back_off_and_park_as_stuck_after_the_limit(repo, tmp_path, monkeypatch):
    # claunch-ersj2: a deterministic "no verdict" retried every 60 s for days,
    # and as the oldest rows those jobs were claimed ahead of every queued one.
    now = [1000.0]
    monkeypatch.setattr(mod.time, "time", lambda: now[0])
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    now[0] += 1  # claim order is created, then id: a tie would fall to the random id
    later, _ = enqueue(q, repo, "b")
    delays = []
    for attempt in range(1, mod.RETRY_LIMIT):
        assert q.claim()["id"] == job["id"]
        q.finish(job["id"], "retry", detail="sweep execution exit 3; no regression verdict")
        row = q.get(job["id"])
        assert row["status"] == "retry" and row["failures"] == attempt
        delays.append(row["available"] - now[0])
        if attempt == 1:
            # While it backs off, the queued job behind it is served.
            assert q.claim()["id"] == later["id"]
            q.finish(later["id"], "passed", "receipt")
        assert q.claim() is None
        now[0] = row["available"] + 1
    assert delays == [mod.retry_delay(n) for n in range(1, mod.RETRY_LIMIT)]
    assert delays[0] == 60.0 and delays == sorted(delays)
    assert q.claim()["id"] == job["id"]
    q.finish(job["id"], "retry", detail="exit 3")
    row = q.get(job["id"])
    assert row["status"] == "stuck"
    assert f"after {mod.RETRY_LIMIT} attempts" in row["detail"] and "exit 3" in row["detail"]
    now[0] += 10 ** 6
    assert q.claim() is None  # stuck is terminal until someone requeues it
    q.requeue(job["id"])
    assert q.get(job["id"])["failures"] == 0
    assert q.claim()["id"] == job["id"]


def test_the_owner_is_told_when_a_job_is_parked_as_stuck(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    with q.connect() as db:
        db.execute("UPDATE jobs SET failures=? WHERE id=?", (mod.RETRY_LIMIT - 1, job["id"]))
    q.finish(job["id"], "retry", detail="uv sync failed")
    notices = []
    async def deliver(notice):
        notices.append(notice)
        return True
    manager = SimpleNamespace(get=lambda owner: SimpleNamespace(exited=False, deliver=deliver))
    window = SimpleNamespace(status=lambda: {"holders": [{}]})
    asyncio.run(Clock(manager, q, window=window).tick())
    assert len(notices) == 1
    assert "status: stuck" in notices[0] and "uv sync failed" in notices[0]
    assert "requeue" in notices[0]


def test_cancel_drops_a_job_and_a_late_runner_result_keeps_the_cancel(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    done, _ = enqueue(q, repo, "b")
    assert q.claim()["id"] == job["id"]
    with pytest.raises(ValueError, match="reason"):
        q.cancel(job["id"], " ")
    q.cancel(job["id"], "repository has no pyproject.toml")
    q.finish(job["id"], "retry", detail="runner finished after the cancel")
    row = q.get(job["id"])
    assert row["status"] == "cancelled"
    assert row["detail"] == "cancelled: repository has no pyproject.toml"
    assert q.claim()["id"] == done["id"]
    q.finish(done["id"], "passed", "receipt")
    with pytest.raises(ValueError, match="verdict"):
        q.cancel(done["id"], "too late")
    with pytest.raises(ValueError, match="stuck or cancelled"):
        q.requeue(done["id"])


def test_cancel_and_requeue_from_the_command_line(repo, tmp_path):
    db = tmp_path / "jobs.sqlite3"
    q = mod.Queue(db)
    job, _ = enqueue(q, repo, "a")
    tool = TOOL.with_name("delayed_sweep.py")
    run = lambda *a: subprocess.run([sys.executable, str(tool), "--database", str(db), *a],
                                    capture_output=True, text=True)
    out = run("cancel", "--job", job["id"], "--reason", "operator")
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["status"] == "cancelled"
    out = run("requeue", "--job", job["id"])
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["status"] == "queued"


def test_cancel_failed_withdraws_a_failed_verdict_and_keeps_its_receipt(repo, tmp_path):
    """claunch-q4u3h: a failed job moves to cancelled with the reason in its
    detail; the receipt column and file stay, and the verdict is kept in
    history with the receipt path, the failure list and how many it named."""
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    receipt = tmp_path / "receipt.json"
    receipt.write_text('{"verdict": "failed"}', encoding="utf-8")
    failures = json.dumps(["FAILED tests/test_a.py::t - x", "FAILED tests/test_b.py::u - y"])
    assert q.claim()["id"] == job["id"]
    q.finish(job["id"], "failed", str(receipt), failures)
    with pytest.raises(ValueError, match="reason"):
        q.cancel(job["id"], " ", failed=True)
    q.cancel(job["id"], "measured on a broken conftest", failed=True)
    row = q.get(job["id"])
    assert row["status"] == "cancelled"
    assert row["detail"] == "cancelled (was failed): measured on a broken conftest"
    assert row["receipt"] == str(receipt)
    assert receipt.read_text(encoding="utf-8") == '{"verdict": "failed"}'
    last = json.loads(row["history"])[-1]
    assert last["status"] == "failed"
    assert last["receipt"] == str(receipt)
    assert last["detail"] == failures
    assert last["failed_tests"] == 2
    assert last["cancel_reason"] == "measured on a broken conftest"
    # Cancelled now: a second --failed is refused, and requeue still applies.
    with pytest.raises(ValueError, match="only a failed job"):
        q.cancel(job["id"], "again", failed=True)


def test_cancel_failed_counts_no_failures_when_the_detail_is_not_a_list(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.claim()
    q.finish(job["id"], "failed", "receipt", "test_x failed")
    q.cancel(job["id"], "operator", failed=True)
    last = json.loads(q.get(job["id"])["history"])[-1]
    assert last["failed_tests"] is None
    assert last["detail"] == "test_x failed"


def test_cancel_without_failed_names_the_option_for_a_failed_job(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.claim()
    q.finish(job["id"], "failed", "receipt", "x")
    with pytest.raises(ValueError, match=r"^job already has a verdict: failed; add --failed"):
        q.cancel(job["id"], "operator")
    assert q.get(job["id"])["status"] == "failed"


def test_cancel_failed_refuses_passed_covered_and_waiting_jobs(repo, tmp_path):
    q = queue(tmp_path)
    jobs = [enqueue(q, repo, n)[0] for n in "abc"]
    tip = q.claim(batch=(3, 3600))
    assert tip["id"] == jobs[-1]["id"]
    for member in jobs[:-1]:
        assert q.get(member["id"])["status"] == "covered"
        with pytest.raises(ValueError, match="not covered"):
            q.cancel(member["id"], "operator", failed=True)
    with pytest.raises(ValueError, match="not running"):
        q.cancel(tip["id"], "operator", failed=True)
    q.finish(tip["id"], "passed", "receipt")
    for j in jobs:
        with pytest.raises(ValueError, match="not passed"):
            q.cancel(j["id"], "operator", failed=True)
        assert q.get(j["id"])["status"] == "passed"


def test_cancel_failed_leaves_the_members_of_a_failed_tip_covered(repo, tmp_path):
    q = queue(tmp_path)
    jobs = [enqueue(q, repo, n)[0] for n in "ab"]
    tip = q.claim(batch=(2, 3600))
    q.finish(tip["id"], "failed", "receipt", "x")
    q.cancel(tip["id"], "operator", failed=True)
    assert q.get(jobs[0]["id"])["status"] == "covered"
    assert q.get(jobs[0]["id"])["covered_by"] == tip["id"]


def test_cancel_failed_from_the_command_line(repo, tmp_path):
    db = tmp_path / "jobs.sqlite3"
    q = mod.Queue(db)
    job, _ = enqueue(q, repo, "a")
    q.claim()
    q.finish(job["id"], "failed", "receipt", "x")
    tool = TOOL.with_name("delayed_sweep.py")
    run = lambda *a: subprocess.run([sys.executable, str(tool), "--database", str(db), *a],
                                    capture_output=True, text=True)
    out = run("cancel", "--job", job["id"], "--reason", "operator")
    assert out.returncode != 0
    assert "--failed" in out.stdout + out.stderr
    out = run("cancel", "--job", job["id"], "--reason", "operator", "--failed")
    assert out.returncode == 0, out.stderr
    row = json.loads(out.stdout)
    assert row["status"] == "cancelled"
    assert row["detail"] == "cancelled (was failed): operator"
    assert row["receipt"] == "receipt"


def test_requeue_of_a_stuck_job_keeps_why_it_stuck(repo, tmp_path):
    """claunch-q4u3h.1: the attempts start over, the reason does not vanish."""
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    with q.connect() as db:
        db.execute("UPDATE jobs SET failures=? WHERE id=?", (mod.RETRY_LIMIT - 1, job["id"]))
    q.finish(job["id"], "retry", detail="uv sync failed")
    stuck = q.get(job["id"])
    assert stuck["status"] == "stuck"
    q.requeue(job["id"])
    row = q.get(job["id"])
    assert row["status"] == "queued" and row["failures"] == 0
    assert row["detail"] == f"requeued (was stuck): {stuck['detail']}"
    last = json.loads(row["history"])[-1]
    assert last["status"] == "stuck" and last["requeued"] is True
    assert last["detail"] == stuck["detail"]
    assert q.claim()["id"] == job["id"]


def test_requeue_of_a_cancelled_waiting_job_keeps_the_cancel_reason(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.cancel(job["id"], "operator")
    q.requeue(job["id"])
    row = q.get(job["id"])
    assert row["status"] == "queued" and row["failures"] == 0 and row["notified"] == 0
    assert row["detail"] == "requeued (was cancelled): cancelled: operator"
    assert row["receipt"] is None
    history = json.loads(row["history"])
    assert len(history) == 1
    assert history[0]["status"] == "cancelled" and history[0]["requeued"] is True
    assert history[0]["detail"] == "cancelled: operator" and history[0]["receipt"] is None
    assert q.claim()["id"] == job["id"]


def test_requeue_after_cancel_failed_keeps_the_receipt_and_both_records(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.claim()
    q.finish(job["id"], "failed", "receipt.json", json.dumps(["FAILED t"]))
    q.cancel(job["id"], "broken conftest", failed=True)
    q.requeue(job["id"])
    row = q.get(job["id"])
    assert row["status"] == "queued"
    assert row["receipt"] == "receipt.json"
    assert row["detail"] == "requeued (was cancelled): cancelled (was failed): broken conftest"
    withdrawn, requeued = json.loads(row["history"])[-2:]
    assert withdrawn["status"] == "failed" and withdrawn["cancel_reason"] == "broken conftest"
    assert requeued == {**requeued, "status": "cancelled", "receipt": "receipt.json",
                        "detail": "cancelled (was failed): broken conftest", "requeued": True}


def test_requeue_cuts_a_long_detail_and_keeps_it_whole_in_history(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.cancel(job["id"], "x" * 1000)
    q.requeue(job["id"])
    row = q.get(job["id"])
    assert row["detail"] == "requeued (was cancelled): " + ("cancelled: " + "x" * 1000)[:300]
    assert json.loads(row["history"])[-1]["detail"] == "cancelled: " + "x" * 1000


def test_operator_stop_with_requeue_leaves_the_stop_reason(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.claim()
    q.spawned(job["id"], 4242)
    monkeypatch.setattr(mod, "stop_runner", lambda pid: pid)
    q.operator_stop(job["id"], "later", requeue=True)
    row = q.get(job["id"])
    assert row["status"] == "queued"
    assert row["detail"] == "requeued (was cancelled): cancelled: later"


def test_a_queue_file_without_the_failures_column_is_upgraded(tmp_path):
    import sqlite3
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, repo TEXT NOT NULL, common TEXT NOT NULL, "
               "sha TEXT NOT NULL, ref TEXT NOT NULL, issue TEXT NOT NULL, owner TEXT NOT NULL, "
               "tool TEXT NOT NULL, python TEXT NOT NULL, command TEXT, "
               "origin TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL, "
               "priority INTEGER NOT NULL DEFAULT -1, created REAL NOT NULL, "
               "available REAL NOT NULL DEFAULT 0, pid INTEGER NOT NULL DEFAULT 0, "
               "attempts INTEGER NOT NULL DEFAULT 0, receipt TEXT, detail TEXT NOT NULL DEFAULT '', "
               "notified INTEGER NOT NULL DEFAULT 0, UNIQUE(common, sha))")
    db.commit()
    db.close()
    q = mod.Queue(path)
    with q.connect() as conn:
        assert "failures" in {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
        # The upgrade also records the schema generation, so the next open
        # of this file takes no write lock (claunch-flg0f.1).
        assert conn.execute("PRAGMA user_version").fetchone()[0] == mod.SCHEMA_VERSION


def test_an_up_to_date_queue_file_opens_without_a_write_lock(tmp_path):
    """Opening a migrated queue reads, it does not migrate (claunch-flg0f.1).

    Every reader builds its own ``Queue`` -- the web API once per request --
    and the ``CREATE``/``ALTER`` block is a write transaction. A poll that
    landed while another writer held the lock therefore failed with
    "database is locked". The up-to-date file must open while a write is in
    flight; the unversioned one blocks (the test would hang until sqlite's
    timeout) and then raises.
    """
    import sqlite3
    path = tmp_path / "jobs.sqlite3"
    mod.Queue(path)                       # creates it and records SCHEMA_VERSION
    holder = sqlite3.connect(path)
    try:
        holder.execute("BEGIN IMMEDIATE")  # RESERVED: readers still read
        started = time.monotonic()
        mod.Queue(path)
        assert time.monotonic() - started < 2.0
    finally:
        holder.rollback()
        holder.close()


def test_a_queue_file_without_the_remeasure_columns_is_upgraded(tmp_path):
    import sqlite3
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, repo TEXT NOT NULL, common TEXT NOT NULL, "
               "sha TEXT NOT NULL, ref TEXT NOT NULL, issue TEXT NOT NULL, owner TEXT NOT NULL, "
               "tool TEXT NOT NULL, python TEXT NOT NULL, command TEXT, "
               "origin TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL, "
               "priority INTEGER NOT NULL DEFAULT -1, created REAL NOT NULL, "
               "available REAL NOT NULL DEFAULT 0, pid INTEGER NOT NULL DEFAULT 0, "
               "attempts INTEGER NOT NULL DEFAULT 0, receipt TEXT, detail TEXT NOT NULL DEFAULT '', "
               "notified INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0, "
               "UNIQUE(common, sha))")
    db.commit()
    db.close()
    q = mod.Queue(path)
    with q.connect() as conn:
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
    assert {"remeasures", "history", "generation"} <= columns


def failed_on(q, repo, name="bad"):
    bad, _ = enqueue(q, repo, name)
    q.finish(bad["id"], "failed", "first receipt", "test_x failed")
    return bad


def test_remeasure_claims_the_failed_job_ahead_of_the_backlog(repo, tmp_path):
    q = queue(tmp_path)
    bad = failed_on(q, repo)
    other, _ = enqueue(q, repo, "other")
    q.remeasure(repo, bad["id"], "looks intermittent")
    job = q.get(bad["id"])
    assert job["status"] == "queued" and job["remeasures"] == 1 and job["priority"] == 0
    assert json.loads(job["history"])[0]["receipt"] == "first receipt"
    assert q.admit(repo, "normal") is None
    assert q.claim()["id"] == bad["id"]  # ahead of the already-merged backlog
    assert q.get(other["id"])["status"] == "queued"


def test_a_passing_remeasure_is_recorded_as_intermittent(repo, tmp_path):
    q = queue(tmp_path)
    bad = failed_on(q, repo)
    q.remeasure(repo, bad["id"], "looks intermittent")
    q.claim()
    q.finish(bad["id"], "passed", "green receipt")
    assert "remeasure passed; intermittent" in q.get(bad["id"])["detail"]
    assert q.status(repo)["pauses"] == []


def test_remeasures_stop_at_the_limit_and_a_failed_job_is_not_requeued(repo, tmp_path):
    q = queue(tmp_path)
    bad = failed_on(q, repo)
    for n in range(mod.REMEASURE_LIMIT + mod.AUTO_REMEASURE_LIMIT):
        q.remeasure(repo, bad["id"], f"measure {n}")
        q.claim()
        q.finish(bad["id"], "failed", "again", "test_x failed again")
    with pytest.raises(ValueError, match="limit"):
        q.remeasure(repo, bad["id"], "once more")
    with pytest.raises(ValueError, match="stuck or cancelled"):
        q.requeue(bad["id"])
    assert q.get(bad["id"])["status"] == "failed"
    assert q.status(repo)["pauses"] == []


def test_a_runner_failure_is_measured_again_before_it_is_reported(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.claim()
    q.finish(job["id"], "failed", "first receipt", "test_x failed", auto_remeasure=True)
    row = q.get(job["id"])
    assert row["status"] == "queued" and row["remeasures"] == 1 and row["notified"] == 1
    assert json.loads(row["history"])[0]["detail"] == "test_x failed"
    assert q.claim()["id"] == job["id"]
    q.finish(job["id"], "passed", "green receipt", auto_remeasure=True)
    row = q.get(job["id"])
    assert row["status"] == "passed" and "remeasure passed; intermittent" in row["detail"]
    assert q.status(repo)["pauses"] == []


def test_a_failure_that_repeats_is_reported_and_pauses_nothing(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    later, _ = enqueue(q, repo, "later")
    q.claim()
    q.finish(job["id"], "failed", "first receipt", "test_x failed", auto_remeasure=True)
    q.claim()
    q.finish(job["id"], "failed", "second receipt", "test_x failed", auto_remeasure=True)
    row = q.get(job["id"])
    assert row["status"] == "failed" and row["notified"] == 0 and row["receipt"] == "second receipt"
    assert q.status(repo)["pauses"] == []
    assert q.admit(repo, "normal") is None
    assert q.claim()["id"] == later["id"]


def test_suspects_are_the_merges_after_the_last_green_sweep_ranked_by_the_failing_tests(repo, tmp_path):
    q = queue(tmp_path)
    green, _ = enqueue(q, repo, "a")
    q.claim()
    q.finish(green["id"], "passed", "green receipt")
    other, _ = enqueue(q, repo, "other")
    (repo / "tests").mkdir(exist_ok=True)
    git(repo, "switch", "-q", "-c", "mod", "master")
    (repo / "mod.py").write_text("x = 1\n")
    (repo / "tests" / "test_mod.py").write_text("def test_mod():\n    pass\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "mod")
    git(repo, "switch", "-q", "master")
    git(repo, "merge", "--no-ff", "-qm", "merge mod", "mod")
    bad = q.enqueue(repo, git(repo, "rev-parse", "HEAD"), "mod", "leader", TOOL)
    later, _ = enqueue(q, repo, "later")
    failures = json.dumps(["FAILED tests/test_mod.py::test_mod - boom"])
    q.finish(bad["id"], "failed", "receipt", failures)
    found = q.suspects(bad["id"])
    assert found["base"] == green["sha"]
    assert [m["sha"] for m in found["suspects"]] == [bad["sha"], other["sha"]]
    assert found["suspects"][0]["meets_failing_tests"] == ["mod.py", "tests/test_mod.py"]
    assert found["suspects"][0]["issue"] == "mod" and found["suspects"][1]["meets_failing_tests"] == []
    assert [m["sha"] for m in found["after"]] == [later["sha"]]
    assert found["failing_tests"] == ["tests/test_mod.py"]


def test_suspects_without_a_green_sweep_are_the_latest_merges(repo, tmp_path):
    q = queue(tmp_path)
    first, _ = enqueue(q, repo, "a")
    second, _ = enqueue(q, repo, "b")
    q.claim()
    q.finish(second["id"], "failed", "receipt", "not a failure list")
    found = q.suspects(second["id"])
    assert found["base"] is None and found["failing_tests"] == []
    assert [m["sha"] for m in found["suspects"]] == [second["sha"], first["sha"]]


def test_a_failure_without_the_automatic_remeasure_is_reported_at_once(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.claim()
    q.finish(job["id"], "failed", "receipt", "test_x failed")
    assert q.get(job["id"])["status"] == "failed" and q.get(job["id"])["remeasures"] == 0
    assert q.status(repo)["pauses"] == []


def test_remeasure_refuses_what_is_not_a_failed_job(repo, tmp_path):
    q = queue(tmp_path)
    bad = failed_on(q, repo)
    other, _ = enqueue(q, repo, "other")
    with pytest.raises(ValueError, match="reason"):
        q.remeasure(repo, bad["id"], " ")
    with pytest.raises(ValueError, match="only a failed job"):
        q.remeasure(repo, other["id"], "why")
    with pytest.raises(ValueError, match="unknown"):
        q.remeasure(repo, "nope", "why")
    q.remeasure(repo, bad["id"], "why")
    with pytest.raises(ValueError, match="only a failed job"):
        q.remeasure(repo, bad["id"], "twice while queued")


def test_remeasure_from_the_command_line(repo, tmp_path):
    db = tmp_path / "jobs.sqlite3"
    q = mod.Queue(db)
    bad = failed_on(q, repo)
    tool = TOOL.with_name("delayed_sweep.py")
    out = subprocess.run([sys.executable, str(tool), "--database", str(db), "remeasure",
                          "--repo", str(repo), "--job", bad["id"], "--reason", "intermittent"],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["status"] == "queued"


def test_another_instance_runs_with_the_recorded_origin_without_duplication(repo, tmp_path, monkeypatch):
    base = tmp_path / "shared-home"
    home = tmp_path / "origin-home"
    monkeypatch.setenv("CLAUDE_LAUNCHER_HOME", str(home))
    monkeypatch.setenv(paths.INSTANCE_BASE_ENV, str(base))
    monkeypatch.setenv(paths.INSTANCE_ENV, "review-a")
    first = mod.Queue()
    job, _ = enqueue(first, repo, "a")
    expected_scratch = paths.session_scratch_dir("leader")
    monkeypatch.setenv("CLAUDE_LAUNCHER_HOME", str(tmp_path / "other-home"))
    monkeypatch.setenv(paths.INSTANCE_ENV, "review-b")
    seen = []
    async def launch(*args, **kwargs):
        seen.append((args, kwargs))
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    second = mod.Queue()
    asyncio.run(Clock(SimpleNamespace(), second).tick())
    args, kwargs = seen[0]
    assert args[0] == job["python"]
    assert args[-1] == str(expected_scratch)
    env = kwargs["env"]
    assert env[paths.INSTANCE_ENV] == "review-a"
    assert env[paths.INSTANCE_BASE_ENV] == str(base)
    assert env["CLAUDE_LAUNCHER_HOME"] == str(home)
    assert env["CLAUNCH_SCRATCH"] == str(expected_scratch)
    assert (expected_scratch / ("delayed-sweep-" + job["id"] + ".log")).exists()
    asyncio.run(Clock(SimpleNamespace(), first).tick())
    assert len(seen) == 1
    assert first.get(job["id"])["attempts"] == 1


def test_runner_env_drops_the_daemons_manifest_bookkeeping(repo, tmp_path, monkeypatch):
    # A named instance's daemon exports its manifest bookkeeping; the suite's
    # first cli.main() would undo it and put the pre-manifest home over the
    # test's throwaway one (claunch-egr6y).
    monkeypatch.setenv(paths.INSTANCE_ENV, "review-a")
    q = mod.Queue()
    enqueue(q, repo, "a")
    for name, value in ((im.APPLIED_ENV, "review-a"), (im.PORT_ENV, "8379"),
                        (im.PREV_ENV, '{"CLAUDE_LAUNCHER_HOME": null}')):
        monkeypatch.setenv(name, value)
    seen = []
    async def launch(*args, **kwargs):
        seen.append(kwargs)
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    asyncio.run(Clock(SimpleNamespace(), q).tick())
    env = seen[0]["env"]
    assert env[paths.INSTANCE_ENV] == "review-a"
    for name in (im.APPLIED_ENV, im.PREV_ENV, im.PORT_ENV):
        assert name not in env
    # It runs without a session, but the Window page names who it is for.
    assert "CLAUNCH_SESSION" not in env
    assert env[test_window.WINDOW_REQUESTED_BY_ENV] == "leader"


def test_runner_env_drops_the_daemons_interpreter_settings(repo, tmp_path, monkeypatch):
    # The free-threading daemon runs with PYTHON_GIL=0; the job's venv python is a
    # GIL build and dies in preinit if it inherits it (claunch-t9xko, claunch-jakfg).
    q = mod.Queue()
    enqueue(q, repo, "a")
    for name in im.INTERPRETER_ONLY_ENV:
        monkeypatch.setenv(name, "0")
    seen = []
    async def launch(*args, **kwargs):
        seen.append(kwargs)
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    asyncio.run(Clock(SimpleNamespace(), q).tick())
    assert im.INTERPRETER_ONLY_ENV and seen
    for name in im.INTERPRETER_ONLY_ENV:
        assert name not in seen[0]["env"]


def test_interrupted_runner_retries_but_live_runner_is_never_duplicated(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    assert q.claim()["id"] == job["id"]
    q.spawned(job["id"], os.getpid())
    assert mod.Queue(q.database).claim() is None
    with q.connect() as db:
        db.execute("UPDATE jobs SET pid=0,available=0 WHERE id=?", (job["id"],))
    # The dead runner is a failed attempt: counted and backed off like a reported retry.
    assert mod.Queue(q.database).claim() is None
    row = q.get(job["id"])
    assert (row["status"], row["failures"], row["detail"]) == ("retry", 1, "runner interrupted")
    assert row["available"] > time.time()
    with q.connect() as db:
        db.execute("UPDATE jobs SET available=0 WHERE id=?", (job["id"],))
    assert mod.Queue(q.database).claim()["id"] == job["id"]
    assert q.get(job["id"])["attempts"] == 2


def test_a_runner_that_never_starts_parks_the_job_as_stuck(repo, tmp_path):
    # claunch-jakfg: the daemon's PYTHON_GIL=0 killed every runner in preinit. The
    # reset did not count, so the job was claimed 2239 times and never reached a
    # verdict its watching session could end on.
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    for attempt in range(1, mod.RETRY_LIMIT + 1):
        assert q.claim()["id"] == job["id"]
        q.spawned(job["id"], 0)
        with q.connect() as db:
            db.execute("UPDATE jobs SET available=0 WHERE id=?", (job["id"],))
        assert q.claim() is None
        row = q.get(job["id"])
        if attempt < mod.RETRY_LIMIT:
            assert (row["status"], row["failures"]) == ("retry", attempt)
            with q.connect() as db:
                db.execute("UPDATE jobs SET available=0 WHERE id=?", (job["id"],))
    assert row["status"] == "stuck" and row["failures"] == mod.RETRY_LIMIT
    assert f"after {mod.RETRY_LIMIT} attempts" in row["detail"] and "runner interrupted" in row["detail"]
    assert row["notified"] == 0
    assert q.claim() is None


def test_a_remeasure_can_join_the_window_while_a_background_runner_is_alive(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    background, _ = enqueue(q, repo, "background")
    assert q.claim()["id"] == background["id"]
    q.spawned(background["id"], os.getpid())
    bad, _ = enqueue(q, repo, "bad")
    q.finish(bad["id"], "failed")
    q.remeasure(repo, bad["id"], "looks intermittent")  # priority 0
    launched = []
    async def launch(*args, **kwargs):
        launched.append(args)
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    manager = SimpleNamespace(get=lambda owner: SimpleNamespace(exited=True))
    window = SimpleNamespace(status=lambda: {"holders": [{"cls": "targeted"}], "queue": []})
    clock = Clock(manager, q, window=window)
    clock.runners.append(SimpleNamespace(pid=os.getpid(), returncode=None))
    asyncio.run(clock.tick())
    assert bad["id"] in launched[0]
    assert len(clock.runners) == 2  # the background runner is still held
    assert q.get(bad["id"])["status"] == "running"
    assert q.get(background["id"])["attempts"] == 1
    assert q.claim() is None  # never submit a duplicate live job


def test_a_failure_in_one_repository_does_not_stop_another_repository(repo, tmp_path):
    q = queue(tmp_path)
    bad, _ = enqueue(q, repo, "bad")
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(repo), str(other)], check=True)
    git(other, "config", "user.name", "test")
    git(other, "config", "user.email", "test@example.com")
    good, _ = enqueue(q, other, "independent")
    q.finish(bad["id"], "failed")
    assert q.admit(other, "next") is None
    assert q.claim()["id"] == good["id"]


def test_busy_window_leaves_background_work_in_the_durable_queue(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    window = SimpleNamespace(status=lambda: {"holders": [{"cls": "targeted"}], "queue": []})
    asyncio.run(Clock(SimpleNamespace(), q, window=window).tick())
    assert q.get(job["id"])["status"] == "queued"


def test_runner_tests_the_fixed_sha_after_master_moves_and_releases_checkout(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    merge(repo, "b")
    command = subprocess.list2cmdline([sys.executable, "-c", "print('3 passed in 0.1s')"])
    with q.connect() as db:
        db.execute("UPDATE jobs SET command=? WHERE id=?", (command, job["id"]))
    q.claim()
    grant = test_window.WindowGrant("sweep", "unit", 1, "inherited", 0, None, _owns=False)
    seen = []
    monkeypatch.setattr(test_window, "acquire", lambda cls, **kw: seen.append(kw) or grant)
    mod.run_one(q, job["id"], tmp_path / "scratch")
    result = q.get(job["id"])
    assert result["status"] == "passed", result
    receipt = json.loads(Path(result["receipt"]).read_text())
    assert receipt["commit"] == job["sha"]
    assert receipt["commit"] != git(repo, "rev-parse", "master")
    assert seen[0]["priority"] == -1
    assert not (tmp_path / "scratch" / ("delayed-sweep-" + job["id"]) / "1" / "checkout").exists()


def test_runner_never_turns_an_old_red_receipt_into_a_new_regression(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    with q.connect() as db:
        db.execute("UPDATE jobs SET command='unused' WHERE id=?", (job["id"],))
    q.claim()
    # The existing receipt is a real prior judgement. This attempt obtains no
    # window, so its infrastructure failure must stay retry, with no pause.
    # Use sweep's own receipt location rather than assuming its key algorithm.
    import importlib.util
    spec = importlib.util.spec_from_file_location("sweep_for_test", TOOL)
    sweep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sweep)
    path = sweep.receipt_path(repo, job["sha"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"commit": job["sha"], "started_at": "2000-01-01",
                                "counts": {"failed": 1}, "exit_code": 1}))
    def unavailable(*args, **kwargs):
        raise test_window.WindowUnavailable("timeout")
    monkeypatch.setattr(test_window, "acquire", unavailable)
    mod.run_one(q, job["id"], tmp_path / "scratch")
    assert q.get(job["id"])["status"] == "retry"
    assert not q.status(repo)["pauses"]


@pytest.mark.parametrize("setup_fails", [False, True])
def test_default_runner_prepares_snapshot_dependencies_before_testing(repo, tmp_path, monkeypatch, setup_fails):
    q = queue(tmp_path)
    # A Python project: the uv sync path is taken only with a pyproject.toml.
    (repo / "pyproject.toml").write_text("")
    job, _ = enqueue(q, repo, "a")
    tool = tmp_path / "snapshot_sweep.py"
    tool.write_text('''
import json
from datetime import datetime, timezone
from claude_launcher.delayed_sweep import git
def default_command(owner):
    return "uv run --no-sync pytest"
def receipt_path(repo, sha):
    return repo.parent / "receipt.json"
def cmd_run(args):
    assert ".venv" in args.command and "-m pytest" in args.command
    receipt_path(args.repo, "").write_text(json.dumps({
        "commit": git(args.repo, "rev-parse", "HEAD"),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "counts": {"passed": 3}}))
    return 0
def is_green(data):
    return data["counts"] == {"passed": 3}
''')
    with q.connect() as db:
        db.execute("UPDATE jobs SET tool=? WHERE id=?", (str(tool), job["id"]))
    (repo / ".git/info/exclude").write_text(".venv/\n")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(tmp_path / "foreign"))
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "foreign"))
    real_run = subprocess.run
    synced = []
    def run(args, **kwargs):
        if args[:2] == ["uv", "sync"]:
            synced.append(kwargs)
            assert args[2:] == ["--extra", "test"]
            assert "UV_PROJECT_ENVIRONMENT" not in kwargs["env"]
            assert "VIRTUAL_ENV" not in kwargs["env"]
            if setup_fails:
                raise subprocess.CalledProcessError(2, args)
            python = kwargs["cwd"] / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            python.parent.mkdir(parents=True)
            python.touch()
            return subprocess.CompletedProcess(args, 0)
        return real_run(args, **kwargs)
    monkeypatch.setattr(subprocess, "run", run)
    q.claim()
    mod.run_one(q, job["id"], tmp_path / "scratch")
    assert q.get(job["id"])["status"] == ("retry" if setup_fails else "passed")
    assert not q.status(repo)["pauses"]
    # a temporary checkout under the worktrees root (claunch-t9ska.12)
    assert synced[0]["cwd"].name.startswith("ds-")
    assert not synced[0]["cwd"].exists()


def test_clock_uses_a_daemon_owned_process_and_persists_its_pid(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    seen = []
    async def launch(*args, **kwargs):
        seen.append((args, kwargs))
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    monkeypatch.setenv("CLAUNCH_SESSION", "leader")
    monkeypatch.setenv(test_window.WINDOW_GRANT_ENV, "parent-grant")
    asyncio.run(Clock(SimpleNamespace(), q).tick())
    assert q.get(job["id"])["pid"] == os.getpid()
    env = seen[0][1]["env"]
    assert "CLAUNCH_SESSION" not in env
    assert test_window.WINDOW_GRANT_ENV not in env


def test_runner_env_has_no_empty_instance_and_always_a_git_identity(repo, tmp_path, monkeypatch):
    home = tmp_path / "bare-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in ("GIT_CONFIG_GLOBAL", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                 "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv(paths.INSTANCE_ENV, "")
    q = mod.Queue()
    enqueue(q, repo, "a")
    seen = []
    async def launch(*args, **kwargs):
        seen.append(kwargs["env"])
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    asyncio.run(Clock(SimpleNamespace(), q).tick())
    env = seen[0]
    assert paths.INSTANCE_ENV not in env
    # The runner keeps the name it always had: the rule is shared with the
    # engine's own commands (git_identity.ensure_git_identity, claunch-hq7aw),
    # the sweep's commits are still the sweep's.
    assert env["GIT_AUTHOR_NAME"] == "claunch delayed sweep"
    assert env["GIT_COMMITTER_EMAIL"] == "delayed-sweep@claunch.invalid"
    commit = subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "x"], cwd=repo,
                            env=env, capture_output=True, text=True)
    assert commit.returncode == 0, commit.stderr


def test_git_identity_lookup_runs_off_the_event_loop(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    enqueue(q, repo, "a")
    threads = {}
    def ensure(env):
        threads["ensure"] = threading.get_ident()
    async def launch(*args, **kwargs):
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "_ensure_git_identity", ensure)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    async def tick():
        threads["loop"] = threading.get_ident()
        await Clock(SimpleNamespace(), q).tick()
    asyncio.run(tick())
    assert threads["ensure"] != threads["loop"]


def test_runner_path_starts_with_the_interpreters_directory(repo, tmp_path, monkeypatch):
    q = mod.Queue()
    job, _ = enqueue(q, repo, "a")  # runs git, so PATH is narrowed only afterwards
    monkeypatch.setenv("PATH", "/usr/bin")
    seen = []
    async def launch(*args, **kwargs):
        seen.append(kwargs["env"])
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    asyncio.run(Clock(SimpleNamespace(), q).tick())
    first, rest = seen[0]["PATH"].split(os.pathsep, 1)
    assert first == str(Path(job["python"]).parent)
    assert rest == "/usr/bin"


def test_runner_gets_the_origins_home_and_no_config_file_of_its_own(repo, tmp_path, monkeypatch):
    # Another instance's daemon ran a default-instance job with the origin's
    # home and its own config file; the suite's cli.main created that
    # instance's profiles under the default home (claunch-edy0w). The config
    # file is now <home>/.claunch.yaml, so the home is all the runner gets.
    home = tmp_path / "origin-home"
    monkeypatch.setenv("CLAUDE_LAUNCHER_HOME", str(home))
    q = mod.Queue()
    job, _ = enqueue(q, repo, "a")
    assert "config" not in json.loads(job["origin"])
    monkeypatch.setenv("CLAUDE_LAUNCHER_HOME", str(tmp_path / "other-home"))
    monkeypatch.setenv(paths.INSTANCE_ENV, "review-b")
    seen = []
    async def launch(*args, **kwargs):
        seen.append(kwargs)
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    asyncio.run(Clock(SimpleNamespace(), q).tick())
    env = seen[0]["env"]
    assert env["CLAUDE_LAUNCHER_HOME"] == str(home.resolve())


# --- batches and watching sessions (claunch-yfkt2) ---------------------------------------


def merges(q, repo, names):
    return [enqueue(q, repo, n)[0] for n in names]


def test_a_full_batch_is_swept_once_at_its_newest_checkpoint(repo, tmp_path):
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcde"))
    claimed = q.claim(batch=(5, 3600))
    assert claimed["id"] == jobs[-1]["id"]
    assert [q.get(j["id"])["status"] for j in jobs[:-1]] == ["covered"] * 4
    assert {q.get(j["id"])["covered_by"] for j in jobs[:-1]} == {jobs[-1]["id"]}
    q.finish(claimed["id"], "passed", "receipt")
    done = [q.get(j["id"]) for j in jobs[:-1]]
    assert {j["status"] for j in done} == {"passed"}
    assert all(j["notified"] == 1 and j["receipt"] == "receipt" for j in done)



def test_a_skipped_batch_tip_answers_for_the_merges_it_covers(repo, tmp_path):
    """A person's ``skip`` on the tip (claunch-az237.8) is the covered
    merges' verdict too, and a skipped job counts as having a verdict."""
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcde"))
    claimed = q.claim(batch=(5, 3600))
    q.finish(claimed["id"], "skipped", "receipt", "HUMAN VERDICT skip by user (web)")
    assert q.get(claimed["id"])["status"] == "skipped"
    done = [q.get(j["id"]) for j in jobs[:-1]]
    assert {j["status"] for j in done} == {"skipped"}
    assert all(j["notified"] == 1 and j["receipt"] == "receipt" for j in done)
    with pytest.raises(ValueError, match="already has a verdict: skipped"):
        q.cancel(claimed["id"], "late")

def test_equal_creation_times_keep_the_order_the_merges_were_enqueued_in(repo, tmp_path, monkeypatch):
    # time.time() repeats within one clock tick; the job id is a hash, so a tie broken by id
    # picked a random batch tip, a random status order and a random claim order.
    monkeypatch.setattr(mod.time, "time", lambda: 1000.0)
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcde"))
    assert [j["id"] for j in q.status()["jobs"]] == [j["id"] for j in jobs]
    assert q.claim(batch=(5, 3600))["id"] == jobs[-1]["id"]
    assert [j["id"] for j in q.members(jobs[-1]["id"])] == [j["id"] for j in jobs[:-1]]
    solo = queue(tmp_path / "solo")
    singles = merges(solo, repo, list("fghij"))
    claimed = []
    for _ in singles:
        job = solo.claim()
        claimed.append(job["id"])
        solo.finish(job["id"], "passed", "receipt")
    assert claimed == [j["id"] for j in singles]


def test_a_short_group_waits_for_company_until_the_settle_time(repo, tmp_path):
    q = queue(tmp_path)
    merges(q, repo, ["a", "b"])
    assert q.claim(batch=(5, 3600)) is None
    job = q.claim(batch=(5, 0))
    assert job is not None and len(q.members(job["id"])) == 1


def test_a_batch_takes_at_most_its_size_and_the_rest_form_the_next(repo, tmp_path):
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcdefg"))
    first = q.claim(batch=(5, 3600))
    assert first["id"] == jobs[4]["id"]
    q.finish(first["id"], "passed", "r")
    assert q.claim(batch=(5, 3600)) is None  # two merges, settle not reached
    assert q.get(jobs[5]["id"])["formed"] == 0


def test_the_default_batch_is_five_merges_or_300_seconds_after_the_first(repo, tmp_path, monkeypatch):
    # claunch-1o6az: the same rule as the leader's integration window. One batch is one
    # sweep job (its tip); the merges it covers never run on their own.
    assert (mod.BATCH_SIZE, mod.BATCH_SETTLE) == (5, 300.0)
    now = [1000.0]
    monkeypatch.setattr(mod.time, "time", lambda: now[0])
    q = queue(tmp_path)
    jobs = merges(q, repo, ["a", "b", "c"])
    policy = (mod.BATCH_SIZE, mod.BATCH_SETTLE)
    now[0] = 1000.0 + 299
    assert q.claim(batch=policy) is None          # three merges, 299 s after the first
    now[0] = 1000.0 + 300
    job = q.claim(batch=policy)
    assert job["id"] == jobs[-1]["id"]            # 300 s opens the batch
    assert [j["id"] for j in q.members(job["id"])] == [j["id"] for j in jobs[:-1]]
    assert [q.get(j["id"])["status"] for j in jobs[:-1]] == ["covered", "covered"]
    q.finish(job["id"], "passed", "r")
    assert q.claim(batch=policy) is None          # nothing else queued: one job ran


def test_a_clock_stepping_back_does_not_reorder_the_pool(repo, tmp_path, monkeypatch):
    # The wall clock can step back (VM time sync) while merges are enqueued; the
    # batch must still end on the fifth enqueued merge, not on a later one stamped early.
    ticks = iter([100.0, 100.5, 101.0, 101.5, 102.0, 102.5, 90.0])
    monkeypatch.setattr(mod.time, "time", lambda: next(ticks, 200.0))
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcdefg"))
    assert q.claim(batch=(5, 3600))["id"] == jobs[4]["id"]


def test_a_failed_batch_is_narrowed_only_by_a_manual_unbatch(repo, tmp_path):
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abc"))
    tip = q.claim(batch=(3, 0))
    q.finish(tip["id"], "failed", "r", "boom")
    assert q.status(repo)["pauses"] == []
    assert [q.get(j["id"])["status"] for j in jobs[:2]] == ["covered", "covered"]
    assert q.unbatch(tip["id"])["released"] == 2
    again = q.claim(batch=(3, 0))
    assert again["id"] == jobs[0]["id"] and again["bisect_of"] == tip["id"]


def test_a_repeated_batch_failure_leaves_the_covered_merges_covered(repo, tmp_path):
    # claunch-xavjh.4: no automatic bisect. The leader runs unbatch when the
    # cause has to be narrowed.
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abc"))
    tip = q.claim(batch=(3, 0))
    q.finish(tip["id"], "failed", "r", "boom", auto_remeasure=True)
    assert [q.get(j["id"])["status"] for j in jobs[:2]] == ["covered", "covered"]  # measured again
    assert q.claim(batch=(3, 0))["id"] == tip["id"]
    q.finish(tip["id"], "failed", "r2", "boom", auto_remeasure=True)
    assert q.get(tip["id"])["status"] == "failed"
    assert q.status(repo)["pauses"] == []
    assert [q.get(j["id"])["status"] for j in jobs[:2]] == ["covered", "covered"]
    assert all(q.get(j["id"])["bisect_of"] is None for j in jobs[:2])


def test_unbatch_refuses_a_tip_that_has_no_verdict(repo, tmp_path):
    q = queue(tmp_path)
    jobs = merges(q, repo, ["a", "b"])
    tip = q.claim(batch=(2, 0))
    with pytest.raises(ValueError):
        q.unbatch(tip["id"])


def test_cancelling_a_tip_returns_its_merges_to_the_pool(repo, tmp_path):
    q = queue(tmp_path)
    jobs = merges(q, repo, ["a", "b", "c"])
    tip = q.claim(batch=(3, 0))
    q.cancel(tip["id"], "operator")
    assert [q.get(j["id"])["status"] for j in jobs[:2]] == ["queued", "queued"]
    assert all(q.get(j["id"])["covered_by"] is None for j in jobs[:2])


def test_a_remeasured_job_is_never_batched(repo, tmp_path):
    q = queue(tmp_path)
    bad = failed_on(q, repo)
    q.remeasure(repo, bad["id"], "looks intermittent")
    other, _ = enqueue(q, repo, "other")
    assert q.get(bad["id"])["priority"] == 0
    assert q.claim(batch=(5, 0))["id"] == bad["id"]
    assert q.get(bad["id"])["status"] == "running" and q.get(bad["id"])["covered_by"] is None


def test_a_fix_merge_is_ordinary_background_work(repo, tmp_path):
    # claunch-xavjh.4: with no pause there is no repair slot to promote into.
    # A fix issue's merge is enqueued and batched like any other merge.
    q = queue(tmp_path)
    failed_on(q, repo)
    fix, _ = enqueue(q, repo, "fix", issue="fix")
    later, _ = enqueue(q, repo, "later")
    tip = q.claim(batch=(2, 0), background=True)
    assert tip["id"] == later["id"]
    assert q.get(fix["id"])["covered_by"] == later["id"] and q.get(fix["id"])["priority"] == -1


def test_re_enqueueing_a_covered_merge_leaves_it_covered(repo, tmp_path):
    q = queue(tmp_path)
    failed_on(q, repo)
    sha, _ = merge(repo, "fix")
    fix = q.enqueue(repo, sha, "fix", "leader", TOOL)
    enqueue(q, repo, "later")
    q.dispatch(2, 0)
    assert q.get(fix["id"])["status"] == "covered"
    with q.connect() as db:  # a pause row older code left behind changes nothing
        db.execute("INSERT INTO pauses(common,job,repair_issue) VALUES (?,?,?)",
                   (q.common(repo), "old", "fix"))
    again = q.enqueue(repo, sha, "fix", "leader", TOOL)
    assert (again["status"], again["priority"]) == ("covered", -1)


def test_a_background_job_is_never_claimed_on_a_busy_window(repo, tmp_path):
    # claunch-xavjh.2: the starve promotion is gone. However long a background
    # job has waited, ``Queue.claim(background=False)`` takes nothing. What
    # counts as a busy window is the daemon's call (``sweep_room``: lane B has
    # a free worker, or with the lanes off, no holder and no waiter --
    # claunch-flg0f.2); this keeps the Queue half of the gate.
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    with q.connect() as db:
        db.execute("UPDATE jobs SET created=created-86400 WHERE id=?", (job["id"],))
    assert q.claim(background=False) is None
    claimed = q.claim(background=True)
    assert claimed["id"] == job["id"] and claimed["promoted"] == 0
    assert q.get(job["id"])["promoted"] == 0


def test_claim_no_longer_takes_a_starve_argument(repo, tmp_path):
    with pytest.raises(TypeError):
        queue(tmp_path).claim(background=False, starve=1800)


def test_a_background_job_asks_the_window_at_its_own_priority(repo, tmp_path, monkeypatch):
    # A row promoted by older code still runs as background work: the
    # runner no longer lifts it to priority 0.
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    command = subprocess.list2cmdline([sys.executable, "-c", "print('3 passed in 0.1s')"])
    with q.connect() as db:
        db.execute("UPDATE jobs SET command=? WHERE id=?", (command, job["id"]))
    q.claim(background=True)
    with q.connect() as db:
        db.execute("UPDATE jobs SET promoted=1 WHERE id=?", (job["id"],))
    tool = tmp_path / "fake_sweep.py"
    tool.write_text(FAKE_SWEEP_PRIORITY.format(out=str(tmp_path / "priority.txt")))
    with q.connect() as db:
        db.execute("UPDATE jobs SET tool=? WHERE id=?", (str(tool), job["id"]))
    mod.run_one(q, job["id"], tmp_path / "scratch")
    assert (tmp_path / "priority.txt").read_text() == "-1"


FAKE_SWEEP_PRIORITY = """
import json
from pathlib import Path
def default_command(owner):
    return "uv run --no-sync pytest"
def receipt_path(repo, sha):
    return Path(repo) / "receipt.json"
def cmd_run(args):
    Path({out!r}).write_text(str(args.priority))
    return 2
def is_green(data):
    return False
"""


def test_without_a_batch_policy_every_merge_is_claimed_alone(repo, tmp_path):
    q = queue(tmp_path)
    jobs = merges(q, repo, ["a", "b"])
    assert q.claim()["id"] == jobs[0]["id"]


def test_job_state_reports_the_tip_verdict_for_a_covered_merge(repo, tmp_path):
    q = queue(tmp_path)
    jobs = merges(q, repo, ["a", "b"])
    tip = q.claim(batch=(2, 0))
    db = q.database
    tool = TOOL.with_name("delayed_sweep.py")
    run = lambda *a: subprocess.run([sys.executable, str(tool), "--database", str(db), *a],
                                    capture_output=True, text=True)
    waiting = run("job-state", "--job", jobs[0]["id"])
    assert waiting.returncode == 1 and json.loads(waiting.stdout)["tip"] == tip["id"]
    q.finish(tip["id"], "passed", "r")
    out = run("job-state", "--job", jobs[0]["id"])
    assert out.returncode == 0 and json.loads(out.stdout)["status"] == "passed"
    assert run("job-state", "--job", tip["id"]).returncode == 0
    assert run("nudge", "--job", jobs[0]["id"]).stdout.startswith("DONE")


def test_nudge_tells_a_waiting_job_to_stay_put(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    db = q.database
    out = subprocess.run([sys.executable, str(TOOL.with_name("delayed_sweep.py")), "--database", str(db),
                          "nudge", "--job", job["id"]], capture_output=True, text=True)
    assert out.returncode == 0
    assert out.stdout.split()[0] in ("QUEUED:", "WAITING")
    assert "Nothing needs doing" in out.stdout or "nothing needs doing" in out.stdout


def test_the_done_nudge_names_the_packaged_command_not_a_checkout_path(repo, tmp_path):
    """A sweep-watching session in a repository without the wrapper would run a
    file that is not there (claunch-sr6ex, found in peer review): every message
    nudge_text writes is an instruction a session follows, so the DONE one names
    the installed command like the workflow prose does."""
    from claude_launcher import delayed_sweep_cli

    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.finish(job["id"], "passed", "receipt")
    text = delayed_sweep_cli.nudge_text(q, job["id"])
    assert text.startswith("DONE")
    assert "claunch delayed-sweep status" in text
    assert "tools/delayed_sweep.py" not in text


def test_a_queue_file_without_the_batch_columns_is_upgraded(tmp_path):
    import sqlite3
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, repo TEXT NOT NULL, common TEXT NOT NULL, "
               "sha TEXT NOT NULL, ref TEXT NOT NULL, issue TEXT NOT NULL, owner TEXT NOT NULL, "
               "tool TEXT NOT NULL, python TEXT NOT NULL, command TEXT, status TEXT NOT NULL, "
               "created REAL NOT NULL, UNIQUE(common, sha))")
    db.commit()
    db.close()
    with mod.Queue(path).connect() as conn:
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
    assert {"covered_by", "formed", "child", "bisect_of"} <= columns


def spawner(names, fail=False):
    calls = []
    def spawn(parent, body):
        calls.append((parent, body))
        if fail:
            raise RuntimeError("daemon refused")
        return names[len(calls) - 1]
    return calls, spawn


def live_manager():
    return SimpleNamespace(get=lambda name: SimpleNamespace(exited=False))


def reporting_manager(delivered):
    """A manager whose owner session can be delivered to, and records it."""
    class _Session:
        exited = False

        async def deliver(self, text, **kw):
            delivered.append(text)
            return True
    return SimpleNamespace(get=lambda name: _Session())


def test_the_clock_gives_each_batch_tip_one_watching_child_and_still_sweeps(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcde"))
    calls, spawn = spawner(["w1", "w2"])
    async def launch(*args, **kwargs):
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    clock = Clock(live_manager(), q, batch=True, spawn=spawn, policy=(5, 3600))
    asyncio.run(clock.tick())
    asyncio.run(clock.tick())
    assert len(calls) == 1
    parent, body = calls[0]
    assert parent == "leader" and body["workflow"] == "sweep-job-v2" and body["workflow_version"] == 2
    assert body["cflow_inputs"]["job"] == jobs[-1]["id"] and body["beads"] is False
    # The watcher is a one-shot job, and its run says so; the daemon composes
    # this body itself, so the name has to ride here too (claunch-k3acp).
    assert body["role"] == daemon_sweep.WATCH_ROLE == "oneshot"
    assert q.get(jobs[-1]["id"])["child"] == "w1"
    assert q.get(jobs[-1]["id"])["status"] == "running"


def test_the_watch_body_and_its_workflow_name_one_role(repo, tmp_path):
    """``watch_body`` carries ``default_role`` by hand; this keeps it honest."""
    from claude_launcher.cflow2 import layers
    from claude_launcher.daemon import mesh_roles

    declared = (layers.load("sweep-job-v2", None).meta or {}).get("default_role")
    assert declared == daemon_sweep.WATCH_ROLE, (
        "sweep-job-v2 and daemon.delayed_sweep.WATCH_ROLE disagree")
    assert mesh_roles.resolve().get(declared) is not None, (
        f"{declared!r} is not in the packaged vocabulary — the join would refuse it")

    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcde"))
    tip = q.claim(batch=(5, 3600))
    body = Clock(live_manager(), q).watch_body(q.get(tip["id"]))
    assert body["role"] == declared
    assert body["workflow"] == "sweep-job-v2"


def test_a_permanent_refusal_is_reported_once_and_never_retried(repo, tmp_path, monkeypatch):
    """A 4xx about the request itself is final: one attempt, one report
    (claunch-k3acp — 34 refusals a minute, each with a traceback)."""
    from claude_launcher.daemon.cflow2_exec import SpawnRefused

    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcde"))
    calls = []

    def spawn(parent, body):
        calls.append((parent, body))
        raise SpawnRefused("POST /api/sessions/leader/children: session 'leader' is in "
                           "2 meshes (claunch, leader)", permanent=True)

    delivered = []
    async def launch(*args, **kwargs):
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    clock = Clock(reporting_manager(delivered), q, batch=True, spawn=spawn, policy=(5, 3600))
    for _ in range(3):
        asyncio.run(clock.tick())

    assert len(calls) == 1, "a refusal a retry cannot change was asked again"
    assert len(delivered) == 1, "the owner was not told exactly once"
    assert jobs[-1]["id"] in delivered[0]
    assert "2 meshes" in delivered[0]
    assert q.get(jobs[-1]["id"])["child"] == ""
    assert q.get(jobs[-1]["id"])["status"] == "running", "the sweep must not be held back"


def test_a_requeued_job_gets_a_watcher_without_a_daemon_restart(repo, tmp_path, monkeypatch):
    """The report's recovery advice has to work (review of 4f3f8b85).

    The refusal is remembered per generation, and ``retry-watcher`` bumps the
    generation. Without that, the job's watcher could only come back after a
    daemon restart: ``retry-watcher`` would move a counter nothing read, and
    the same id would be skipped for the life of the daemon."""
    from claude_launcher.daemon.cflow2_exec import SpawnRefused

    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcde"))
    tip = jobs[-1]["id"]
    calls = []
    refuse = {"on": True}

    def spawn(parent, body):
        calls.append(parent)
        if refuse["on"]:
            raise SpawnRefused("session 'leader' is in 2 meshes (claunch, leader)",
                               permanent=True)
        return "w1"

    delivered = []
    async def launch(*args, **kwargs):
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    clock = Clock(reporting_manager(delivered), q, batch=True, spawn=spawn, policy=(5, 3600))
    asyncio.run(clock.tick())  # claims the tip; its watcher starts once it runs (claunch-1rsgm)
    asyncio.run(clock.tick())
    assert len(calls) == 1 and len(delivered) == 1
    asyncio.run(clock.tick())
    assert len(calls) == 1, "a final refusal was asked again"

    # The owner fixes the cause and asks for the watcher again.
    refuse["on"] = False
    assert q.retry_watcher(tip) == 1
    clock.spawn_tried.clear()
    asyncio.run(clock.tick())
    assert len(calls) == 2, "the job still had no watcher after the cause was fixed"
    assert q.get(tip)["child"] == "w1"


def test_the_requeue_then_retry_watcher_route_the_refusal_names_works(repo, tmp_path, monkeypatch):
    """The refusal tells an owner to run two commands; both are needed.

    ``requeue`` alone does not do it. The daemon remembers a final refusal per
    ``(job, generation)`` and ``requeue`` leaves the generation alone, so on a
    job that was refused before it went stuck the watcher still does not
    appear — measured here as ``child`` staying empty after the requeue tick.
    The pair is what works, which is why the message names both rather than
    just "requeue".
    """
    from claude_launcher.daemon.cflow2_exec import SpawnRefused

    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcde"))
    tip = jobs[-1]["id"]
    calls, refuse = [], {"on": True}
    delivered = []

    def spawn(parent, body):
        calls.append(parent)
        if refuse["on"]:
            raise SpawnRefused("session 'leader' is in 2 meshes (claunch, leader)", permanent=True)
        return "w"

    class Owner:
        exited = False

        async def deliver(self, text, **kw):
            delivered.append(text)
            return True

    def manager(name):
        # The owner is there; the watcher a dead sweep-job run left behind is not.
        if name == "leader":
            return Owner()
        return SimpleNamespace(exited=True)

    async def launch(*args, **kwargs):
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    clock = Clock(SimpleNamespace(get=manager), q, batch=True, spawn=spawn, policy=(5, 3600))

    # A final refusal is recorded while the tip is still watchable.
    asyncio.run(clock.tick())  # claims the tip; its watcher starts once it runs (claunch-1rsgm)
    asyncio.run(clock.tick())
    assert len(calls) == 1 and clock.spawn_permanent, "the refusal was not remembered"

    # The runner then exhausts its retries: the tip parks as stuck with its watcher gone.
    with q.connect() as db:
        db.execute("UPDATE jobs SET status='stuck', child='w1', failures=? WHERE id=?",
                   (mod.RETRY_LIMIT - 1, tip))
    q.finish(tip, "retry", detail="uv sync failed")
    assert q.get(tip)["status"] == "stuck"

    # First command: requeue. Alone it is not enough — the memory is per generation.
    refuse["on"] = False
    q.requeue(tip)
    clock.spawn_tried.clear()
    asyncio.run(clock.attend(q, (5, 3600)))
    assert len(calls) == 1, "requeue alone revived the refused spawn; the message could say one command"
    assert q.get(tip)["child"] == ""

    # Second command: the one the refusal names.
    assert q.retry_watcher(tip) == 1
    q.claim(batch=(5, 3600))  # the watcher starts when the requeued sweep runs
    assert q.get(tip)["status"] == "running"
    clock.spawn_tried.clear()
    asyncio.run(clock.attend(q, (5, 3600)))
    assert len(calls) == 2, "the pair the refusal prints did not produce a watcher"
    assert q.get(tip)["child"] == "w"


def test_a_job_with_a_verdict_is_not_given_a_retry_watcher(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.claim()
    q.finish(job["id"], "passed", "receipt")
    with pytest.raises(ValueError, match="verdict"):
        q.retry_watcher(job["id"])


def test_a_stuck_job_is_not_given_a_retry_watcher_but_is_told_to_requeue(repo, tmp_path):
    """claunch-k3acp.1: the command reported a generation nothing could read.

    ``retry_watcher`` refused only the past-the-verdict statuses, while
    ``unattended`` selected a literal list that excluded ``stuck``. A stuck job
    therefore took the bump and was told it had asked for a watcher, and
    ``Clock.attend`` never spawned one -- the recovery advice handed to the
    owner did nothing on exactly the status whose notice recommends it.
    """
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    with q.connect() as db:
        db.execute("UPDATE jobs SET failures=? WHERE id=?", (mod.RETRY_LIMIT - 1, job["id"]))
    q.finish(job["id"], "retry", detail="uv sync failed")
    assert q.get(job["id"])["status"] == "stuck"

    with pytest.raises(ValueError) as raised:
        q.retry_watcher(job["id"])
    message = str(raised.value)
    assert "stuck" in message
    assert f"requeue --job {job['id']}" in message, "the refusal must name the command that works"
    assert f"retry-watcher --job {job['id']}" in message, (
        "requeue alone is not enough when the job was already refused at this generation; "
        "the message must name both, and "
        "test_the_requeue_then_retry_watcher_route_the_refusal_names_works measures why")
    assert q.get(job["id"])["generation"] == 0, "a refused request must not move the generation"

    # The route it names does work, and after it the watcher request is legal.
    q.requeue(job["id"])
    assert q.retry_watcher(job["id"]) == 1


def test_every_status_retry_watcher_accepts_is_one_unattended_would_watch(repo, tmp_path):
    """The refusal list and the selection are one tuple (claunch-k3acp.1).

    They were written apart -- a blacklist against a literal SELECT -- and the
    gap between them was the defect. This measures both against the same
    statuses so a status added to one side and not the other turns red instead
    of silently accepting a request nothing reads.
    """
    statuses = ("pending", "queued", "retry", "running", "covered",
                "passed", "failed", "stuck", "cancelled")
    q = queue(tmp_path)
    accepted, watched = [], []
    for index, status in enumerate(statuses):
        job, _ = enqueue(q, repo, f"m{index}")
        with q.connect() as db:
            db.execute("UPDATE jobs SET status=?, formed=1, child='', covered_by=? WHERE id=?",
                       (status, "the-tip" if status == "covered" else None, job["id"]))
        try:
            q.retry_watcher(job["id"])
            accepted.append(status)
        except ValueError:
            pass
        if any(j["id"] == job["id"] for j in q.unattended()):
            watched.append(job["id"])
            # unattended is the watcher question, so what it picks must be bumpable
            assert status in accepted, f"unattended watches {status}, but retry_watcher refuses it"
        with q.connect() as db:
            db.execute("UPDATE jobs SET child='taken' WHERE id=?", (job["id"],))

    assert accepted == list(mod.WATCHABLE)
    assert len(watched) == len(mod.WATCHABLE)


def test_retry_watcher_from_the_command_line(repo, tmp_path):
    db = tmp_path / "jobs.sqlite3"
    q = mod.Queue(db)
    job, _ = enqueue(q, repo, "a")
    tool = TOOL.with_name("delayed_sweep.py")
    out = subprocess.run([sys.executable, str(tool), "--database", str(db),
                          "retry-watcher", "--job", job["id"]],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    answer = json.loads(out.stdout)
    assert answer["generation"] == 1
    assert answer["status"] == "queued", "the answer names the status that makes the bump readable"
    assert q.get(job["id"])["status"] == job["status"], "the job itself must not move"


def test_the_command_line_fails_on_a_stuck_job_and_names_requeue(repo, tmp_path):
    """A person running the notice's advice must not get exit 0 on a no-op."""
    db = tmp_path / "jobs.sqlite3"
    q = mod.Queue(db)
    job, _ = enqueue(q, repo, "a")
    with q.connect() as conn:
        conn.execute("UPDATE jobs SET failures=? WHERE id=?", (mod.RETRY_LIMIT - 1, job["id"]))
    q.finish(job["id"], "retry", detail="uv sync failed")
    tool = TOOL.with_name("delayed_sweep.py")
    out = subprocess.run([sys.executable, str(tool), "--database", str(db),
                          "retry-watcher", "--job", job["id"]],
                         capture_output=True, text=True)
    assert out.returncode == 2, "a refused request must not read as success"
    assert out.stdout == ""
    assert "stuck" in out.stderr and f"requeue --job {job['id']}" in out.stderr
    assert q.get(job["id"])["generation"] == 0


def test_a_transient_refusal_is_still_retried_and_not_reported(repo, tmp_path, monkeypatch):
    """No answer, a timeout or a 5xx can change on the next tick."""
    from claude_launcher.daemon.cflow2_exec import SpawnRefused

    q = queue(tmp_path)
    merges(q, repo, list("abcde"))
    calls = []

    def spawn(parent, body):
        calls.append((parent, body))
        raise SpawnRefused("cannot reach daemon at http://127.0.0.1:9: timed out")

    delivered = []
    async def launch(*args, **kwargs):
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    clock = Clock(reporting_manager(delivered), q, batch=True, spawn=spawn, policy=(5, 3600))
    asyncio.run(clock.tick())  # claims the tip; its watcher starts once it runs (claunch-1rsgm)
    asyncio.run(clock.tick())
    # Backed off within SPAWN_BACKOFF, as before: one attempt so far.
    assert len(calls) == 1
    assert delivered == []
    # Once the backoff has passed the same job is asked again.
    clock.spawn_tried.clear()
    asyncio.run(clock.tick())
    assert len(calls) == 2
    assert delivered == []


def test_a_failed_spawn_is_retried_later_and_does_not_stop_the_sweep(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcde"))
    calls, spawn = spawner([], fail=True)
    async def launch(*args, **kwargs):
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    clock = Clock(live_manager(), q, batch=True, spawn=spawn, policy=(5, 3600))
    asyncio.run(clock.tick())
    asyncio.run(clock.tick())
    assert len(calls) == 1  # backed off
    assert q.get(jobs[-1]["id"])["status"] == "running"
    assert q.get(jobs[-1]["id"])["child"] == ""


def test_an_exited_watcher_is_replaced(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcde"))
    q.claim(batch=(5, 0))
    q.attach_child(jobs[-1]["id"], "gone")
    calls, spawn = spawner(["w2"])
    async def launch(*args, **kwargs):
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    manager = SimpleNamespace(get=lambda name: SimpleNamespace(exited=(name == "gone")))
    asyncio.run(Clock(manager, q, batch=True, spawn=spawn, policy=(5, 3600)).tick())
    assert q.get(jobs[-1]["id"])["child"] == "w2"


def test_batching_follows_the_daemon_settings(monkeypatch):
    assert daemon_sweep.batch_policy({}) == (5, 300.0)
    assert daemon_sweep.batch_policy({"delayed_sweep_batch_size": 0}) is None
    assert daemon_sweep.batch_policy({"delayed_sweep_batch_size": 3,
                                      "delayed_sweep_batch_settle": 60}) == (3, 60.0)


def test_a_watcher_starts_when_the_sweep_runs_and_is_not_replaced_when_it_ends(repo, tmp_path, monkeypatch):
    """claunch-1rsgm: a job waiting for the window holds no watching session, and
    a watcher that ended at its wait cap does not come back for the same job."""
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcde"))
    tip = jobs[-1]["id"]
    q.dispatch(5, 0)
    assert q.get(tip)["status"] == "queued"
    calls, spawn = spawner(["w1", "w2"])
    alive = {"w1": True}
    manager = SimpleNamespace(get=lambda name: SimpleNamespace(exited=alive.get(name, True) is False))
    clock = Clock(manager, q, batch=True, spawn=spawn, policy=(5, 3600))
    asyncio.run(clock.attend(q, (5, 3600)))
    assert calls == [] and q.get(tip)["child"] == "", "a queued job was given a session"

    q.claim(batch=(5, 3600))
    asyncio.run(clock.attend(q, (5, 3600)))
    assert len(calls) == 1 and q.get(tip)["child"] == "w1"

    # The watcher ends at its cap with no verdict: the job is not watched again.
    alive["w1"] = False
    clock.spawn_tried.clear()
    asyncio.run(clock.attend(q, (5, 3600)))
    assert len(calls) == 1 and q.get(tip)["child"] == ""

    # retry-watcher asks for another one.
    q.retry_watcher(tip)
    asyncio.run(clock.attend(q, (5, 3600)))
    assert len(calls) == 2 and q.get(tip)["child"] == "w2"


def test_the_result_notice_of_a_failed_tip_names_unbatch(repo, tmp_path, monkeypatch):
    """The watcher can be gone by the time a tip fails; the notice carries the step."""
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcde"))
    tip = jobs[-1]["id"]
    q.claim(batch=(5, 3600))
    q.finish(tip, "failed", "receipt")
    delivered = []
    async def launch(*args, **kwargs):
        return SimpleNamespace(pid=os.getpid(), returncode=None)
    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    clock = Clock(reporting_manager(delivered), q, batch=True, spawn=spawner([])[1], policy=(5, 3600))
    asyncio.run(clock.tick())
    assert any(f"unbatch --job {tip}" in text and "delayed-sweep: result" in text for text in delivered)


# --------------------------------------------------------------------------- #
# the queue tool ships in the package (claunch-sr6ex)
# --------------------------------------------------------------------------- #
def test_the_runner_is_the_packaged_module_not_a_checkout_copy(tmp_path):
    """The daemon no longer derives the runner from ``job["tool"]``: that made
    the verified repository carry ``tools/delayed_sweep.py``. The interpreter is
    still the job's, and the package is made importable with ``-c`` rather than
    ``PYTHONPATH`` (which would reach the sweep's pytest children)."""
    python = sys.executable
    db, scratch = tmp_path / "jobs.sqlite3", tmp_path / "scratch"
    argv = daemon_sweep.runner_argv(python, "job1", db, scratch)

    assert argv[:2] == [python, "-c"]
    assert QUEUE_MODULE in argv[2]
    # The bootstrap is Python source: the root is a string literal, so on
    # Windows each backslash is written twice. Parse it instead of searching
    # for the raw path (claunch-6p28b).
    inserted = [
        node.args[1].value
        for node in ast.walk(ast.parse(argv[2]))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "insert" and len(node.args) == 2
        and isinstance(node.args[1], ast.Constant)
    ]
    assert inserted == [str(daemon_sweep.package_root())]
    assert "tools/delayed_sweep.py" not in " ".join(argv)
    assert argv[3:] == ["--database", str(db), "run-one", "--job", "job1",
                        "--scratch", str(scratch)]


def test_the_queue_tool_runs_in_a_repository_without_a_tools_directory(repo, tmp_path):
    """The evidence for the issue: the repo fixture is a git repository with no
    ``tools/`` at all, and the packaged command still answers."""
    out = subprocess.run([sys.executable, "-m", QUEUE_MODULE, "--database",
                          str(tmp_path / "jobs.sqlite3"), "status", "--repo", str(repo)],
                         capture_output=True, text=True, cwd=str(tmp_path))
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["jobs"] == []


def test_the_checkout_wrapper_and_the_package_run_the_same_command(repo, tmp_path):
    """``tools/delayed_sweep.py`` stays as a wrapper, so the old spelling in
    workflows and notices keeps the very same stdout and exit code."""
    db = tmp_path / "jobs.sqlite3"
    q = mod.Queue(db)
    enqueue(q, repo, "a")
    args = ["--database", str(db), "status", "--repo", str(repo)]
    wrapper = subprocess.run([sys.executable, str(TOOL.with_name("delayed_sweep.py")), *args],
                             capture_output=True, text=True)
    packaged = subprocess.run([sys.executable, "-m", QUEUE_MODULE, *args],
                              capture_output=True, text=True)
    assert (wrapper.returncode, packaged.returncode) == (0, 0)
    assert wrapper.stdout == packaged.stdout != ""


def test_enqueue_records_the_repositories_own_sweep_module(repo, tmp_path):
    """Inside the package ``__file__`` is not a checkout, so the sweep module is
    resolved from ``--repo`` — the repository whose merge is being verified."""
    (repo / "tools").mkdir()
    (repo / "tools" / "sweep.py").write_text(HEALTHY_TOOL)
    sha, _ = merge(repo, "a")
    out = subprocess.run([sys.executable, "-m", QUEUE_MODULE, "--database",
                          str(tmp_path / "jobs.sqlite3"), "enqueue", "--repo", str(repo),
                          "--merge", sha, "--issue", "a", "--owner", "leader"],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["tool"] == str((repo / "tools" / "sweep.py").resolve())


#: A sweep module defining every name the runner calls, doing nothing.
RUNNER_NAMES = ("default_command", "cmd_run", "receipt_path", "is_green")
HEALTHY_TOOL = "".join(f"def {name}(*a): pass\n" for name in RUNNER_NAMES)

#: The shape of the old gds6 shim (claunch-gc3ry): no runner names, and a
#: module body that parses ``sys.argv`` and exits. ``touched`` shows it ran.
EXITING_SHIM = """
import sys
from pathlib import Path
Path(__file__).with_name("touched").write_text("ran")
def main(argv):
    return 2
raise SystemExit(main(sys.argv[1:]))
"""

#: The shape of the fixed gds6 script (gds6-mb87): ``default_command`` of its
#: own, the other runner names served by a module ``__getattr__`` from another
#: file, the command line behind ``__main__``. Nothing binds ``cmd_run``,
#: ``receipt_path`` or ``is_green`` at module level.
GETATTR_SCRIPT = """
import importlib.util
from pathlib import Path
RUNNER_API = ("default_command", "cmd_run", "receipt_path", "is_green")
BORROWED = frozenset(RUNNER_API) - {"default_command"}
def default_command(session, workers=8):
    return "bash tools/delayed-sweep-cmd.sh"
def __getattr__(name):
    if name not in BORROWED:
        raise AttributeError(name)
    def borrowed(*a):
        return None
    return borrowed
def main(argv):
    return 0
if __name__ == "__main__":
    raise SystemExit(main([]))
"""


def _cli_enqueue(repo, tmp_path, name, *extra):
    sha, _ = merge(repo, name)
    return subprocess.run([sys.executable, "-m", QUEUE_MODULE, "--database",
                           str(tmp_path / "jobs.sqlite3"), "enqueue", "--repo", str(repo),
                           "--merge", sha, "--issue", "a", "--owner", "leader", *extra],
                          capture_output=True, text=True)


def test_enqueue_without_a_sweep_script_records_the_job_skipped(repo, tmp_path):
    """A repository without ``tools/sweep.py`` defines no sweep (claunch-jkrxm):
    the merge is recorded, exit 0, and the job ends ``skipped`` at once with
    the path in its detail -- nothing waits for it and nobody is notified."""
    out = _cli_enqueue(repo, tmp_path, "a")
    assert out.returncode == 0, out.stderr
    row = json.loads(out.stdout)
    path = str((repo / "tools" / "sweep.py").resolve())
    assert row["status"] == "skipped" and row["tool"] == path
    assert row["detail"] == f"sweep script missing: {path}"
    assert row["notified"] == 1
    assert mod.script_skip(row) == {"kind": "missing", "path": path, "error": ""}
    assert "sweep script missing" in out.stderr
    # The fixed ref exists, so the leader's checkpoint reads the merge as recorded.
    assert git(repo, "rev-parse", row["ref"]) == row["sha"]


def test_enqueue_refuses_an_explicit_tool_that_does_not_exist(repo, tmp_path):
    out = _cli_enqueue(repo, tmp_path, "a", "--tool", str(tmp_path / "nope.py"))
    assert out.returncode == 2 and out.stdout == ""
    assert "nope.py" in out.stderr and "--tool" in out.stderr


def test_the_leader_checks_read_a_skipped_merge_as_recorded_and_done(repo, tmp_path):
    """check-enqueued --classify, check-enqueued, check-merges and job-state:
    the four reads the leader workflow makes after an enqueue."""
    sha, tip = merge(repo, "a")
    db = str(tmp_path / "jobs.sqlite3")
    cli = lambda *a: subprocess.run([sys.executable, "-m", QUEUE_MODULE, "--database", db, *a],
                                    capture_output=True, text=True)
    out = cli("enqueue", "--repo", str(repo), "--merge", sha, "--issue", "a", "--owner", "leader")
    job = json.loads(out.stdout)
    record = json.dumps({"repo": str(repo), "merges": [{"issue": "a", "tip": tip, "merge_sha": sha}]})
    classified = cli("check-enqueued", "--classify", "--json", record)
    assert classified.returncode == 0 and json.loads(classified.stdout)["class"] == "ok"
    assert cli("check-enqueued", "--json", record).returncode == 0
    assert cli("check-merges", "--json", record).returncode == 0
    state = cli("job-state", "--job", job["id"])
    assert state.returncode == 0 and json.loads(state.stdout) == {
        "job": job["id"], "status": "skipped", "tip": job["id"], "done": True}
    # Enqueued again (the checkpoint's repair step): the same job, unchanged.
    again = cli("enqueue", "--repo", str(repo), "--merge", sha, "--issue", "a", "--owner", "leader")
    assert again.returncode == 0 and json.loads(again.stdout)["id"] == job["id"]
    assert json.loads(again.stdout)["status"] == "skipped"


def test_a_skipped_merge_is_never_claimed_batched_or_notified(repo, tmp_path):
    q = queue(tmp_path)
    sha, _ = merge(repo, "a")
    job = q.enqueue(repo, sha, "a", "leader", tmp_path / "missing" / "sweep.py")
    assert job["status"] == "skipped"
    assert q.claim(batch=(1, 0)) is None
    assert q.for_session("leader") == []
    assert q.operator_view()["jobs"] == []
    assert q.unattended() == []
    notices = []

    async def deliver(notice):
        notices.append(notice)
        return True
    manager = SimpleNamespace(get=lambda owner: SimpleNamespace(exited=False, deliver=deliver))
    window = SimpleNamespace(status=lambda: {"holders": [{}]})
    asyncio.run(Clock(manager, q, window=window).tick())
    assert notices == []


def _claimed_with_tool(q, repo, tmp_path, source, command="unused"):
    """A claimed job whose recorded tool is ``source``."""
    job, _ = enqueue(q, repo, "a")
    tool = tmp_path / "queued_tool" / "sweep.py"
    tool.parent.mkdir()
    tool.write_text(source)
    with q.connect() as db:
        db.execute("UPDATE jobs SET tool=?,command=? WHERE id=?", (str(tool), command, job["id"]))
    q.claim()
    return job, tool


def test_a_script_that_exits_on_import_skips_the_job_with_the_error(repo, tmp_path):
    q = queue(tmp_path)
    job, tool = _claimed_with_tool(q, repo, tmp_path, EXITING_SHIM)
    mod.run_one(q, job["id"], tmp_path / "scratch")
    row = q.get(job["id"])
    assert row["status"] == "skipped", row
    assert row["detail"] == f"sweep script unusable: {tool}: import failed: SystemExit(2)"
    assert mod.script_skip(row)["error"] == "import failed: SystemExit(2)"
    assert (row["failures"], row["notified"]) == (0, 1)  # one attempt, no notice
    assert not (tmp_path / "scratch" / ("delayed-sweep-" + job["id"])).exists()


def test_a_script_missing_a_runner_name_skips_the_job_naming_it(repo, tmp_path):
    q = queue(tmp_path)
    source = HEALTHY_TOOL.replace("def is_green(*a): pass\n", "")
    job, tool = _claimed_with_tool(q, repo, tmp_path, source)
    mod.run_one(q, job["id"], tmp_path / "scratch")
    row = q.get(job["id"])
    assert row["status"] == "skipped", row
    assert mod.script_skip(row)["kind"] == "unusable"
    assert str(tool) in row["detail"] and "is_green" in row["detail"]


def test_a_script_removed_after_enqueue_skips_the_job_as_missing(repo, tmp_path):
    q = queue(tmp_path)
    job, tool = _claimed_with_tool(q, repo, tmp_path, HEALTHY_TOOL)
    tool.unlink()
    mod.run_one(q, job["id"], tmp_path / "scratch")
    assert mod.script_skip(q.get(job["id"])) == {"kind": "missing", "path": str(tool), "error": ""}


def test_a_skipped_batch_tip_carries_its_covered_merges(repo, tmp_path):
    q = queue(tmp_path)
    jobs = [enqueue(q, repo, n)[0] for n in ("a", "b")]
    tool = tmp_path / "broken.py"
    tool.write_text(EXITING_SHIM)
    with q.connect() as db:
        db.execute("UPDATE jobs SET tool=?", (str(tool),))
    tip = q.claim(batch=(2, 0))
    mod.run_one(q, tip["id"], tmp_path / "scratch")
    assert [q.get(j["id"])["status"] for j in jobs] == ["skipped", "skipped"]
    assert q.latest_verdict(q.common(repo))["id"] == tip["id"]


def test_other_skips_are_not_script_skips(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.finish(job["id"], "skipped", None, "HUMAN VERDICT skip by a person")
    assert mod.script_skip(q.get(job["id"])) is None


def test_enqueue_warns_about_a_script_without_the_runner_names_and_accepts_it(repo, tmp_path):
    (repo / "tools").mkdir()
    (repo / "tools" / "sweep.py").write_text(EXITING_SHIM)
    out = _cli_enqueue(repo, tmp_path, "a")
    assert out.returncode == 0, out.stderr
    row = json.loads(out.stdout)
    assert row["status"] == "queued"
    assert "warning" in out.stderr and str((repo / "tools" / "sweep.py").resolve()) in out.stderr
    for name in RUNNER_NAMES:
        assert name in row["tool_warning"]
    assert not (repo / "tools" / "touched").exists()  # parsed, never run


def test_enqueue_with_a_command_does_not_ask_for_default_command(repo, tmp_path):
    (repo / "tools").mkdir()
    (repo / "tools" / "sweep.py").write_text(HEALTHY_TOOL.replace("def default_command(*a): pass\n", ""))
    warned = _cli_enqueue(repo, tmp_path, "a")
    assert warned.returncode == 0 and "default_command" in json.loads(warned.stdout)["tool_warning"]
    out = _cli_enqueue(repo, tmp_path, "b", "--command", "pytest")
    assert out.returncode == 0 and "tool_warning" not in json.loads(out.stdout), out.stderr


def test_a_script_serving_the_runner_names_through_getattr_enqueues_without_a_warning(
        repo, tmp_path):
    """The fixed gds6 script binds only ``default_command``; the rest come from
    a module ``__getattr__``. The names are unknown to a source read, so no
    warning, and the runner's import finds them."""
    (repo / "tools").mkdir()
    (repo / "tools" / "sweep.py").write_text(GETATTR_SCRIPT)
    out = _cli_enqueue(repo, tmp_path, "a")
    assert out.returncode == 0, out.stderr
    row = json.loads(out.stdout)
    assert row["status"] == "queued" and "tool_warning" not in row
    assert "warning" not in out.stderr
    assert mod.tool_warning(repo / "tools" / "sweep.py") is None
    assert mod.load_tool(repo / "tools" / "sweep.py").cmd_run() is None


def _plain_tool(tmp_path, seen):
    """A sweep script for a repository with no pyproject.toml: its command is
    used as it is, and the run passes."""
    tool = tmp_path / "plain_sweep.py"
    tool.write_text(f"""
import json
from datetime import datetime, timezone
from pathlib import Path
from claude_launcher.delayed_sweep import git
def default_command(owner):
    return "bash tools/run-tests.sh " + owner
def receipt_path(repo, sha):
    return repo.parent / "receipt.json"
def cmd_run(args):
    Path({str(seen)!r}).write_text(args.command)
    receipt_path(args.repo, "").write_text(json.dumps({{
        "commit": git(args.repo, "rev-parse", "HEAD"),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "counts": {{"passed": 1}}}}))
    return 0
def is_green(data):
    return data["counts"] == {{"passed": 1}}
""")
    return tool


def test_without_pyproject_the_runner_takes_the_scripts_command_as_is(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    seen = tmp_path / "command.txt"
    with q.connect() as db:
        db.execute("UPDATE jobs SET tool=? WHERE id=?", (str(_plain_tool(tmp_path, seen)), job["id"]))
    real_run = subprocess.run
    calls = []

    def run(args, **kwargs):
        calls.append(list(args))
        if args[:2] == ["uv", "sync"]:
            raise AssertionError("uv sync ran in a checkout without pyproject.toml")
        if str(args[1]).endswith(mod.BROWSER_TOOL):
            return subprocess.CompletedProcess(args, 0, "", "")
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    browser = []
    monkeypatch.setattr(mod, "run_browser",
                        lambda q_, ident, checkout, root, python, priority: browser.append(python))
    q.claim()
    mod.run_one(q, job["id"], tmp_path / "scratch")
    assert q.get(job["id"])["status"] == "passed"
    assert seen.read_text() == f"bash tools/run-tests.sh leader-{job['id']}"
    assert not any(c[:2] == ["uv", "sync"] for c in calls)
    # The browser run gets the job's recorded interpreter, not an unset name.
    assert browser == [Path(q.get(job["id"])["python"])]


def test_the_claunch_subcommand_runs_the_same_tool(repo, tmp_path, capsys):
    from claude_launcher import cli

    db = tmp_path / "jobs.sqlite3"
    mod.Queue(db)
    # ``claunch delayed-sweep`` passes everything after the command name through,
    # and that pass-through starts at the first positional: the action comes
    # first, options (including --database) follow it.
    assert cli.main(["delayed-sweep", "status", "--repo", str(repo),
                     "--database", str(db)]) == 0
    assert json.loads(capsys.readouterr().out)["jobs"] == []


def test_the_watcher_body_names_the_packaged_command(repo, tmp_path):
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcde"))
    tip = q.claim(batch=(5, 3600))
    body = Clock(live_manager(), q).watch_body(q.get(tip["id"]))
    assert "claunch delayed-sweep" in body["task"]
    assert "tools/delayed_sweep.py" not in body["task"]
    assert body["cflow_inputs"] == {"job": tip["id"], "database": str(q.database)}


# -- claunch-6oxg6 (D): a daemon restart must not end the runner ------------

GRANDCHILD = ("import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', "
              "'import time; time.sleep(60)']); open(sys.argv[1], 'w').write(str(p.pid)); "
              "sys.exit(0) if sys.argv[2] == 'leave' else p.wait()")

DAEMON_EXIT = """
import asyncio, sys
sys.path.insert(0, {src!r})
from claude_launcher.daemon import delayed_sweep
held = {{}}
async def main():
    argv = [sys.executable, "-c", {code!r}, {out!r}, "wait"]
    if {mode!r} == "asyncio":
        held["runner"] = await asyncio.create_subprocess_exec(*argv)
    else:
        held["runner"] = await delayed_sweep.spawn_runner(*argv, stdout=None, stderr=None, env=None)
    for _ in range(100):
        await asyncio.sleep(0.05)
        try:
            open({out!r}).read().strip() and None
            break
        except OSError:
            pass
    open({out!r} + ".runner", "w").write(str(held["runner"].pid))
asyncio.run(main())
"""


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split()[2] != "Z"
    except OSError:
        return False


def _wait_for(path, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            text = Path(path).read_text().strip()
            if text:
                return int(text)
        except OSError:
            pass
        time.sleep(0.05)
    raise AssertionError(f"{path} was never written")


def _daemon_exits_holding_a_runner(tmp_path, mode):
    out = tmp_path / f"grandchild-{mode}"
    script = DAEMON_EXIT.format(src=str(Path(daemon_sweep.__file__).resolve().parents[2]),
                                code=GRANDCHILD, out=str(out), mode=mode)
    subprocess.run([sys.executable, "-c", script], check=True, timeout=60)
    grandchild = _wait_for(out)
    runner = _wait_for(str(out) + ".runner")
    time.sleep(0.3)
    return runner, grandchild


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="reads /proc")
def test_an_asyncio_runner_is_killed_when_the_daemon_exits(tmp_path):
    # The reproduction: the daemon held its runner as an asyncio process, and the
    # transport's close at interpreter exit sends it SIGKILL; its pytest tree is
    # orphaned and keeps running with nobody to record the result.
    runner, grandchild = _daemon_exits_holding_a_runner(tmp_path, "asyncio")
    try:
        assert not _alive(runner)
        assert _alive(grandchild)
    finally:
        for pid in (runner, grandchild):
            with __import__("contextlib").suppress(OSError):
                os.kill(pid, 9)


@pytest.mark.skipif(os.name == "nt" or not os.path.isdir("/proc"), reason="POSIX sessions, /proc")
def test_the_daemons_runner_outlives_the_daemon_in_a_group_of_its_own(tmp_path):
    runner, grandchild = _daemon_exits_holding_a_runner(tmp_path, "popen")
    try:
        assert _alive(runner) and _alive(grandchild)
        assert os.getpgid(runner) == runner
        assert os.getpgid(grandchild) == runner  # the sweep's tree is in the runner's group
    finally:
        with __import__("contextlib").suppress(OSError):
            os.killpg(runner, 9)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_a_dead_runner_whose_sweep_still_runs_is_not_retried(repo, tmp_path):
    # The runner died (SIGKILL) but the pytest tree it started is alive in its
    # group: a retry now would run the same sweep twice.
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    assert q.claim()["id"] == job["id"]
    out = tmp_path / "grandchild"
    leader = subprocess.Popen([sys.executable, "-c", GRANDCHILD, str(out), "leave"],
                              start_new_session=True)
    leader.wait(timeout=30)
    grandchild = _wait_for(out)
    try:
        q.spawned(job["id"], leader.pid)
        from claude_launcher.daemon.window import pid_alive
        assert not pid_alive(leader.pid)
        assert mod.group_alive(leader.pid)
        assert q.claim() is None
        assert q.get(job["id"])["status"] == "running"
    finally:
        os.killpg(leader.pid, 9)
    deadline = time.time() + 10
    while mod.group_alive(leader.pid) and time.time() < deadline:
        time.sleep(0.05)
    assert not _alive(grandchild)
    assert q.claim() is None
    row = q.get(job["id"])
    assert (row["status"], row["detail"]) == ("retry", "runner interrupted")


def test_the_clock_reaps_its_exited_runner(repo, tmp_path):
    q = queue(tmp_path)
    clock = Clock(SimpleNamespace(), q, window=SimpleNamespace(
        status=lambda: {"holders": [{"cls": "targeted"}], "queue": []}))
    runner = subprocess.Popen([sys.executable, "-c", "pass"])
    runner.wait()
    clock.runners.append(runner)
    asyncio.run(clock.tick())
    assert clock.runners == []


def test_the_clock_reaps_every_runner_not_only_the_last(repo, tmp_path):
    """A repair runner started beside a live background runner does not
    take its place: the background one is still collected when it exits,
    and the live one is kept (claunch-hxgd6)."""
    q = queue(tmp_path)
    clock = Clock(SimpleNamespace(), q, window=SimpleNamespace(
        status=lambda: {"holders": [{"cls": "targeted"}], "queue": []}))
    first = subprocess.Popen([sys.executable, "-c", "pass"])
    second = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        first.wait()
        clock.runners.extend([first, second])
        clock._reap()
        assert clock.runners == [second]
        assert first.returncode == 0  # collected: no zombie left behind
    finally:
        second.kill()
        second.wait()
    clock._reap()
    assert clock.runners == []


def test_spawn_runner_detaches_and_closes_stdin(monkeypatch):
    seen = {}

    def popen(argv, **kwargs):
        seen.update(kwargs, argv=argv)
        return SimpleNamespace(pid=1)

    monkeypatch.setattr(subprocess, "Popen", popen)
    asyncio.run(daemon_sweep.spawn_runner("py", "-c", "x", stdout=None, stderr=None, env={}))
    assert seen["argv"] == ["py", "-c", "x"]
    assert seen["stdin"] is subprocess.DEVNULL
    if os.name == "nt":
        assert seen["creationflags"]
    else:
        assert seen["start_new_session"] is True


def test_the_clock_reads_and_claims_the_queue_off_the_event_loop(repo, tmp_path):
    # claunch-6oxg6 (B): ``queue.status()`` in ``tick`` was the most sampled
    # frame of 33 loop stalls while the disk was saturated.
    q = queue(tmp_path)
    enqueue(q, repo, "a")
    seen = {}
    for name in ("status", "claim", "dispatch", "unattended"):
        real = getattr(q, name)

        def spy(*a, _real=real, _name=name, **k):
            seen.setdefault(_name, []).append(threading.current_thread())
            return _real(*a, **k)

        setattr(q, name, spy)
    loop = []

    async def run():
        loop.append(threading.current_thread())
        window = SimpleNamespace(status=lambda: {"holders": [{"cls": "targeted"}], "queue": []})
        await Clock(SimpleNamespace(get=lambda o: SimpleNamespace(exited=True)), q, window=window,
                    batch=True, policy=(5, 3600)).tick()

    asyncio.run(run())
    assert set(seen) == {"status", "claim", "dispatch", "unattended"}
    assert all(t is not loop[0] for ts in seen.values() for t in ts)


def test_the_clock_claims_a_background_job_only_on_an_idle_window(repo, tmp_path, monkeypatch):
    # While the worker lanes are off, the rule is unchanged: no holder and no
    # waiter (claunch-flg0f.2 keeps it as the fallback). The row is backdated
    # a minute, not a day: a day-old row is what the age bound cancels now.
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    with q.connect() as db:
        db.execute("UPDATE jobs SET created=created-60 WHERE id=?", (job["id"],))
    launched = []

    async def launch(*args, **kwargs):
        launched.append(args)
        return SimpleNamespace(pid=os.getpid(), returncode=None)

    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    # A user config that still carries the removed key changes nothing.
    monkeypatch.setattr(daemon_sweep.store, "daemon_config", lambda: {"delayed_sweep_starve": 60})
    busy = SimpleNamespace(status=lambda: {"holders": [{"cls": "targeted"}], "queue": []})
    asyncio.run(Clock(SimpleNamespace(), q, window=busy).tick())
    queued = SimpleNamespace(status=lambda: {"holders": [], "queue": [{"cls": "targeted"}]})
    asyncio.run(Clock(SimpleNamespace(), q, window=queued).tick())
    assert q.get(job["id"])["status"] == "queued" and not launched
    idle = SimpleNamespace(status=lambda: {"holders": [], "queue": []})
    asyncio.run(Clock(SimpleNamespace(), q, window=idle).tick())
    assert q.get(job["id"])["status"] == "running" and q.get(job["id"])["promoted"] == 0
    assert launched


def test_the_starve_setting_is_gone():
    from claude_launcher import store
    assert "delayed_sweep_starve" not in store.DAEMON_DEFAULTS
    assert not hasattr(mod, "STARVE_LIMIT")
    assert not hasattr(daemon_sweep, "starve_limit")


# --------------------------------------------------------------------------- #
# admit without --issue: the sync pause state, read-only (claunch-0vlgr)
# --------------------------------------------------------------------------- #
def admit_cli(tmp_path, repo, capsys, *issue):
    from claude_launcher import delayed_sweep_cli
    argv = ["admit", "--repo", str(repo), "--database", str(tmp_path / "jobs.sqlite3")]
    code = delayed_sweep_cli.main(argv + (["--issue", *issue] if issue else []))
    out = capsys.readouterr().out
    return code, (json.loads(out) if out.strip() else None)


def test_admit_without_an_issue_reports_an_unpaused_repository_as_open(repo, tmp_path, capsys):
    queue(tmp_path)
    code, state = admit_cli(tmp_path, repo, capsys)
    assert code == 0
    assert state["read_only"] is True and state["open"] is True and state["paused"] is False
    assert state["regression_pause"] == {"state": "none", "job": None, "repair_issue": None,
                                         "cleared_sha": None, "removed": "claunch-xavjh.4"}
    assert state["sync_pause"] == {"state": "none", "pauses": []}
    assert "admitted" not in state


def test_a_failed_sweep_leaves_admit_open_with_or_without_an_issue(repo, tmp_path, capsys):
    q = queue(tmp_path)
    bad, _ = enqueue(q, repo, "bad")
    q.finish(bad["id"], "failed", "receipt", "x")
    with q.connect() as db:  # a pause row older code left behind
        db.execute("INSERT INTO pauses(common,job) VALUES (?,?)", (q.common(repo), bad["id"]))
    code, state = admit_cli(tmp_path, repo, capsys)
    assert code == 0 and state["open"] is True and state["paused"] is False
    assert state["regression_pause"]["state"] == "none"
    assert admit_cli(tmp_path, repo, capsys, "other") == (0, {"admitted": "other"})


def test_admit_state_reads_the_sync_pause_and_does_not_guess_when_it_cannot(repo, tmp_path):
    from claude_launcher import delayed_sweep_cli
    q = queue(tmp_path)
    held = {"session": "sync1", "issue": "claunch-sync"}
    state = delayed_sweep_cli.admit_state(
        q, repo, sync_pause=lambda r: {"paused": True, "pause": held, "expired": []})
    assert state["open"] is False and state["paused"] is True
    assert state["sync_pause"] == {"state": "paused", "pauses": [held]}

    def unanswered(r):
        raise ValueError("the daemon did not answer the sync pause check")
    state = delayed_sweep_cli.admit_state(q, repo, sync_pause=unanswered)
    assert state["open"] is None and state["paused"] is None
    assert state["sync_pause"]["state"] == "unknown"
    assert "did not answer" in state["sync_pause"]["error"]


# --------------------------------------------------------------------------- #
# check-pause: kept for old workflows, always 0 since claunch-xavjh.4
# --------------------------------------------------------------------------- #
def check_pause_cli(tmp_path, repo, capsys, *extra):
    from claude_launcher import delayed_sweep_cli
    argv = ["check-pause", "--repo", str(repo), "--database", str(tmp_path / "jobs.sqlite3")]
    code = delayed_sweep_cli.main(argv + list(extra))
    return code, json.loads(capsys.readouterr().out)


def test_check_pause_exits_0_on_an_unpaused_repository(repo, tmp_path, capsys):
    queue(tmp_path)
    code, state = check_pause_cli(tmp_path, repo, capsys)
    assert code == 0
    assert state["paused"] is False and state["job"] is None and state["failures"] == []


def test_check_pause_exits_0_after_a_failed_sweep(repo, tmp_path, capsys):
    q = queue(tmp_path)
    bad, _ = enqueue(q, repo, "bad")
    q.finish(bad["id"], "failed", "receipt", json.dumps(["FAILED tests/test_x.py::t"]))
    code, state = check_pause_cli(tmp_path, repo, capsys)
    assert code == 0
    assert state["paused"] is False and state["job"] is None
    assert state["removed"] == "claunch-xavjh.4"
    code, state = check_pause_cli(tmp_path, repo, capsys, "--wake-on-landing")
    assert code == 0 and state["paused"] is False


def test_check_pause_reads_free_text_detail_as_one_line():
    from claude_launcher.delayed_sweep_cli import failure_lines
    assert failure_lines("runner died") == (["runner died"], 1)
    assert failure_lines("") == ([], 0)
    assert failure_lines('{"not": "a list"}') == (['{"not": "a list"}'], 1)


# --------------------------------------------------------------------------- #
# The operator's view and stop, any owner (claunch-xavjh.2)
# --------------------------------------------------------------------------- #
def test_the_operator_view_lists_every_owners_undecided_jobs_running_first(repo, tmp_path):
    q = queue(tmp_path)
    first, _ = enqueue(q, repo, "a")
    second, _ = enqueue(q, repo, "b")
    done, _ = enqueue(q, repo, "c")
    q.finish(done["id"], "passed", receipt="r.json")
    claimed = q.claim()
    assert claimed["id"] == first["id"]
    q.spawned(first["id"], 4242)
    view = q.operator_view()
    assert [j["job"] for j in view["jobs"]] == [first["id"], second["id"]]
    assert view["total"] == 2
    run = view["jobs"][0]
    assert run["status"] == "running" and run["pid"] == 4242
    assert run["background"] is True and run["owner"] == "leader"
    assert len(run["sha"]) == 12
    assert view["jobs"][1]["status"] == "queued"
    assert len(q.operator_view(limit=1)["jobs"]) == 1


def test_operator_stop_cancels_a_running_job_and_ends_its_runner(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.claim()
    q.spawned(job["id"], 4242)
    seen = []
    monkeypatch.setattr(mod, "stop_runner",
                        lambda pid: seen.append((pid, q.get(job["id"])["status"])) or pid)
    out = q.operator_stop(job["id"], "machine needed")
    # The row is cancelled before the runner is signalled, as in ``stop``.
    assert seen == [(4242, "cancelled")]
    assert out == {"job": job["id"], "pid": 4242, "stopped": 4242,
                   "requeued": False, "status": "cancelled"}
    assert "machine needed" in q.get(job["id"])["detail"]


def test_operator_stop_with_requeue_puts_the_job_back_to_wait(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.claim()
    q.spawned(job["id"], 4242)
    monkeypatch.setattr(mod, "stop_runner", lambda pid: pid)
    out = q.operator_stop(job["id"], "later", requeue=True)
    assert out["requeued"] is True and out["status"] == "queued"
    # A background job: the next claim needs an idle window again.
    assert q.claim(background=False) is None
    assert q.claim()["id"] == job["id"]


def test_operator_stop_cancels_a_waiting_job_without_a_signal(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    monkeypatch.setattr(mod, "stop_runner", lambda pid: pytest.fail("signalled a waiting job"))
    out = q.operator_stop(job["id"], "not needed")
    assert out["status"] == "cancelled" and out["stopped"] == 0


def test_operator_stop_before_the_pid_is_known_ends_the_runner_when_it_arrives(
        repo, tmp_path, monkeypatch):
    # The Window page's stop shares the session route's path through
    # ``spawned`` (claunch-h1gi4.2). Without requeue a claimed-but-unspawned
    # row is cancelled and nothing is signalled yet; the runner that starts a
    # moment later must still be ended, and only ``spawned`` can do it.
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.claim()
    assert q.get(job["id"])["pid"] == 0
    signalled = []
    monkeypatch.setattr(mod, "stop_runner", lambda pid: signalled.append(pid) or pid)
    out = q.operator_stop(job["id"], "machine needed")
    assert out["stopped"] == 0 and signalled == []
    assert out["status"] == "cancelled"
    assert q.spawned(job["id"], 4242) is True
    assert signalled == [4242], "the runner was left sweeping after its row was cancelled"


def test_operator_stop_re_reads_a_pid_recorded_before_the_cancel(repo, tmp_path, monkeypatch):
    # The other copy of the same race (review of claunch-h1gi4.2):
    # ``operator_stop`` and ``spawned`` are separate threads on separate
    # connections, so a spawn can record the pid between the row read and the
    # cancel. Only a running row has a runner to end, and the pid that matters
    # is the one on the row *after* the cancel.
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.claim()
    signalled = []
    monkeypatch.setattr(mod, "stop_runner", lambda pid: signalled.append(pid) or pid)
    real_cancel = mod.Queue.cancel

    def cancel_after_spawn(self, ident, reason):
        assert self.spawned(ident, 4242) is False    # it saw 'running'
        real_cancel(self, ident, reason)

    monkeypatch.setattr(mod.Queue, "cancel", cancel_after_spawn)
    out = q.operator_stop(job["id"], "machine needed")
    assert signalled == [4242], "the runner that spawned in the gap was left alive"
    assert out["pid"] == 4242 and out["stopped"] == 4242
    assert out["status"] == "cancelled"


def test_operator_stop_refusals(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    monkeypatch.setattr(mod, "stop_runner", lambda pid: pytest.fail("signalled"))
    with pytest.raises(LookupError):
        q.operator_stop("nope", "x")
    job, _ = enqueue(q, repo, "a")
    with pytest.raises(ValueError, match="reason"):
        q.operator_stop(job["id"], "  ")
    q.claim()
    # Claimed but no pid yet: the runner is still starting, a requeue would
    # queue a row that runner goes on to report on.
    with pytest.raises(ValueError, match="still starting"):
        q.operator_stop(job["id"], "x", requeue=True)
    assert q.get(job["id"])["status"] == "running"
    q.finish(job["id"], "passed", receipt="r.json")
    with pytest.raises(ValueError, match="no sweep to stop: passed"):
        q.operator_stop(job["id"], "x")


def test_operator_stop_refuses_a_covered_member(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    member, _ = enqueue(q, repo, "a")
    tip, _ = enqueue(q, repo, "b")
    q.dispatch(size=2, settle=0, now=time.time() + 10_000)
    assert q.get(member["id"])["status"] == "covered"
    monkeypatch.setattr(mod, "stop_runner", lambda pid: pytest.fail("signalled"))
    with pytest.raises(ValueError, match="covered by the batch tip"):
        q.operator_stop(member["id"], "x")
    assert q.operator_view()["jobs"][0]["covered"] == 1


def test_the_cli_lists_and_stops_any_owners_sweep(repo, tmp_path, capsys, monkeypatch):
    from claude_launcher import delayed_sweep_cli
    q = queue(tmp_path)
    db = str(q.database)
    job, _ = enqueue(q, repo, "a")
    q.claim()
    q.spawned(job["id"], 4242)
    monkeypatch.setattr(mod, "stop_runner", lambda pid: pid)
    assert delayed_sweep_cli.main(["list", "--database", db]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [j["job"] for j in listed["jobs"]] == [job["id"]]
    assert delayed_sweep_cli.main(["stop", "--job", job["id"], "--reason", "busy",
                                   "--requeue", "--database", db]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["requeued"] is True and out["status"] == "queued"
    # An unknown job is a refusal on stderr, not a traceback.
    assert delayed_sweep_cli.main(["stop", "--job", "nope", "--reason", "x",
                                   "--database", db]) != 0


# -- post-landing browser run (claunch-rq1x6) ----------------------------------


def _checkout_with_tool(tmp_path):
    checkout = tmp_path / "checkout"
    (checkout / "tools").mkdir(parents=True)
    (checkout / mod.BROWSER_TOOL).write_text("# stand-in: parser.add_argument('--post-landing')\n")
    return checkout


def _browser_runner(tmp_path, verdict, seen=None, **body):
    receipt = tmp_path / "post-receipt.json"
    receipt.write_text(json.dumps({"verdict": verdict, **body}))

    def run(cmd, **kwargs):
        if seen is not None:
            seen.append((cmd, kwargs))
        return subprocess.CompletedProcess(
            cmd, 1 if verdict == "regressed" else 0,
            stdout=("  regressed   a_browser.cjs: passed at abc, failed now -- Timeout\n"
                    if verdict == "regressed" else "")
            + f"verdict: {verdict} -- passed 1\nreceipt: {receipt}\nexit: 0\n", stderr="")
    return run, receipt


def test_the_browser_run_records_a_regression_beside_the_sweep_verdict(repo, tmp_path,
                                                                      monkeypatch):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.finish(job["id"], "passed", "sweep-receipt")
    checkout = _checkout_with_tool(tmp_path)
    seen = []
    run, receipt = _browser_runner(tmp_path, "regressed", seen)
    monkeypatch.setenv("CLAUNCH_WINDOW_GRANT_ID", "inherited")
    mod.run_browser(q, job["id"], checkout, tmp_path / "root", Path(sys.executable), -1,
                    runner=run)
    row = q.get(job["id"])
    assert row["status"] == "passed" and row["receipt"] == "sweep-receipt"
    assert row["browser"] == "regressed" and row["browser_receipt"] == str(receipt)
    assert "regressed   a_browser.cjs" in row["browser_detail"]
    assert row["browser_notified"] == 0
    cmd, kwargs = seen[0]
    assert cmd[1:] == [str(checkout / mod.BROWSER_TOOL), "--post-landing", "--repo",
                       str(checkout), "--tip", job["sha"], "--priority", "-1"]
    assert "CLAUNCH_WINDOW_GRANT_ID" not in kwargs["env"]
    assert kwargs["timeout"] == mod.BROWSER_PROCESS_LIMIT


# "unstable": a pass-to-fail the tool's recheck did not confirm (claunch-1u6u6.2).
@pytest.mark.parametrize("verdict", ["ok", "baseline", "unstable", "cannot_tell"])
def test_a_browser_run_without_a_regression_is_recorded_and_not_notified(repo, tmp_path,
                                                                         verdict):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.finish(job["id"], "passed")
    run, _ = _browser_runner(tmp_path, verdict)
    mod.run_browser(q, job["id"], _checkout_with_tool(tmp_path), tmp_path / "root",
                    Path(sys.executable), -1, runner=run)
    row = q.get(job["id"])
    assert row["browser"] == verdict and row["browser_notified"] == 1
    assert q.browser_unnotified() == []


def test_a_checkout_without_the_browser_tool_skips_the_run(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.finish(job["id"], "passed")
    mod.run_browser(q, job["id"], tmp_path / "empty", tmp_path / "root", Path(sys.executable),
                    -1, runner=lambda *a, **k: pytest.fail("ran"))
    assert q.get(job["id"])["browser"] == "skipped"


def test_a_checkout_whose_browser_tool_predates_post_landing_skips_the_run(repo, tmp_path):
    # claunch-kyyyf d-oldsha: a job queued before claunch-rq1x6 checks out a
    # browser_job.py without --post-landing; it is skipped, not run into exit 2.
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.finish(job["id"], "passed")
    checkout = tmp_path / "old"
    (checkout / "tools").mkdir(parents=True)
    (checkout / mod.BROWSER_TOOL).write_text("parser.add_argument('--repeats')\n")
    mod.run_browser(q, job["id"], checkout, tmp_path / "root", Path(sys.executable),
                    -1, runner=lambda *a, **k: pytest.fail("ran"))
    row = q.get(job["id"])
    assert row["browser"] == "skipped"
    assert "--post-landing" in row["browser_detail"]
    assert "claunch-rq1x6" in row["browser_detail"]


def test_one_browser_run_per_repository_at_a_time(repo, tmp_path):
    q = queue(tmp_path)
    first, _ = enqueue(q, repo, "a")
    second, _ = enqueue(q, repo, "b")
    assert q.browser_begin(first["id"], now=1000.0)
    assert not q.browser_begin(second["id"], now=1001.0)
    row = q.get(second["id"])
    assert row["browser"] == "skipped" and first["id"] in row["browser_detail"]
    # A run older than the stale limit is taken as dead.
    assert q.browser_begin(second["id"], now=1000.0 + mod.BROWSER_STALE + 1)


def test_a_browser_run_past_its_process_limit_cannot_tell(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.finish(job["id"], "passed")

    def run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
    mod.run_browser(q, job["id"], _checkout_with_tool(tmp_path), tmp_path / "root",
                    Path(sys.executable), -1, runner=run)
    row = q.get(job["id"])
    assert row["browser"] == "cannot_tell" and "stopped" in row["browser_detail"]


def test_an_unreadable_browser_result_cannot_tell_with_the_output(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.finish(job["id"], "passed")
    run = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 2, stdout="",
                                                         stderr="cannot tell: no NODE_PATH\n")
    mod.run_browser(q, job["id"], _checkout_with_tool(tmp_path), tmp_path / "root",
                    Path(sys.executable), -1, runner=run)
    row = q.get(job["id"])
    assert row["browser"] == "cannot_tell" and "no NODE_PATH" in row["browser_detail"]


def test_the_runner_runs_the_browser_job_only_after_a_final_verdict(repo, tmp_path,
                                                                    monkeypatch):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    command = subprocess.list2cmdline([sys.executable, "-c", "print('3 passed in 0.1s')"])
    with q.connect() as db:
        db.execute("UPDATE jobs SET command=? WHERE id=?", (command, job["id"]))
    q.claim()
    grant = test_window.WindowGrant("sweep", "unit", 1, "inherited", 0, None, _owns=False)
    monkeypatch.setattr(test_window, "acquire", lambda cls, **kw: grant)
    called = []
    monkeypatch.setattr(mod, "run_browser", lambda *a, **k: called.append(a[1]))
    mod.run_one(q, job["id"], tmp_path / "scratch")
    assert q.get(job["id"])["status"] == "passed" and called == [job["id"]]


@pytest.mark.parametrize("verdict, runs", [("passed", True), ("failed", True), ("retry", False)])
def test_a_sharded_sweep_runs_the_browser_job_after_its_verdict(repo, tmp_path, monkeypatch,
                                                               verdict, runs):
    """The default sweep runs in shards (claunch-xavjh.3); the browser run
    follows that verdict the same way it follows a single sweep's."""
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    command = subprocess.list2cmdline([sys.executable, "-c", "print('3 passed in 0.1s')"])
    with q.connect() as db:
        db.execute("UPDATE jobs SET command=? WHERE id=?", (command, job["id"]))
    q.claim()
    monkeypatch.setattr(mod, "shard_count", lambda *a: 4)
    monkeypatch.setattr(mod, "run_shards",
                        lambda queue_, ident, *a: queue_.finish(ident, verdict, None))
    called = []
    monkeypatch.setattr(mod, "run_browser", lambda *a, **k: called.append(a[1]))
    mod.run_one(q, job["id"], tmp_path / "scratch")
    assert q.get(job["id"])["status"] == verdict
    assert called == ([job["id"]] if runs else [])


def test_a_browser_regression_is_delivered_once_to_the_owner(repo, tmp_path):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    q.finish(job["id"], "passed")
    asyncio.run(Clock(SimpleNamespace(get=lambda o: SimpleNamespace(
        exited=False, deliver=lambda n: asyncio.sleep(0, True))), q).tick())
    receipt = tmp_path / "post.json"
    receipt.write_text(json.dumps({"regressed": ["a_browser.cjs"], "previous": {"a_browser.cjs": {"outcome": "passed", "tip": "abc"}},
                                   "failures": {"a_browser.cjs": "TimeoutError: 120000ms"}}))
    q.browser_finish(job["id"], "regressed", str(receipt), "regressed a_browser.cjs")
    notices = []

    async def deliver(notice):
        notices.append(notice)
        return True
    manager = SimpleNamespace(get=lambda owner: SimpleNamespace(exited=False, deliver=deliver))
    asyncio.run(Clock(manager, q).tick())
    asyncio.run(Clock(manager, q).tick())
    assert len(notices) == 1
    assert "browser regressed" in notices[0] and "receipt:" in notices[0]
    # claunch-kyyyf d-regressed: report only, no fix issue.
    assert "opens no fix issue" in notices[0] and "claunch-ayxtq" in notices[0]
    assert job["sha"] in notices[0] and "a_browser.cjs (passed on abc): TimeoutError" in notices[0]
    assert q.get(job["id"])["browser_notified"] == 1


# --- the waiting queue's bounds and the lane-B claim rule (claunch-flg0f.2) ---


def test_a_background_sweep_starts_while_lane_a_runs_targeted_tests(repo, tmp_path, monkeypatch):
    # The old rule asked for a window with no holder and no waiter; a machine
    # that always runs targeted tests never gives one, and no sweep started in
    # 50 hours. Under lanes the rule is lane B's free width, and the sweep's
    # grant is held to lane B, so lane A keeps running beside it.
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    launched = []

    async def launch(*args, **kwargs):
        launched.append(args)
        return SimpleNamespace(pid=os.getpid(), returncode=None)

    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    targeted = SimpleNamespace(status=lambda: {
        "holders": [{"cls": "targeted"}], "queue": [{"cls": "targeted"}],
        "lanes": {"targeted": 3, "sweep": 4, "shared": 1,
                  "targeted_used": 3, "sweep_used": 0}})
    asyncio.run(Clock(SimpleNamespace(), q, window=targeted).tick())
    assert launched and q.get(job["id"])["status"] == "running"


def test_a_full_lane_b_leaves_the_sweep_waiting(repo, tmp_path, monkeypatch):
    q = queue(tmp_path)
    job, _ = enqueue(q, repo, "a")
    launched = []

    async def launch(*args, **kwargs):
        launched.append(args)
        return SimpleNamespace(pid=os.getpid(), returncode=None)

    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    full = SimpleNamespace(status=lambda: {
        "holders": [{"cls": "sweep"}], "queue": [],
        "lanes": {"targeted": 3, "sweep": 4, "shared": 1,
                  "targeted_used": 0, "sweep_used": 4}})
    asyncio.run(Clock(SimpleNamespace(), q, window=full).tick())
    assert not launched and q.get(job["id"])["status"] == "queued"


def test_the_lane_refusal_is_logged_once_per_transition(repo, tmp_path, caplog):
    # Where the sweep stops is the first question an operator asks; the old
    # rule answered it in silence (claunch-flg0f.2).
    q = queue(tmp_path)
    enqueue(q, repo, "a")
    full = SimpleNamespace(status=lambda: {
        "holders": [], "queue": [],
        "lanes": {"targeted": 3, "sweep": 4, "shared": 1,
                  "targeted_used": 0, "sweep_used": 4}})
    with caplog.at_level("INFO", logger="claunch.daemon.delayed_sweep"):
        clock = Clock(SimpleNamespace(), q, window=full)
        for _ in range(3):
            asyncio.run(clock.tick())
    lines = [r for r in caplog.records if "lane B has no free worker" in r.getMessage()]
    assert len(lines) == 1


def test_the_queue_cap_cancels_the_oldest_waiting_merges(repo, tmp_path):
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abcd"))
    out = q.trim(keep=2, max_age=0)
    assert out["capped"] == 2 and out["expired"] == 0
    assert [q.get(j["id"])["status"] for j in jobs] == ["cancelled", "cancelled", "queued", "queued"]
    detail = q.get(jobs[0]["id"])["detail"]
    assert detail.startswith("cancelled: queue cap:") and "newest 2" in detail


def test_the_age_bound_cancels_what_waited_too_long(repo, tmp_path):
    q = queue(tmp_path)
    old, _ = enqueue(q, repo, "old")
    fresh, _ = enqueue(q, repo, "fresh")
    with q.connect() as db:
        db.execute("UPDATE jobs SET created=created-90000 WHERE id=?", (old["id"],))
    out = q.trim(keep=0, max_age=86400)
    assert out["expired"] == 1 and out["capped"] == 0
    assert q.get(old["id"])["status"] == "cancelled"
    assert "expired: waited" in q.get(old["id"])["detail"]
    assert q.get(fresh["id"])["status"] == "queued"


def test_a_dropped_tip_takes_the_merges_it_covered_with_it(repo, tmp_path):
    # ``cancel`` hands a tip's covered merges back to the pool; the bound must
    # not, or the cap would only move the same work one row down.
    q = queue(tmp_path)
    jobs = merges(q, repo, list("abc"))
    q.dispatch(3, 0)
    assert {q.get(j["id"])["status"] for j in jobs[:2]} == {"covered"}
    with q.connect() as db:  # the tip is the row the age bound has to reach
        db.execute("UPDATE jobs SET created=created-90000 WHERE id=?", (jobs[2]["id"],))
    out = q.trim(keep=0, max_age=86400)
    assert out["covered"] == 2
    assert [q.get(j["id"])["status"] for j in jobs] == ["cancelled"] * 3
    assert "its batch tip" in q.get(jobs[0]["id"])["detail"]


def test_a_repair_row_survives_both_bounds(repo, tmp_path):
    # A repair (priority >= 0) is an operator's ask, not a waiting merge.
    q = queue(tmp_path)
    bad = failed_on(q, repo)
    q.remeasure(repo, bad["id"], "looks intermittent")
    with q.connect() as db:
        db.execute("UPDATE jobs SET created=created-90000 WHERE id=?", (bad["id"],))
    q.trim(keep=0, max_age=3600)
    assert q.get(bad["id"])["status"] == "queued"


def test_a_trimmed_job_keeps_the_reason_the_operator_reads(repo, tmp_path):
    q = queue(tmp_path)
    jobs = merges(q, repo, list("ab"))
    q.trim(keep=1, max_age=86400)
    asked = q.bounds(keep=1, max_age=86400, limit=10)
    assert asked["queue_max"] == 1 and asked["max_age"] == 86400
    dropped = {row["id"]: row["detail"] for row in asked["dropped"]}
    assert jobs[0]["id"] in dropped and "queue cap" in dropped[jobs[0]["id"]]
    common = q.common(repo)
    assert asked["waiting"][common]["waiting"] == 1


def test_queue_policy_reads_the_settings_and_zero_turns_a_bound_off(monkeypatch):
    assert mod.queue_policy({}) == (mod.QUEUE_MAX, mod.QUEUE_MAX_AGE)
    assert mod.queue_policy({"delayed_sweep_queue_max": 0}) == (0, mod.QUEUE_MAX_AGE)
    assert mod.queue_policy({"delayed_sweep_queue_max": 0,
                             "delayed_sweep_max_age": 0}) is None
    # A typo must not start cancelling work.
    assert mod.queue_policy({"delayed_sweep_queue_max": "many"}) is None
    from claude_launcher import store
    assert store.DAEMON_DEFAULTS["delayed_sweep_queue_max"] == mod.QUEUE_MAX
    assert store.DAEMON_DEFAULTS["delayed_sweep_max_age"] == mod.QUEUE_MAX_AGE


def test_the_clock_drops_what_the_bounds_refuse_and_runs_the_rest(repo, tmp_path, monkeypatch):
    # The bounds are only real if the tick applies them: an old row is
    # cancelled with its reason and the fresh one is claimed.
    q = queue(tmp_path)
    old, _ = enqueue(q, repo, "old")
    fresh, _ = enqueue(q, repo, "fresh")
    with q.connect() as db:
        db.execute("UPDATE jobs SET created=created-90000 WHERE id=?", (old["id"],))
    launched = []

    async def launch(*args, **kwargs):
        launched.append(args)
        return SimpleNamespace(pid=os.getpid(), returncode=None)

    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    idle = SimpleNamespace(status=lambda: {"holders": [], "queue": []})
    asyncio.run(Clock(SimpleNamespace(), q, window=idle).tick())
    assert q.get(old["id"])["status"] == "cancelled"
    assert q.get(old["id"])["detail"].startswith("cancelled: expired:")
    assert q.get(fresh["id"])["status"] == "running" and launched


def test_a_memory_refused_tick_still_trims_the_queue(repo, tmp_path, monkeypatch,
                                                     caplog):
    """claunch-flg0f.2.1: the trim runs before the memory gate.

    The gate used to return before ``Queue.trim``, so the ticks that could
    claim nothing were exactly the ticks where the queue grew past its cap:
    on 2026-11-25 the guard refused 27 claims while the queue reached 112
    rows. A trim is one sqlite write and starts no runner, so it runs on a
    refused tick too -- and the refusal is still logged once.
    """
    q = queue(tmp_path)
    old, _ = enqueue(q, repo, "old")
    fresh, _ = enqueue(q, repo, "fresh")
    monkeypatch.setattr(daemon_sweep.store, "daemon_config",
                        lambda: {"delayed_sweep_queue_max": 1,
                                 "delayed_sweep_max_age": 0})
    from claude_launcher.daemon import memory_guard
    monkeypatch.setattr(memory_guard, "admission_refusal",
                        lambda what, **kw: "the machine is over its memory limit")
    started = []

    async def launch(*args, **kwargs):
        started.append(args)
        return SimpleNamespace(pid=os.getpid(), returncode=None)

    monkeypatch.setattr(daemon_sweep, "spawn_runner", launch)
    clock = Clock(SimpleNamespace(), q)
    with caplog.at_level(logging.WARNING, logger="claunch.daemon.delayed_sweep"):
        asyncio.run(clock.tick())
        asyncio.run(clock.tick())
    # The cap held even though nothing could be claimed.
    assert q.get(old["id"])["status"] == "cancelled"
    assert q.get(fresh["id"])["status"] == "queued"
    assert not started
    refusals = [r for r in caplog.records if "not claiming a job" in r.getMessage()]
    assert len(refusals) == 1, [r.getMessage() for r in refusals]
    trimmed = [r for r in caplog.records if "trimmed the waiting queue" in r.getMessage()]
    assert len(trimmed) == 1, [r.getMessage() for r in trimmed]


def test_the_trim_keeps_running_when_the_window_is_full(repo, tmp_path, monkeypatch):
    """The window gate is the other early return; the cap does not wait for it."""
    q = queue(tmp_path)
    old, _ = enqueue(q, repo, "old")
    fresh, _ = enqueue(q, repo, "fresh")
    monkeypatch.setattr(daemon_sweep.store, "daemon_config",
                        lambda: {"delayed_sweep_queue_max": 1,
                                 "delayed_sweep_max_age": 0})
    busy = SimpleNamespace(status=lambda: {"holders": [{"cls": "targeted"}],
                                           "queue": []})
    asyncio.run(Clock(SimpleNamespace(), q, window=busy).tick())
    assert q.get(old["id"])["status"] == "cancelled"
    assert q.get(fresh["id"])["status"] == "queued"


def test_the_runner_waits_only_a_short_time_for_its_window():
    # The daemon claims a job only after it saw room; waiting the full
    # MAX_WAIT spent the attempt on a race and parked the job as stuck.
    tree = ast.parse(TOOL.read_text(encoding="utf-8"))
    waits = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and getattr(n.func, "attr", "") == "acquire"]
    assert waits, "tools/sweep.py must ask the window for a grant"
    passed = {k.arg: k.value for k in waits[0].keywords}["wait"]
    assert isinstance(passed, ast.Name), "the wait must be a named constant"
    values = {t.id: ast.literal_eval(n.value) for n in tree.body
              if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
              for t in n.targets if isinstance(t, ast.Name)}
    assert values[passed.id] == 120
    from claude_launcher.daemon import window as window_mod
    assert values[passed.id] < window_mod.MAX_WAIT
