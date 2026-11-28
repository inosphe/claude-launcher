"""GET /api/sessions/<name>/sweeps and POST .../sweeps/<job>/stop (claunch-h1gi4).

The session's header line shows the delayed-sweep jobs it enqueued that have
not reached a verdict yet, and one button that ends such a job's runner:

D1 the read returns only this session's jobs, with the runner's liveness, the
   batch tip's covered count and the attempt number
D2 no job (and a job that already has a verdict) is not returned -- the line
   is for what is still waiting
D3 a stopped job moves to ``cancelled`` and its runner is signalled
D4 another session's job is refused (404) and left alone; a job already
   decided is refused (409)
D5 a cancelled job is not claimed again by the clock's dead-runner path
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import delayed_sweep as mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager

TOOL = Path(__file__).resolve().parents[1] / "tools" / "sweep.py"
BEARER = {"Authorization": "Bearer sekrit"}


def git(repo, *args):
    return mod.git(repo, *args)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "test@example.com"),
                 ("config", "user.name", "test")):
        git(path, *args)
    (path / "base").write_text("base")
    git(path, "add", ".")
    git(path, "commit", "-qm", "base")
    git(path, "branch", "-M", "master")
    return path


def merge(repo, name):
    git(repo, "switch", "-qc", name)
    (repo / name).write_text(name)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", name)
    git(repo, "switch", "-q", "master")
    git(repo, "merge", "--no-ff", "-qm", "merge " + name, name)
    return git(repo, "rev-parse", "HEAD")


def enqueue(repo, name, owner):
    sha = merge(repo, name)
    return mod.Queue().enqueue(repo, sha, name, owner, TOOL)


def with_client(names, body):
    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        known = {n: SimpleNamespace(sdef=SimpleNamespace(name=n, cwd=".")) for n in names}
        real_get = manager.get

        def get(name):
            return known[name] if name in known else real_get(name)

        manager.get = get
        app = build_app(manager, "sekrit", started_at=time.monotonic())
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client)
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())


# -- the read -----------------------------------------------------------------

def test_the_read_lists_only_this_sessions_undecided_jobs(home, repo, monkeypatch):
    sess = enqueue(repo, "s1", "s16")
    other = enqueue(repo, "s2", "s99")

    async def body(client):
        resp = await client.get("/api/sessions/s16/sweeps", headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert data["session"] == "s16"
        ids = [r["job"] for r in data["sweeps"]]
        assert ids == [sess["id"]], ids
        row = data["sweeps"][0]
        assert row["sha"] == sess["sha"][:12]
        assert row["status"] in ("queued", "pending", "retry")
        assert row["issue"] == "s1"
        assert row["live"] is False          # no runner was ever started
        assert row["covered"] == 0

        # The other session's job is not in this session's list.
        mine = await (await client.get("/api/sessions/s99/sweeps", headers=BEARER)).json()
        assert [r["job"] for r in mine["sweeps"]] == [other["id"]]

    with_client(["s16", "s99"], body)


def test_a_job_with_a_verdict_is_not_listed(home, repo):
    job = enqueue(repo, "s1", "s16")
    mod.Queue().finish(job["id"], "passed", receipt="r.json")

    async def body(client):
        data = await (await client.get("/api/sessions/s16/sweeps", headers=BEARER)).json()
        assert data["sweeps"] == []

    with_client(["s16"], body)


def test_no_jobs_is_an_empty_list_not_an_error(home, repo):
    async def body(client):
        resp = await client.get("/api/sessions/s16/sweeps", headers=BEARER)
        assert resp.status == 200
        assert (await resp.json())["sweeps"] == []

    with_client(["s16"], body)


def test_the_read_builds_the_queue_off_the_event_loop(home, repo, monkeypatch):
    """A handler opens the queue in a pool thread, not on the loop.

    ``Queue()`` opens -- and on a fresh or older file migrates -- the SQLite
    file. Built on the event loop, that disk wait (and, behind a slow writer,
    the lock wait that ended in "database is locked") sat in front of every
    request (claunch-flg0f.1).
    """
    enqueue(repo, "s1", "s16")
    built = []
    real = mod.Queue

    class Recording(real):
        def __init__(self, *args, **kwargs):
            built.append(threading.current_thread())
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(mod, "Queue", Recording)

    async def body(client):
        loop_thread = threading.current_thread()
        resp = await client.get("/api/sessions/s16/sweeps", headers=BEARER)
        assert resp.status == 200
        assert built, "the handler never built a queue"
        assert all(t is not loop_thread for t in built), built

    with_client(["s16"], body)


def test_the_read_requires_a_token(home, repo):
    async def body(client):
        assert (await client.get("/api/sessions/s16/sweeps")).status == 401

    with_client(["s16"], body)


def test_a_live_runner_and_a_batch_tip_are_reported(home, repo):
    # A runner the clock claimed keeps a pid, and a batch tip counts the merges
    # it answers for -- both facts the header line shows and nothing else in
    # this read would carry.
    q = mod.Queue()
    older = enqueue(repo, "s1", "s16")
    tip = enqueue(repo, "s2", "s16")
    q.claim()                                   # takes the older merge, running
    # A pid that is really alive, so the liveness probe answers from a process
    # rather than from a stub: this test is about that probe's reading.
    q.spawned(older["id"], os.getpid())
    q.dispatch(size=2, settle=0, now=time.time() + 10_000)   # forms a tip of the second
    assert q.get(tip["id"])["status"] != "running"

    async def body(client):
        data = await (await client.get("/api/sessions/s16/sweeps", headers=BEARER)).json()
        rows = {r["job"]: r for r in data["sweeps"]}
        assert set(rows) == {older["id"], tip["id"]}, rows
        assert rows[older["id"]]["live"] is True
        assert rows[older["id"]]["pid"] == os.getpid()
        assert rows[older["id"]]["status"] == "running"

    with_client(["s16"], body)


def test_the_batch_tips_covered_count_is_on_its_own_row(home, repo):
    q = mod.Queue()
    first = enqueue(repo, "s1", "s16")
    second = enqueue(repo, "s2", "s16")
    q.dispatch(size=2, settle=0, now=time.time() + 10_000)
    tip = q.get(second["id"])
    assert tip["status"] == "queued"
    assert q.get(first["id"])["status"] == "covered"

    async def body(client):
        data = await (await client.get("/api/sessions/s16/sweeps", headers=BEARER)).json()
        rows = {r["job"]: r for r in data["sweeps"]}
        assert rows[second["id"]]["covered"] == 1
        # The covered merge keeps its own line -- it is unswept until the tip
        # answers -- and names the batch that will answer for it
        # (claunch-h1gi4 review, finding 2). The tip carries the count.
        assert first["id"] in rows
        assert rows[first["id"]]["status"] == "covered"
        assert rows[first["id"]]["covered_by"] == second["id"]
        assert rows[first["id"]]["covered"] == 0

    with_client(["s16"], body)


def test_a_covered_merge_stays_on_the_line_of_the_session_that_enqueued_it(home, repo):
    """The batch tip belongs to another session; the covered merge is mine.

    ``dispatch`` gives the tip to the newest merge's owner, so a merge that
    joined somebody else's batch used to vanish from its own session's line
    while the merge was still unswept (claunch-h1gi4 review, finding 2).
    """
    q = mod.Queue()
    mine = enqueue(repo, "s1", "s16")
    theirs = enqueue(repo, "s2", "s99")          # newer, so s99 gets the tip
    q.dispatch(size=2, settle=0, now=time.time() + 10_000)
    assert q.get(mine["id"])["status"] == "covered"
    assert q.get(theirs["id"])["status"] == "queued"

    async def body(client):
        data = await (await client.get("/api/sessions/s16/sweeps", headers=BEARER)).json()
        rows = {r["job"]: r for r in data["sweeps"]}
        assert mine["id"] in rows, rows            # still mine to wait on
        assert theirs["id"] not in rows            # not my job
        assert rows[mine["id"]]["covered_by"] == theirs["id"]

    with_client(["s16", "s99"], body)


def test_a_covered_merge_leaves_the_line_once_the_tip_has_a_verdict(home, repo):
    """Covered is only "not yet": a decided tip is the merge's verdict too."""
    q = mod.Queue()
    mine = enqueue(repo, "s1", "s16")
    theirs = enqueue(repo, "s2", "s99")
    q.dispatch(size=2, settle=0, now=time.time() + 10_000)
    assert q.get(mine["id"])["status"] == "covered"
    q.finish(theirs["id"], "passed", receipt="r.json")

    async def body(client):
        data = await (await client.get("/api/sessions/s16/sweeps", headers=BEARER)).json()
        assert [r["job"] for r in data["sweeps"]] == []

    with_client(["s16", "s99"], body)


