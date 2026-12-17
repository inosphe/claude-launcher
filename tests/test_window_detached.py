"""Detached window runs (claunch-0wuyj).

On Windows a session's ``claunch window run`` cannot leave the session's
kill-on-close job, so it ended with the harness or a daemon restart
(claunch-0wuyj MEASURE). ``window run --detach`` hands the run to the daemon,
which starts a task process outside every session job. Pinned here:

* a run handed over by a "harness" that then exits (its kill-on-close job
  closed) goes on, outlives the daemon going away and a new daemon object
  coming up on another port, and ``window wait <id>`` reads its output and
  exit afterwards; its result and release reach the new daemon;
* a session kill ends the run's whole tree (a grandchild included) and files
  it as killed; ``window wait`` then exits 70;
* the run's job carries the session's hard memory limit, the memory watch
  counts the run in the session's tree, and a watch victim inside the run
  ends the run as a whole;
* a ``starting`` record reads as starting until the task takes its lock, and
  the task takes its lock even when a reader holds it for a moment;
* a task inside a kill-on-close job it did not make refuses to run;
* secret-looking variables reach the command and none of the run's files.

Every process here is one the test starts; the daemon is a small HTTP stand-in
in this process, made anew to stand for a restart.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import test_window, window_task
from claude_launcher.daemon import paths, runtime_state, session_memory, window_tasks
from claude_launcher.daemon import win_job

SESSION = "sess-detach"
MAIN = "import sys; from claude_launcher.cli import main; sys.exit(main())"


class FakeDaemon:
    """The daemon endpoints a detached run calls, on a port of its own."""

    def __init__(self, tasks: window_tasks.DetachedTasks) -> None:
        self.tasks = tasks
        self.calls = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: D401 - quiet
                pass

            def _answer(self, doc, status=200):
                raw = json.dumps(doc).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                outer.calls.append(("GET", self.path.split("?")[0], None))
                self._answer({"ok": True})

            def do_POST(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size) or b"{}")
                path = self.path.split("?")[0]
                outer.calls.append(("POST", path, body))
                if path == "/api/window/acquire":
                    self._answer({"granted": True, "grant_id": "g" + os.urandom(6).hex(),
                                  "advisory_n": 1})
                elif path == "/api/window/detached":
                    self._answer(outer.tasks.create(
                        session=body["session"], cwd=body["cwd"], argv=body["argv"],
                        env=body["env"], options=body.get("options") or {},
                        fingerprint=body.get("fingerprint") or "",
                        commit=body.get("commit")))
                elif path == "/api/window/report":
                    self._answer({"reported": True})
                else:
                    self._answer({})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> "FakeDaemon":
        self.thread.start()
        runtime_state.write_daemon_json("127.0.0.1", self.server.server_address[1])
        return self

    def stop(self) -> None:
        paths.daemon_json().unlink(missing_ok=True)
        self.server.shutdown()
        self.server.server_close()

    def posted(self, path: str):
        return [body for verb, p, body in self.calls if verb == "POST" and p == path]


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUNCH_SESSION", SESSION)
    # The command asks the stand-in daemon, not this pytest's own grant.
    monkeypatch.delenv(test_window.WINDOW_GRANT_ENV, raising=False)
    monkeypatch.delenv(test_window.WINDOW_DEFER_RUNNER_ENV, raising=False)
    monkeypatch.delenv(window_task.TASK_ENV, raising=False)
    monkeypatch.delenv(window_task.TASK_STATE_ENV, raising=False)
    monkeypatch.setenv("CLAUNCH_WINDOW_POOL", "0")
    work = tmp_path / "work"
    work.mkdir()
    yield work
    window_tasks.install(None)


def _tasks(**kw) -> window_tasks.DetachedTasks:
    kw.setdefault("settings", lambda: {"retry": 60.0})
    kw.setdefault("memory_limit", lambda: 0)
    return window_tasks.DetachedTasks(instance="t", **kw)


def _wait_for(pred, timeout=60.0, step=0.1, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = pred()
        if value:
            return value
        time.sleep(step)
    raise AssertionError(f"timed out waiting for {what}")


def _state(task_id: str) -> dict:
    return window_task.status(window_task.tasks_dir(SESSION), task_id)


def _alive(pid: int) -> bool:
    return window_task._pid_alive(pid)


def _cli(*args, cwd, timeout=120):
    return subprocess.run([sys.executable, "-c", MAIN, *args], cwd=cwd, env=dict(os.environ),
                          capture_output=True, timeout=timeout)


# ---- the restart and the harness exit ------------------------------------- #


def test_a_detached_run_outlives_its_harness_and_a_daemon_restart(env, tmp_path):
    go = tmp_path / "go"
    script = ("import os, sys, time\n"
              "print('first half', flush=True)\n"
              f"while not os.path.exists({str(go)!r}): time.sleep(0.1)\n"
              "print('second half', flush=True)\n"
              "sys.exit(3)\n")
    v1 = FakeDaemon(_tasks()).start()
    try:
        argv = [sys.executable, "-c", MAIN, "window", "run", "--detach", "--no-lend",
                "--", sys.executable, "-c", script]
        if os.name == "nt":
            # The harness stand-in lives in a kill-on-close job, as a session
            # harness does; closing it after the hand-over is its exit.
            job = win_job.ProcessJob.create()
            harness = subprocess.Popen(argv, cwd=env, env=dict(os.environ),
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert job is not None and job.assign(harness.pid)
        else:
            job = None
            harness = subprocess.Popen(argv, cwd=env, env=dict(os.environ),
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True)
        out, err = harness.communicate(timeout=120)
        assert harness.returncode == 0, err.decode(errors="replace")
        task_id = out.decode().strip().splitlines()[-1]
        assert window_task.valid_id(task_id)
        if job is not None:
            job.close()
        st = _wait_for(lambda: (s := _state(task_id))["state"] == window_task.RUNNING and s,
                       what="the run to be granted")
        grant_id = st["record"]["grant_id"]
        assert grant_id and v1.posted("/api/window/acquire")
        _wait_for(lambda: b"first half" in window_task.files(
            window_task.tasks_dir(SESSION), task_id)["out"].read_bytes(), what="output")
    finally:
        v1.stop()
    # No daemon now. The command ends while none answers; its result and its
    # release wait for one.
    go.write_text("go")
    time.sleep(2.0)
    assert _state(task_id)["state"] in window_task.LIVE_STATES
    v2 = FakeDaemon(_tasks()).start()     # a daemon made anew, another port
    try:
        st = _wait_for(lambda: (s := _state(task_id))["state"] == window_task.DONE and s,
                       timeout=90, what="the run to finish")
        assert st["record"]["exit_code"] == 3
        released = [b for b in v2.posted("/api/window/release") if b.get("grant_id") == grant_id]
        assert released, v2.calls
        assert [b for b in v2.posted("/api/window/report") if b.get("grant_id") == grant_id]
        res = _cli("window", "wait", task_id, cwd=env)
        assert res.returncode == 3, res.stderr.decode(errors="replace")
        assert b"first half" in res.stdout and b"second half" in res.stdout
        assert f"{task_id} ended".encode() in res.stderr
    finally:
        v2.stop()


def test_window_wait_follows_a_live_run_to_its_end(env, tmp_path):
    go = tmp_path / "go"
    script = (f"import os, time\nprint('begun', flush=True)\n"
              f"while not os.path.exists({str(go)!r}): time.sleep(0.1)\nprint('over')\n")
    daemon = FakeDaemon(_tasks()).start()
    try:
        made = daemon.tasks.create(session=SESSION, cwd=str(env),
                                   argv=[sys.executable, "-c", script], env=dict(os.environ),
                                   options={"no_lend": True})
        task_id = made["id"]
        waiter = subprocess.Popen([sys.executable, "-c", MAIN, "window", "wait", task_id],
                                  cwd=env, env=dict(os.environ),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _wait_for(lambda: _state(task_id)["state"] == window_task.RUNNING, what="running")
        time.sleep(1.0)
        go.write_text("go")
        out, err = waiter.communicate(timeout=90)
        assert waiter.returncode == 0, err.decode(errors="replace")
        assert b"begun" in out and b"over" in out
        assert b"following its output" in err
    finally:
        daemon.stop()


# ---- the session kill ------------------------------------------------------ #


def test_a_session_kill_leaves_no_process_of_the_run(env, tmp_path):
    kid = tmp_path / "grandchild.pid"
    script = ("import subprocess, sys, time\n"
              "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
              f"open({str(kid)!r}, 'w').write(str(p.pid))\n"
              "time.sleep(120)\n")
    daemon = FakeDaemon(_tasks()).start()
    try:
        made = daemon.tasks.create(session=SESSION, cwd=str(env),
                                   argv=[sys.executable, "-c", script], env=dict(os.environ),
                                   options={"no_lend": True})
        task_id = made["id"]
        grandchild = int(_wait_for(lambda: kid.is_file() and kid.read_text().strip(),
                                   what="the grandchild"))
        rec = _state(task_id)["record"]
        task_pid, run_pid = int(rec["pid"]), int(rec["run_pid"])
        assert all(_alive(p) for p in (task_pid, run_pid, grandchild))
        window_tasks.install(daemon.tasks)
        from claude_launcher.daemon.manager import SessionManager

        after = []
        assert SessionManager._end_detached_runs(SESSION, by={"name": "operator"},
                                                 reason="session kill",
                                                 then=lambda: after.append(1))
        assert after == [1]
        _wait_for(lambda: not any(_alive(p) for p in (task_pid, run_pid, grandchild)),
                  timeout=30, what="the run's tree to be gone")
        st = _state(task_id)
        assert st["state"] == window_task.DONE
        assert st["record"]["outcome"] == "killed"
        assert st["record"]["reason"] == "session kill"
        res = _cli("window", "wait", task_id, cwd=env)
        assert res.returncode == window_task.TASK_LOST_EXIT
        assert b"DETACHED RUN LOST" in res.stderr
    finally:
        daemon.stop()


def test_the_manager_kill_ends_detached_runs_also_of_an_exited_session(monkeypatch):
    seen = []

    class Tasks:
        def end_session_soon(self, name, *, by, reason):
            seen.append((name, by, reason))

    window_tasks.install(Tasks())
    try:
        from claude_launcher.daemon import manager as manager_mod

        fake = SimpleNamespace(exited=True)
        mgr = SimpleNamespace(get=lambda name: fake,
                              _end_detached_runs=manager_mod.SessionManager._end_detached_runs)
        manager_mod.SessionManager.kill(mgr, SESSION, by={"name": "u"})
        assert seen == [(SESSION, "u", "session kill")]
    finally:
        window_tasks.install(None)


# ---- memory ---------------------------------------------------------------- #


@pytest.mark.skipif(os.name != "nt", reason="the job memory limit is Windows'")
def test_a_run_whose_harness_has_no_memory_job_carries_the_limit_itself(env):
    limit = 768 * 1024 * 1024
    tasks = _tasks(memory_limit=lambda: limit)
    daemon = FakeDaemon(tasks).start()
    try:
        made = tasks.create(session=SESSION, cwd=str(env),
                            argv=[sys.executable, "-c", "import time; time.sleep(60)"],
                            env=dict(os.environ), options={"no_lend": True})
        rec = _wait_for(lambda: (r := _state(made["id"])["record"]).get("job") and r,
                        what="the run's job")
        job = win_job.ProcessJob.open_named(rec["job"])
        assert job is not None
        try:
            limits = job.limits()
            assert limits["job_memory"] == limit
            assert limits["flags"] & 0x200
            assert not limits["flags"] & win_job.KILL_ON_JOB_CLOSE
            assert int(rec["pid"]) in job.running_members()
        finally:
            job.close()
        assert rec["spec"]["memory"] == "own job"
        tasks.end(SESSION, made["id"], by="test", reason="done")
    finally:
        daemon.stop()


def test_posix_runs_start_under_the_memory_backend_wrapper(monkeypatch, env):
    wrapped = []

    class Backend:
        def wrap_argv(self, argv, name, limit):
            wrapped.append((name, limit))
            return argv

        def spawn_env(self, e):
            return e

    from claude_launcher.daemon import memory_limit

    monkeypatch.setattr(memory_limit, "backend", lambda: Backend())
    tasks = _tasks(memory_limit=lambda: 1024)
    argv, _env = tasks._posix_limit(["x"], {}, SESSION)
    assert argv == ["x"] and wrapped == [(f"wtask-{SESSION}", 1024)]


def test_the_memory_watch_counts_a_detached_run_in_its_session():
    P = session_memory.proc_memory.ProcMem
    snap = {
        10: P(pid=10, ppid=1, rss=100),           # the harness
        11: P(pid=11, ppid=10, rss=50),
        20: P(pid=20, ppid=1, rss=300),           # the detached task process
        21: P(pid=21, ppid=20, rss=4000),         # its pytest
    }
    found = session_memory.trees({SESSION: 10}, snap, None, lambda s: [20] if s == SESSION else [])
    assert found[0].total == 4450
    assert found[0].largest() == (21, 4000)


def test_a_watch_victim_inside_a_run_ends_the_run_as_a_whole(monkeypatch):
    ended = []

    class Tasks:
        def task_of_pid(self, session, pid, parent):
            assert parent(21) == 20
            return "wd-0123456789ab" if pid == 21 else None

        def end(self, session, task_id, *, by, reason):
            ended.append((session, task_id, by))

        def pids(self, session):
            return [20]

    window_tasks.install(Tasks())
    killed = []
    try:
        watch = session_memory.SessionMemoryWatch(SimpleNamespace(list=lambda: []),
                                                  kill=killed.append, used_pct=lambda: 50.0)
        P = session_memory.proc_memory.ProcMem
        watch._snap = {20: P(pid=20, ppid=1, rss=1), 21: P(pid=21, ppid=20, rss=9)}
        monkeypatch.setattr(session_memory.proc_memory, "command", lambda pid: "pytest")
        monkeypatch.setattr(watch, "_tell", lambda *a: None)
        monkeypatch.setattr(watch, "_record", lambda *a: None)
        action = session_memory.Action(SESSION, 21, 9, 10, "tree_over_limit")
        watch._act(action, session_memory.settings(), 50.0, time.monotonic())
        _wait_for(lambda: ended, timeout=5, what="the run to be ended")
        assert ended == [(SESSION, "wd-0123456789ab", "session memory watch")]
        assert killed == []
    finally:
        window_tasks.install(None)


# ---- the start window and the lock --------------------------------------- #


def test_a_starting_record_with_a_free_lock_is_starting_until_the_grace_ends(tmp_path):
    d = tmp_path
    task_id = window_task.new_id()
    f = window_task.files(d, task_id)
    now = time.time()
    window_task.write_json(f["record"], {"state": window_task.STARTING, "spawned_epoch": now,
                                         "spawned_pid": 0})
    assert window_task.status(d, task_id, now=now + 1)["state"] == window_task.STARTING
    late = now + window_task.START_GRACE + 1
    assert window_task.status(d, task_id, now=late)["state"] == window_task.LOST
    # ... unless the process the daemon started still lives.
    window_task.write_json(f["record"], {"state": window_task.STARTING, "spawned_epoch": now,
                                         "spawned_pid": os.getpid()})
    assert window_task.status(d, task_id, now=late)["state"] == window_task.STARTING
    holder = window_task.FileLock(f["lock"])
    assert holder.try_lock()
    try:
        window_task.write_json(f["record"], {"state": window_task.QUEUED})
        assert window_task.status(d, task_id)["state"] == window_task.QUEUED
    finally:
        holder.unlock()
    lost = window_task.status(d, task_id)
    assert lost["state"] == window_task.LOST and "went away" in lost["why"]


def test_the_task_takes_its_lock_while_a_reader_holds_it_for_a_moment(tmp_path):
    lock_path = tmp_path / "x.lock"
    reader = window_task.FileLock(lock_path)
    assert reader.try_lock()
    got = {}

    def task():
        mine = window_task.FileLock(lock_path)
        got["ok"] = mine.lock(window_task.LOCK_RETRY)
        got["mine"] = mine

    t = threading.Thread(target=task)
    t.start()
    time.sleep(0.3)
    assert "ok" not in got
    reader.unlock()
    t.join(timeout=window_task.LOCK_RETRY + 2)
    assert got["ok"] is True
    other = window_task.FileLock(lock_path)
    assert not other.try_lock()
    got["mine"].unlock()


@pytest.mark.skipif(os.name != "nt", reason="kill-on-close jobs are Windows'")
def test_a_task_inside_a_kill_on_close_job_refuses_to_run(env, tmp_path):
    tasks = _tasks()
    directory = window_task.tasks_dir(SESSION)
    directory.mkdir(parents=True, exist_ok=True)
    task_id = window_task.new_id()
    spec = {"id": task_id, "argv": [sys.executable, "-c", "print('ran')"], "cwd": str(env)}
    spec_path = directory / f"{task_id}.spec.json"
    window_task.write_json(spec_path, spec)
    window_task.write_json(window_task.files(directory, task_id)["record"],
                           {"state": window_task.STARTING, "spawned_epoch": time.time()})
    exe, extra = window_tasks.task_python()
    # The interpreter drops __PYVENV_LAUNCHER__ from its environment at start,
    # so the wrapper hands it on to the task it starts. The wrapper prints the
    # task's code: its own exit code is not the task's, because closing the
    # wrapper's last job handle at exit ends the wrapper itself with code 0.
    wrapper = ("import json, os, subprocess, sys\n"
               "from claude_launcher.daemon import win_job\n"
               "job = win_job.ProcessJob.create(); assert job.assign_self()\n"
               "env = dict(os.environ, **json.loads(sys.argv[1]))\n"
               "print(subprocess.run(sys.argv[2:], env=env).returncode, flush=True)\n")
    res = subprocess.run([exe, "-c", wrapper, json.dumps(extra), exe, "-m",
                          "claude_launcher.window_task", str(spec_path)],
                         env={**os.environ, **extra}, capture_output=True, timeout=60)
    assert res.stdout.decode().strip().splitlines()[-1] == str(window_task.TASK_LOST_EXIT)
    rec = _state(task_id)["record"]
    assert rec["outcome"] == "not_durable" and "kill-on-close" in rec["reason"]
    assert not window_task.files(directory, task_id)["out"].exists()
    del tasks


@pytest.mark.skipif(os.name != "nt", reason="CREATE_NO_WINDOW is Windows'")
def test_the_task_starts_window_run_without_a_console(env, monkeypatch, tmp_path):
    """``window run`` starts with CREATE_NO_WINDOW from the task process.

    The task is DETACHED_PROCESS (no console): a console child started without
    the flag gets a new console, and Windows Terminal (the default terminal)
    fails to host it with ERROR_NO_DATA (0x800700e8)."""
    task_id = window_task.new_id()
    spec_path = tmp_path / f"{task_id}.spec.json"
    window_task.write_json(spec_path, {
        "id": task_id, "session": SESSION, "cwd": str(env),
        "argv": [sys.executable, "-c", "pass"], "options": {"no_lend": True},
    })
    seen = {}

    class _Proc:
        pid = 4242

        def __init__(self):
            self.stdout = io.BytesIO(b"done\n")

        def wait(self, timeout=None):
            return 0

    def fake_popen(argv, **kw):
        seen["argv"] = argv
        seen.update(kw)
        return _Proc()

    monkeypatch.setattr(window_task, "_durability_problem", lambda: None)
    monkeypatch.setattr(window_task.subprocess, "Popen", fake_popen)
    assert window_task.run(spec_path) == 0
    assert "--no-lend" in seen["argv"]
    assert seen["creationflags"] & subprocess.CREATE_NO_WINDOW


# ---- what the files keep -------------------------------------------------- #


def test_secret_variables_reach_the_command_and_no_file(env, monkeypatch):
    monkeypatch.setenv("MY_API_TOKEN", "s3cr3t-value-xyz")
    script = "import os; print('same' if os.environ['MY_API_TOKEN'].endswith('xyz') else 'lost')"
    daemon = FakeDaemon(_tasks()).start()
    try:
        made = daemon.tasks.create(session=SESSION, cwd=str(env),
                                   argv=[sys.executable, "-c", script], env=dict(os.environ),
                                   options={"no_lend": True})
        assert "MY_API_TOKEN" in made["env_withheld"]
        st = _wait_for(lambda: (s := _state(made["id"]))["state"] == window_task.DONE and s,
                       what="the run to finish")
        assert st["record"]["exit_code"] == 0
        d = window_task.tasks_dir(SESSION)
        assert b"same" in window_task.files(d, made["id"])["out"].read_bytes()
        for path in d.iterdir():
            assert b"s3cr3t-value-xyz" not in path.read_bytes(), path
    finally:
        daemon.stop()


def test_output_past_the_cap_keeps_its_tail_and_says_what_was_cut(tmp_path):
    out = tmp_path / "x.out"
    w = window_task.OutputWriter(out, cap=8192)
    for i in range(40):
        w.write(b"%04d" % i + b"x" * 508)       # 512 bytes a write, 20480 in all
    raw = out.read_bytes()
    assert raw.startswith(b"[claunch: ") and len(raw) < 8192 + 100
    data, offset, skipped = window_task.read_output(out, 0)
    assert skipped == w.cut > 0
    assert offset == 40 * 512
    assert data.endswith(b"0039" + b"x" * 508)
    more, again, none = window_task.read_output(out, offset)
    assert (more, again, none) == (b"", offset, 0)


def test_a_second_detach_of_the_same_command_answers_the_live_run(tmp_path):
    tasks = window_tasks.DetachedTasks(instance="t", tasks_dir=lambda s: tmp_path / s)
    d = tmp_path / SESSION
    d.mkdir()
    holders = []
    for _ in range(2):
        tid = window_task.new_id()
        window_task.write_json(window_task.files(d, tid)["record"], {
            "state": window_task.RUNNING, "spec": {"cwd": "C:/w", "fingerprint": "fp"}})
        lock = window_task.FileLock(window_task.files(d, tid)["lock"])
        assert lock.try_lock()
        holders.append((tid, lock))
    try:
        both = tasks.create(session=SESSION, cwd="C:/w", argv=["x"], env={},
                            fingerprint="fp")
        assert sorted(c["id"] for c in both["ambiguous"]) == sorted(t for t, _ in holders)
        holders[1][1].unlock()
        one = tasks.create(session=SESSION, cwd="C:/w", argv=["x"], env={}, fingerprint="fp")
        assert one == {"id": holders[0][0], "reattached": True, "state": window_task.RUNNING,
                       "dir": str(d)}
    finally:
        for _, lock in holders:
            lock.unlock()


def test_detach_with_no_daemon_exits_69_and_starts_nothing(env, monkeypatch):
    monkeypatch.setenv(window_task.RETRY_ENV, "1")
    paths.daemon_json().unlink(missing_ok=True)
    res = _cli("window", "run", "--detach", "--", sys.executable, "-c", "pass", cwd=env)
    assert res.returncode == window_task.DETACH_UNAVAILABLE_EXIT
    assert b"DETACH UNAVAILABLE" in res.stderr
    assert not window_task.tasks_dir(SESSION).exists()


def test_the_new_exit_codes_are_their_own():
    from claude_launcher import cli_window

    taken = {0, 1, 2, test_window.DEFER_EXIT, test_window.LEFTOVER_EXIT,
             cli_window.REATTACH_AMBIGUOUS_EXIT, 127}
    new = {window_task.DETACH_UNAVAILABLE_EXIT, window_task.TASK_LOST_EXIT}
    assert len(new) == 2 and not new & taken


def test_an_open_window_of_a_detached_run_names_its_wd_id(monkeypatch, tmp_path):
    from claude_launcher.daemon import window as window_mod

    monkeypatch.setenv(window_task.TASK_ENV, "wd-0123456789ab")
    track = window_mod.clean_track(test_window.run_track(["pytest", "-q"], cwd=tmp_path))
    assert track["task"] == "wd-0123456789ab"
    line = window_mod.open_window_line({"request_id": "r1", "label": "x", "state": "waiting",
                                        "task": track["task"]})
    assert "claunch window wait wd-0123456789ab" in line


@pytest.mark.skipif(os.name != "nt", reason="kill-on-close jobs are Windows'")
def test_a_run_stays_out_of_its_harness_jobs_and_outlives_their_close(env):
    """The harness's memory job nests inside its kill-on-close job; a run that
    joined the memory job would end with the harness's PTY, and its own
    innermost job would hide that from its durability check (claunch-0wuyj
    MEASURE 2). The run carries the limit on its own job instead."""
    from claude_launcher.daemon import memory_limit

    limit = 640 * 1024 * 1024
    harness = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    outer = win_job.ProcessJob.create()
    backend = memory_limit.JobObjectBackend()
    try:
        assert outer.assign(harness.pid)
        assert backend.after_spawn(harness.pid, SESSION, limit)
        memory_limit.set_backend(backend)
        tasks = _tasks(memory_limit=lambda: limit)
        made = tasks.create(session=SESSION, cwd=str(env),
                            argv=[sys.executable, "-c", "import time; time.sleep(60)"],
                            env=dict(os.environ), options={"no_lend": True})
        rec = _wait_for(lambda: (r := _state(made["id"])["record"]).get("job") and r,
                        what="the run's job")
        assert rec["spec"]["memory"] == "own job" and rec["spec"]["memory_limit"] == limit
        task_pid = int(rec["pid"])
        assert task_pid not in outer.running_members()
        outer.close()                      # the harness's PTY closed
        _wait_for(lambda: not win_job.pid_running(harness.pid), timeout=10,
                  what="the harness to end")
        time.sleep(0.5)
        assert win_job.pid_running(task_pid)
        tasks.end(SESSION, made["id"], by="test", reason="done")
    finally:
        memory_limit.set_backend(None)
        outer.close()
        if harness.poll() is None:
            harness.kill()
        for handle in backend._jobs.values():
            win_job._kernel32().CloseHandle(handle)


def test_archive_ends_the_runs_off_the_loop_and_files_again_after():
    from claude_launcher.daemon.manager import SessionManager

    ended = []

    class Tasks:
        def live(self, name):
            return [{"id": "wd-0123456789ab"}]

        def end_session(self, name, *, by, reason):
            time.sleep(0.5)
            ended.append((name, reason, threading.current_thread() is threading.main_thread()))

    window_tasks.install(Tasks())
    try:
        async def go():
            loop_thread = threading.current_thread()
            done = asyncio.Event()
            seen = []

            def then():
                seen.append(threading.current_thread() is loop_thread)
                done.set()

            started = time.monotonic()
            assert SessionManager._end_detached_runs(SESSION, reason="session archive",
                                                     then=then)
            took = time.monotonic() - started
            await asyncio.wait_for(done.wait(), 5)
            return took, seen

        import asyncio

        took, seen = asyncio.run(go())
        assert took < 0.2
        assert ended == [(SESSION, "session archive", False)]
        assert seen == [True]
    finally:
        window_tasks.install(None)


def test_a_bad_run_id_is_refused_before_it_names_a_file(env, tmp_path):
    with pytest.raises(ValueError):
        window_task.files(tmp_path, "wd-../../secret")
    with pytest.raises(ValueError):
        window_task.status(tmp_path, "wd-0123456789ab/../../x")
    res = _cli("window", "wait", "wd-../../../daemon", cwd=env)
    assert res.returncode == 2
    assert b"not a detached run id" in res.stderr


def test_the_run_job_name_carries_the_instance():
    a = window_task.job_name("alpha", SESSION, "wd-0123456789ab")
    b = window_task.job_name("beta", SESSION, "wd-0123456789ab")
    assert a != b and "alpha" in a and a.endswith("wd-0123456789ab")
    assert window_task.job_name("", SESSION, "wd-0123456789ab").startswith(
        "claunch-wtask-default-")


# ---- the API route -------------------------------------------------------- #


def _route_app(tasks, sessions):
    from aiohttp import web

    from claude_launcher.daemon import api

    class Manager:
        def get(self, name):
            if name not in sessions:
                raise KeyError(name)
            return SimpleNamespace(exited=sessions[name])

    app = web.Application()
    app["manager"] = Manager()
    app["window_tasks"] = tasks
    app.router.add_post("/api/window/detached", api.h_window_detached)
    return app


def test_the_detached_route_checks_its_body_and_the_session():
    from aiohttp.test_utils import TestClient, TestServer

    made = []

    class Tasks:
        def create(self, **kw):
            made.append(kw)
            return {"id": "wd-0123456789ab", "reattached": False}

    good = {"session": SESSION, "cwd": "C:/w", "argv": ["pytest"], "env": {"A": "1"},
            "options": {"no_lend": True}, "fingerprint": "fp", "commit": "c" * 40}

    async def go():
        app = _route_app(Tasks(), {SESSION: False, "gone": True})
        async with TestClient(TestServer(app)) as client:
            out = {}
            r = await client.post("/api/window/detached", json=good)
            out["ok"] = (r.status, await r.json())
            r = await client.post("/api/window/detached", json=dict(good, argv=[1]))
            out["argv"] = r.status
            r = await client.post("/api/window/detached", json=dict(good, env={"A": 1}))
            out["env"] = r.status
            r = await client.post("/api/window/detached", json=dict(good, session="nobody"))
            out["unknown"] = r.status
            r = await client.post("/api/window/detached", json=dict(good, session="gone"))
            out["exited"] = r.status
            return out

    import asyncio

    out = asyncio.run(go())
    assert out["ok"] == (200, {"id": "wd-0123456789ab", "reattached": False})
    assert (out["argv"], out["env"], out["unknown"], out["exited"]) == (400, 400, 404, 409)
    assert len(made) == 1
    assert made[0]["session"] == SESSION and made[0]["argv"] == ["pytest"]
    assert made[0]["env"] == {"A": "1"} and made[0]["options"] == {"no_lend": True}


def test_the_detached_route_refuses_a_remote_caller():
    from unittest import mock

    from aiohttp.test_utils import make_mocked_request

    from claude_launcher.daemon import api

    transport = mock.Mock()
    transport.get_extra_info.side_effect = lambda key, default=None: (
        ("10.1.2.3", 5000) if key == "peername" else default)
    req = make_mocked_request("POST", "/api/window/detached", transport=transport,
                              app=_route_app(None, {}))
    import asyncio

    resp = asyncio.run(api.h_window_detached(req))
    assert resp.status == 403


def test_a_route_error_from_create_is_a_409():
    from aiohttp.test_utils import TestClient, TestServer

    class Tasks:
        def create(self, **kw):
            return {"error": "session already has 8 live detached runs"}

    async def go():
        app = _route_app(Tasks(), {SESSION: False})
        async with TestClient(TestServer(app)) as client:
            r = await client.post("/api/window/detached", json={
                "session": SESSION, "argv": ["x"], "env": {}})
            return r.status, await r.json()

    import asyncio

    status, doc = asyncio.run(go())
    assert status == 409 and "live detached runs" in doc["error"]