# -- the stop ------------------------------------------------------------------

def test_a_covered_merge_is_not_stopped_through_its_own_row(home, repo, monkeypatch):
    """The batch tip owns the runner; stopping the member would leave it unswept."""
    q = mod.Queue()
    mine = enqueue(repo, "s1", "s16")
    theirs = enqueue(repo, "s2", "s99")
    q.dispatch(size=2, settle=0, now=time.time() + 10_000)
    assert q.get(mine["id"])["status"] == "covered"
    signalled = []
    monkeypatch.setattr(mod, "stop_runner", lambda pid: signalled.append(pid) or 0)

    async def body(client):
        resp = await client.post(f"/api/sessions/s16/sweeps/{mine['id']}/stop",
                                 headers=BEARER, json={"reason": "x"})
        assert resp.status == 409, await resp.text()
        assert "covered" in (await resp.json()).get("error", "")
        # The row must still be covered: a refused stop changes nothing.
        assert mod.Queue().get(mine["id"])["status"] == "covered"
        assert signalled == []

    with_client(["s16", "s99"], body)


def test_stop_cancels_the_job_and_signals_its_runner(home, repo, monkeypatch):
    job = enqueue(repo, "s1", "s16")
    q = mod.Queue()
    claimed = q.claim()
    assert claimed["id"] == job["id"]
    q.spawned(job["id"], 4242)
    signalled = []
    # What the row says at the moment the runner is signalled: the cancel has
    # to be on the board already, or a clock tick landing in between reads a
    # live-looking runner it retries (claunch-h1gi4).
    seen = []

    def stop(pid):
        seen.append(mod.Queue().get(job["id"])["status"])
        signalled.append(pid)
        return pid

    monkeypatch.setattr(mod, "stop_runner", stop)

    async def body(client):
        resp = await client.post(f"/api/sessions/s16/sweeps/{job['id']}/stop",
                                 json={"reason": "done waiting"}, headers=BEARER)
        assert resp.status == 200, await resp.text()
        data = await resp.json()
        assert data["stopped"] == 4242
        assert signalled == [4242]
        assert seen == ["cancelled"]      # the row was cancelled first
        assert q.get(job["id"])["status"] == "cancelled"
        assert "done waiting" in q.get(job["id"])["detail"]
        assert data["sweeps"] == []          # the cancelled job is not listed

    with_client(["s16"], body)


def test_stop_refuses_another_sessions_job_and_leaves_it(home, repo, monkeypatch):
    job = enqueue(repo, "s1", "s99")
    mod.Queue().claim()
    signalled = []
    monkeypatch.setattr(mod, "stop_runner",
                        lambda pid: signalled.append(pid) or pid)

    async def body(client):
        resp = await client.post(f"/api/sessions/s16/sweeps/{job['id']}/stop",
                                 json={}, headers=BEARER)
        assert resp.status == 404, await resp.text()
        assert signalled == []               # nothing was signalled
        assert mod.Queue().get(job["id"])["status"] == "running"

    with_client(["s16"], body)


def test_stop_refuses_a_job_that_already_has_a_verdict(home, repo, monkeypatch):
    job = enqueue(repo, "s1", "s16")
    mod.Queue().finish(job["id"], "passed", receipt="r.json")
    monkeypatch.setattr(mod, "stop_runner", lambda pid: pytest.fail("signalled a decided job"))

    async def body(client):
        resp = await client.post(f"/api/sessions/s16/sweeps/{job['id']}/stop",
                                 json={}, headers=BEARER)
        assert resp.status == 409, await resp.text()
        assert mod.Queue().get(job["id"])["status"] == "passed"

    with_client(["s16"], body)


def test_stopping_a_cancelled_job_twice_is_refused(home, repo, monkeypatch):
    # A second press on a job already stopped is a 409, not another signal:
    # the runner is gone, and its pid may belong to a stranger by then.
    job = enqueue(repo, "s1", "s16")
    q = mod.Queue()
    q.claim()
    q.spawned(job["id"], os.getpid())
    signalled = []
    monkeypatch.setattr(mod, "stop_runner", lambda pid: signalled.append(pid) or pid)

    async def body(client):
        first = await client.post(f"/api/sessions/s16/sweeps/{job['id']}/stop",
                                  json={}, headers=BEARER)
        assert first.status == 200, await first.text()
        second = await client.post(f"/api/sessions/s16/sweeps/{job['id']}/stop",
                                   json={}, headers=BEARER)
        assert second.status == 409, await second.text()
        assert signalled == [os.getpid()]     # only the first press signalled

    with_client(["s16"], body)


def test_stop_of_an_unknown_job_is_a_404(home, repo):
    async def body(client):
        resp = await client.post("/api/sessions/s16/sweeps/nope/stop", json={}, headers=BEARER)
        assert resp.status == 404, await resp.text()

    with_client(["s16"], body)


def test_a_cancelled_job_is_not_claimed_again(home, repo, monkeypatch):
    # The dead-runner path in Queue.claim is what would restart a sweep whose
    # runner just died; cancelling first is what keeps it from doing so.
    job = enqueue(repo, "s1", "s16")
    q = mod.Queue()
    q.claim()
    q.spawned(job["id"], 1)                  # a pid that is not alive
    q.cancel(job["id"], "stopped from the session header")
    assert q.claim() is None
    assert q.get(job["id"])["status"] == "cancelled"


# -- the runner stop itself ------------------------------------------------------

@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_stop_runner_ends_the_group_and_the_tree(home):
    # A runner leads its own group and the sweep's pytest tree inherits it, so
    # ending the runner has to take the tree with it -- that is the whole
    # reason this is not `Queue.cancel`.
    import signal
    import subprocess
    import sys

    runner = subprocess.Popen(
        [sys.executable, "-c",
         "import subprocess,sys,time;"
         "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)']);"
         "print(p.pid, flush=True); time.sleep(120)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=True,
        text=True)
    # Reap the runner as soon as it exits. Left unreaped it stays a zombie in
    # its own group, `killpg(pgid, 0)` keeps answering, and stop_runner waits
    # out the whole STOP_GRACE (5 s) before its SIGKILL -- a real runner's
    # parent is the daemon, which reaps it.
    reaper = threading.Thread(target=runner.wait, daemon=True)
    reaper.start()
    try:
        tree_pid = int(runner.stdout.readline().strip())   # the tree is up
        assert os.getpgid(runner.pid) == runner.pid
        assert os.getpgid(tree_pid) == runner.pid
        assert mod.stop_runner(runner.pid) == runner.pid
        reaper.join(timeout=15)
        assert runner.poll() is not None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and _alive(tree_pid):
            time.sleep(0.05)
        assert not _alive(tree_pid), "the runner's tree survived the stop"
    finally:
        if runner.poll() is None:
            runner.kill()
            runner.wait()


@pytest.mark.skipif(os.name == "nt",
                    reason="POSIX process groups and signals; Windows uses taskkill /T")
def test_stop_runner_kills_a_group_that_ignores_sigterm(home, monkeypatch):
    # The SIGKILL after STOP_GRACE (claunch-vdmki): a runner and a tree that
    # ignore SIGTERM outlive the first signal, so only the second one ends
    # them. SIG_IGN survives fork and exec, so the tree inherits it.
    import signal
    import subprocess
    import sys

    monkeypatch.setattr(mod, "STOP_GRACE", 0.3)
    runner = subprocess.Popen(
        [sys.executable, "-c",
         "import signal,subprocess,sys,time;"
         "signal.signal(signal.SIGTERM, signal.SIG_IGN);"
         "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)']);"
         "print(p.pid, flush=True); time.sleep(120)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=True,
        text=True)
    reaper = threading.Thread(target=runner.wait, daemon=True)
    reaper.start()
    try:
        tree_pid = int(runner.stdout.readline().strip())   # the tree is up
        assert os.getpgid(tree_pid) == runner.pid
        started = time.monotonic()
        assert mod.stop_runner(runner.pid) == runner.pid
        elapsed = time.monotonic() - started
        # SIGTERM alone ended nothing: the whole grace ran out first.
        assert elapsed >= 0.3, elapsed
        reaper.join(timeout=5)
        assert runner.returncode == -signal.SIGKILL
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and _alive(tree_pid):
            time.sleep(0.02)
        assert not _alive(tree_pid), "the tree survived the SIGKILL"
    finally:
        # Kill the whole group: runner.kill() alone leaves the tree, which
        # ignores SIGTERM and would sleep out its 120 s after a failure.
        try:
            os.killpg(runner.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        runner.wait()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_stop_runner_reports_nothing_for_a_pid_that_is_gone(home):
    # Nothing to end: no pid, and a number no process wears. Neither may be
    # signalled -- a pid is not a durable name.
    assert mod.stop_runner(0) == 0
    assert mod.stop_runner(2 ** 22 + 12_345) == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_stop_runner_refuses_a_pid_that_does_not_lead_its_group(home):
    # A recycled pid that belongs to somebody's child, not their group leader,
    # is not a runner: signalling its group would hit unrelated processes.
    import subprocess
    import sys

    parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                              stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        # The parent leads its group; a plain child of ours does not.
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                 stdin=subprocess.DEVNULL)
        try:
            assert os.getpgid(child.pid) != child.pid
            assert mod.stop_runner(child.pid) == 0
            assert child.poll() is None      # left alone
        finally:
            child.kill()
            child.wait()
    finally:
        parent.kill()
        parent.wait()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_stop_runner_still_ends_a_tree_whose_runner_died(home):
    # A runner that died without reporting leaves its pytest tree running in
    # the group it led. The pid is gone (`getpgid` raises for it), so
    # leadership alone would answer "nothing to end" and the sweep would keep
    # running invisibly -- `group_alive` is what finds it.
    import signal
    import subprocess
    import sys

    import claude_launcher.delayed_sweep as ds

    runner = subprocess.Popen(
        [sys.executable, "-c",
         f"import subprocess,sys,time;"
         f"p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)']);"
         f"print(p.pid, flush=True); time.sleep(120)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=True, text=True)
    try:
        tree_pid = int(runner.stdout.readline().strip())
        pgid = runner.pid
        assert ds._leads_own_group(pgid)         # it leads its own group ...
        os.kill(runner.pid, signal.SIGKILL)      # the runner dies; the tree does not
        runner.wait(timeout=10)
        # ... and the leadership is what the kill takes away. Poll for that
        # state instead of sleeping a guessed 0.5 s. The assertion above says
        # the predicate held before the death, so a wait that never sees it
        # turn false cannot pass this: the 5 s cap expires and the assertion
        # below fails (claunch-cc1j6).
        deadline = time.monotonic() + 5
        while ds._leads_own_group(pgid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not ds._leads_own_group(pgid)     # the pid is gone
        assert ds.group_alive(pgid)              # but its group still sweeps
        assert ds.stop_runner(pgid) == pgid
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and ds.group_alive(pgid):
            time.sleep(0.1)
        assert not ds.group_alive(pgid), "the orphaned tree survived the stop"
        assert not _alive(tree_pid)
    finally:
        try:
            os.killpg(runner.pid, signal.SIGKILL)
        except OSError:
            pass
        runner.wait()


def _alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


# -- the operator's routes, any owner (claunch-xavjh.2) ------------------------

def test_the_operator_list_shows_every_owners_jobs(home, repo):
    mine = enqueue(repo, "s1", "s16")
    theirs = enqueue(repo, "s2", "s99")

    async def body(client):
        resp = await client.get("/api/delayed-sweep", headers=BEARER)
        assert resp.status == 200, await resp.text()
        data = await resp.json()
        assert {j["job"] for j in data["jobs"]} == {mine["id"], theirs["id"]}
        assert {j["owner"] for j in data["jobs"]} == {"s16", "s99"}
        bad = await client.get("/api/delayed-sweep?limit=x", headers=BEARER)
        assert bad.status == 400
        assert (await client.get("/api/delayed-sweep")).status == 401

    with_client(["s16"], body)


def test_the_operator_stop_ends_another_sessions_sweep_and_can_requeue(home, repo, monkeypatch):
    job = enqueue(repo, "s1", "s99")
    q = mod.Queue()
    q.claim()
    q.spawned(job["id"], 4242)
    signalled = []
    monkeypatch.setattr(mod, "stop_runner", lambda pid: signalled.append(pid) or pid)

    async def body(client):
        resp = await client.post(f"/api/delayed-sweep/{job['id']}/stop",
                                 json={"reason": "machine needed", "requeue": True},
                                 headers=BEARER)
        assert resp.status == 200, await resp.text()
        data = await resp.json()
        assert data["requeued"] is True and data["status"] == "queued"
        assert signalled == [4242]
        again = await client.post(f"/api/delayed-sweep/{job['id']}/stop", json={},
                                  headers=BEARER)
        # Queued now: a stop without requeue cancels the waiting job.
        assert again.status == 200, await again.text()
        assert (await again.json())["status"] == "cancelled"
        third = await client.post(f"/api/delayed-sweep/{job['id']}/stop", json={},
                                  headers=BEARER)
        assert third.status == 409
        unknown = await client.post("/api/delayed-sweep/nope/stop", json={}, headers=BEARER)
        assert unknown.status == 404
        assert signalled == [4242]

    with_client(["s16"], body)


def test_the_operator_cancel_drops_a_waiting_job_and_refuses_a_running_one(home, repo, monkeypatch):
    running = enqueue(repo, "s1", "s99")
    q = mod.Queue()
    q.claim()
    waiting = enqueue(repo, "s2", "s99")
    monkeypatch.setattr(mod, "stop_runner", lambda pid: pytest.fail("cancel signalled"))

    async def body(client):
        resp = await client.post(f"/api/delayed-sweep/{waiting['id']}/cancel",
                                 json={"reason": "not needed"}, headers=BEARER)
        assert resp.status == 200, await resp.text()
        assert (await resp.json())["status"] == "cancelled"
        busy = await client.post(f"/api/delayed-sweep/{running['id']}/cancel",
                                 json={}, headers=BEARER)
        assert busy.status == 409
        assert "stop it instead" in (await busy.json())["error"]
        assert mod.Queue().get(running["id"])["status"] == "running"
        unknown = await client.post("/api/delayed-sweep/nope/cancel", json={}, headers=BEARER)
        assert unknown.status == 404

    with_client(["s16"], body)

# -- claunch-h1gi4.2: the claim->spawn gap, and the stop route's 401 ----------

def test_a_stop_before_the_pid_is_known_ends_the_runner_when_it_arrives(
        home, repo, monkeypatch):
    # ``claim`` writes the row running with pid=0; ``spawned`` fills the pid
    # later. A stop in that gap finds nothing to signal, and the cancel alone
    # leaves the runner sweeping on with the row already 'cancelled' --
    # ``spawned`` matched ``status='running'`` and ``finish`` returns early on
    # a cancelled row, so nothing ever ended it (claunch-h1gi4.2).
    job = enqueue(repo, "s1", "s16")
    q = mod.Queue()
    claimed = q.claim()
    assert claimed["id"] == job["id"]
    assert q.get(job["id"])["pid"] == 0          # the gap this test is about
    signalled = []
    monkeypatch.setattr(mod, "stop_runner", lambda pid: signalled.append(pid) or pid)

    async def body(client):
        resp = await client.post(f"/api/sessions/s16/sweeps/{job['id']}/stop",
                                 json={"reason": "nothing to signal yet"}, headers=BEARER)
        assert resp.status == 200, await resp.text()
        data = await resp.json()
        assert data["stopped"] == 0
        assert data["stopped_on_spawn"] is True
        assert signalled == []                   # no process existed to signal

    with_client(["s16"], body)

    # The runner now starts and reports its pid: the cancel must reach it.
    assert q.spawned(job["id"], 4242) is True
    assert signalled == [4242], "the runner was left sweeping after its row was cancelled"
    row = q.get(job["id"])
    assert row["status"] == "cancelled"          # the cancel stands
    assert row["pid"] == 0                       # and no live pid is left behind


def test_spawned_records_the_pid_when_the_job_was_not_cancelled(home, repo):
    # The control for the test above: an uncancelled job keeps the pid and is
    # not signalled. Without this the new branch could end every runner.
    job = enqueue(repo, "s1", "s16")
    q = mod.Queue()
    q.claim()
    assert q.spawned(job["id"], 4242) is False
    row = q.get(job["id"])
    assert row["pid"] == 4242
    assert row["status"] == "running"
    assert row["started"] > 0


def test_the_stop_route_requires_a_token(home, repo):
    # The read route's 401 was covered; the write route's was not
    # (claunch-h1gi4.2). A stop with no token must not cancel anything.
    job = enqueue(repo, "s1", "s16")
    q = mod.Queue()
    q.claim()

    async def body(client):
        resp = await client.post(f"/api/sessions/s16/sweeps/{job['id']}/stop",
                                 json={"reason": "anonymous"})
        assert resp.status == 401

    with_client(["s16"], body)
    assert q.get(job["id"])["status"] == "running"


def test_a_spawn_that_lands_before_the_cancel_is_still_ended(home, repo, monkeypatch):
    # ``stop`` (asyncio.to_thread) and ``spawned`` (the background pool) are
    # two threads with their own sqlite connections. ``stop`` reads the row at
    # the top, and ``spawned`` can take the write lock between that read and
    # the cancel: it sees 'running', records the pid and returns without
    # signalling, and the cancel then lands on top -- a cancelled row with a
    # live runner behind it. A pid taken from that *first* read names nothing
    # there; the review of claunch-h1gi4.2 put that order in and watched the
    # runner escape. The fix reads the pid again after the cancel commits, so
    # a spawn that won the gap is still ended. The wrapper below is the one
    # place the order is observable: it lets ``spawned`` record 4242 before
    # the real cancel runs.
    job = enqueue(repo, "s1", "s16")
    q = mod.Queue()
    q.claim()
    signalled = []
    monkeypatch.setattr(mod, "stop_runner", lambda pid: signalled.append(pid) or pid)
    real_cancel = mod.Queue.cancel

    def cancel_after_spawn(self, ident, reason):
        assert self.spawned(ident, 4242) is False    # it saw 'running'
        real_cancel(self, ident, reason)

    monkeypatch.setattr(mod.Queue, "cancel", cancel_after_spawn)

    async def body(client):
        resp = await client.post(f"/api/sessions/s16/sweeps/{job['id']}/stop",
                                 json={"reason": "the spawn won the gap"}, headers=BEARER)
        assert resp.status == 200, await resp.text()
        data = await resp.json()
        assert data["stopped"] == 4242
        assert "stopped_on_spawn" not in data

    with_client(["s16"], body)
    assert signalled == [4242], "the runner that spawned in the gap was left alive"
    assert q.get(job["id"])["status"] == "cancelled"
