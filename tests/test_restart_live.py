"""``tools/restart_live.py`` restarts the daemon only when a restart would
change what it serves.

The RestartClock runs the ``restart:`` command the moment ``reflect`` is
entered, so the command itself has to ask whether there is anything to
deploy. It delegates that to ``tools/deploy_check.py`` and skips the restart on
exactly one of its four answers -- "already serving" -- because every other
answer is either fixed by a restart or not safe to skip on (see the module
docstring for the boot-time-dirt deadlock that a skip on 3 produced).
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "tools"


def _load():
    spec = importlib.util.spec_from_file_location("restart_live", TOOLS / "restart_live.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


restart_live = _load()
deploy_check = restart_live.deploy_check


@pytest.fixture
def verdict(monkeypatch):
    """Pin ``deploy_check.main``'s answer and record what it was asked."""
    asked = {}

    def install(code: int):
        def fake_main(argv):
            asked["argv"] = list(argv)
            return code

        monkeypatch.setattr(deploy_check, "main", fake_main)
        return asked

    return install


@pytest.fixture
def restarts(monkeypatch):
    """A ``claunch`` on PATH and a recorder for the command that runs."""
    calls = []
    monkeypatch.setattr(restart_live.shutil, "which", lambda name: f"/fake/{name}")
    # The reason's commit list reads the real daemon.json and git; pinned
    # here so these tests see only the decision. Tested on its own below.
    monkeypatch.setattr(restart_live, "_unserved", lambda repo, branch, dj: [])
    monkeypatch.setattr(restart_live, "host_code_changed", lambda repo, branch, dj: [])
    # The daemon's own check (claunch-xnnct.3) is pinned to "cannot say", so
    # the git fallback above decides unless a test says otherwise.
    monkeypatch.setattr(restart_live, "host_code_stale", lambda check=None: None)

    def run(command):
        calls.append(list(command))
        return 0

    return calls, run


def test_older_code_is_restarted(verdict, restarts, capsys):
    verdict(deploy_check.NOT_RESTARTED)
    calls, run = restarts
    assert restart_live.main(["--branch", "master"], run=run) == 0
    assert calls == [[
        "/fake/claunch", "daemon", "restart",
        "--reason", restart_live._RESTARTING_BECAUSE[deploy_check.NOT_RESTARTED],
    ]]
    got = capsys.readouterr()
    assert "restarting" in got.err and "running:" in got.out


def test_dry_run_decides_without_restarting(verdict, restarts, capsys):
    """``--dry-run`` exists so the decision can be checked against a live
    checkout without taking the daemon down (running the script bare against
    this repository on 2026-09-11 18:12 did exactly that)."""
    verdict(deploy_check.NOT_RESTARTED)
    calls, run = restarts
    assert restart_live.main(["--dry-run"], run=run) == 0
    assert calls == []
    assert "dry run" in capsys.readouterr().out


def test_code_already_served_is_left_alone(verdict, restarts, capsys):
    """The 2026-09-11 17:09 case: a tip that differs only in .beads."""
    verdict(deploy_check.SERVING)
    calls, run = restarts
    assert restart_live.main([], run=run) == 0
    assert calls == []
    assert "no restart needed" in capsys.readouterr().out


@pytest.mark.parametrize("code", [deploy_check.CANNOT_TELL, deploy_check.DIRTY])
def test_unsure_and_dirty_answers_still_restart(verdict, restarts, capsys, fast, code):
    """The 2026-09-11 18:03 deadlock: deploy_check keeps answering 3 for dirt
    the daemon *booted* with until a restart clears it, so a skip on 3 could
    not be undone by committing. Both answers restart; the reason is said."""
    verdict(code)
    calls, run = restarts
    assert restart_live.main([], run=run, sleep=fast.sleep,
                             monotonic=fast.monotonic) == 0
    assert [c[:4] for c in calls] == [["/fake/claunch", "daemon", "restart", "--reason"]]
    assert calls[0][4] == restart_live._RESTARTING_BECAUSE[code]
    assert "restarting" in capsys.readouterr().err


def test_the_check_is_asked_about_the_same_branch_and_daemon(verdict, restarts):
    asked = verdict(deploy_check.SERVING)
    calls, run = restarts
    restart_live.main(
        ["--branch", "release", "--repo", "here", "--daemon-json", "d.json",
         "--allow-dirty", "sha1:abc"],
        run=run,
    )
    assert asked["argv"] == [
        "--repo", "here", "--branch", "release",
        "--daemon-json", "d.json", "--allow-dirty", "sha1:abc",
    ]


def test_the_restart_exit_status_is_passed_through(verdict, restarts):
    verdict(deploy_check.NOT_RESTARTED)
    calls, _ = restarts
    assert restart_live.main([], run=lambda command: 7) == 7


def test_no_claunch_on_path_is_an_error_not_a_silent_green(verdict, monkeypatch, capsys):
    verdict(deploy_check.NOT_RESTARTED)
    monkeypatch.setattr(restart_live.shutil, "which", lambda name: None)
    assert restart_live.main([], run=lambda command: 0) == 1
    assert "cannot restart" in capsys.readouterr().err


def test_every_verdict_of_deploy_check_has_an_answer_here():
    """A verdict added to deploy_check must be classified here -- as the one
    skip or as a named restart reason -- not fall through to a KeyError at
    the moment the daemon runs this."""
    verdicts = {
        deploy_check.SERVING, deploy_check.NOT_RESTARTED,
        deploy_check.CANNOT_TELL, deploy_check.DIRTY,
    }
    handled = {deploy_check.SERVING} | set(restart_live._RESTARTING_BECAUSE)
    assert handled == verdicts


@pytest.mark.parametrize("wrapper", ["restart_live.ps1", "restart_live.sh"])
def test_the_platform_wrappers_defer_to_the_python_decision(wrapper):
    """Neither wrapper runs ``claunch daemon restart`` itself any more."""
    text = (TOOLS / wrapper).read_text(encoding="utf-8")
    code_lines = [
        line for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert any("tools/restart_live.py" in line for line in code_lines), wrapper
    assert not any(re.search(r"claunch\s+daemon\s+restart", line) for line in code_lines), wrapper


def test_the_reason_lists_the_commits_the_daemon_does_not_serve(verdict, restarts, monkeypatch):
    """The approval card shows this reason (claunch-mm8zv): the person asked
    to cut every attached turn sees which merges are not live yet."""
    verdict(deploy_check.NOT_RESTARTED)
    calls, run = restarts
    unserved = [f"{i:07x} merge: change {i}" for i in range(12)]
    monkeypatch.setattr(restart_live, "_unserved", lambda repo, branch, dj: unserved)
    assert restart_live.main([], run=run) == 0
    reason = calls[0][calls[0].index("--reason") + 1]
    assert reason.startswith(restart_live._RESTARTING_BECAUSE[deploy_check.NOT_RESTARTED])
    assert "does not serve yet (12)" in reason
    assert "0000000 merge: change 0" in reason
    assert f"{restart_live.UNSERVED_SHOWN - 1:07x} merge" in reason
    assert f"{restart_live.UNSERVED_SHOWN:07x} merge" not in reason
    assert "... and 2 more" in reason


def test_unserved_reads_the_range_from_the_daemons_head(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        deploy_check, "_daemon_doc",
        lambda dj: (Path("d.json"), {"started_at": "x", "code": {"head": "abc123"}}),
    )

    def fake_git(repo, *args):
        seen["args"] = args
        return "1111111 merge: one\n2222222 merge: two\n"

    monkeypatch.setattr(deploy_check, "_git", fake_git)
    assert restart_live._unserved(Path("."), "master", None) == [
        "1111111 merge: one", "2222222 merge: two",
    ]
    assert seen["args"][-1] == "abc123..master"
    assert "--first-parent" in seen["args"]


def test_unserved_is_empty_when_it_cannot_tell(monkeypatch):
    """The reason is for a person; failing to build it must not stop the
    restart."""
    def no_doc(dj):
        raise LookupError("no daemon.json")

    monkeypatch.setattr(deploy_check, "_daemon_doc", no_doc)
    assert restart_live._unserved(Path("."), "master", None) == []
    monkeypatch.setattr(
        deploy_check, "_daemon_doc",
        lambda dj: (Path("d.json"), {"started_at": "x", "code": {}}),
    )
    assert restart_live._unserved(Path("."), "master", None) == []


# -- the PTY host (claunch-xnnct.1) ------------------------------------------------

def test_unchanged_host_code_keeps_the_host(verdict, restarts):
    verdict(deploy_check.NOT_RESTARTED)
    calls, run = restarts
    assert restart_live.main([], run=run) == 0
    assert "--with-pty-host" not in calls[0]
    reason = calls[0][calls[0].index("--reason") + 1]
    assert "PTY host" not in reason  # the ordinary case says nothing extra


def test_changed_host_code_restarts_with_the_host(verdict, restarts, monkeypatch, capsys):
    verdict(deploy_check.NOT_RESTARTED)
    calls, run = restarts
    changed = ["src/claude_launcher/daemon/ptyhost/server.py"]
    monkeypatch.setattr(restart_live, "host_code_changed", lambda repo, branch, dj: changed)
    assert restart_live.main(["--dry-run"], run=run) == 0
    assert calls == [] and "--with-pty-host" in capsys.readouterr().out
    assert restart_live.main([], run=run) == 0
    assert calls[0][:4] == ["/fake/claunch", "daemon", "restart", "--with-pty-host"]
    reason = calls[0][calls[0].index("--reason") + 1]
    assert "with the PTY host: its code changed (src/claude_launcher/daemon/ptyhost/server.py)" in reason


def test_unknown_host_code_keeps_the_host_and_says_so(verdict, restarts, monkeypatch, fast):
    verdict(deploy_check.CANNOT_TELL)
    calls, run = restarts
    monkeypatch.setattr(restart_live, "host_code_changed", lambda repo, branch, dj: None)
    assert restart_live.main([], run=run, sleep=fast.sleep,
                             monotonic=fast.monotonic) == 0
    assert "--with-pty-host" not in calls[0]
    assert "cannot be told" in calls[0][calls[0].index("--reason") + 1]


def test_host_code_changed_diffs_the_host_paths_from_the_daemons_head(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        deploy_check, "_daemon_doc",
        lambda dj: (Path("d.json"), {"started_at": "x", "code": {"head": "abc123"}}),
    )

    def fake_git(repo, *args):
        seen["args"] = args
        return "src/claude_launcher/daemon/pty_backend.py\n"

    monkeypatch.setattr(deploy_check, "_git", fake_git)
    assert restart_live.host_code_changed(Path("."), "master", None) == [
        "src/claude_launcher/daemon/pty_backend.py"]
    assert seen["args"][:4] == ("diff", "--name-only", "abc123", "master")
    assert seen["args"][5:] == restart_live.HOST_CODE
    monkeypatch.setattr(deploy_check, "_git", lambda repo, *a: "")
    assert restart_live.host_code_changed(Path("."), "master", None) == []
    monkeypatch.setattr(
        deploy_check, "_daemon_doc",
        lambda dj: (Path("d.json"), {"started_at": "x", "code": {}}),
    )
    assert restart_live.host_code_changed(Path("."), "master", None) is None


# -- the daemon's host code check (claunch-xnnct.3) --------------------------------

def test_a_stale_host_from_the_daemon_restarts_with_the_host(verdict, restarts, monkeypatch):
    verdict(deploy_check.NOT_RESTARTED)
    calls, run = restarts
    monkeypatch.undo()  # the real host_code_stale, with the check below
    verdict(deploy_check.NOT_RESTARTED)
    monkeypatch.setattr(restart_live.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(restart_live, "_unserved", lambda repo, branch, dj: [])

    def git_must_not_decide(repo, branch, dj):
        raise AssertionError("the daemon answered; the git diff must not run")

    monkeypatch.setattr(restart_live, "host_code_changed", git_must_not_decide)
    check = lambda: {"stale": True, "changed": ["ptyhost/server.py"], "pid": 7}  # noqa: E731
    assert restart_live.main([], run=run, check=check) == 0
    assert "--with-pty-host" in calls[0]
    assert "its code changed (ptyhost/server.py)" in calls[0][calls[0].index("--reason") + 1]


def test_a_current_host_from_the_daemon_keeps_the_host(verdict, restarts, monkeypatch):
    calls, run = restarts
    monkeypatch.undo()
    verdict(deploy_check.NOT_RESTARTED)
    monkeypatch.setattr(restart_live.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(restart_live, "_unserved", lambda repo, branch, dj: [])
    # The git diff would say changed; the daemon's answer wins.
    monkeypatch.setattr(restart_live, "host_code_changed",
                        lambda repo, branch, dj: ["src/claude_launcher/daemon/pty_backend.py"])
    assert restart_live.main([], run=run, check=lambda: {"stale": False, "changed": []}) == 0
    assert "--with-pty-host" not in calls[0]


def test_no_answer_from_the_daemon_falls_back_to_the_git_diff(verdict, restarts, monkeypatch):
    calls, run = restarts
    monkeypatch.undo()
    verdict(deploy_check.NOT_RESTARTED)
    monkeypatch.setattr(restart_live.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(restart_live, "_unserved", lambda repo, branch, dj: [])
    monkeypatch.setattr(restart_live, "host_code_changed",
                        lambda repo, branch, dj: ["src/claude_launcher/daemon/pty_backend.py"])
    assert restart_live.main([], run=run, check=lambda: None) == 0
    assert "--with-pty-host" in calls[0]


def test_host_code_stale_reads_the_check():
    assert restart_live.host_code_stale(lambda: None) is None
    assert restart_live.host_code_stale(lambda: {"other": 1}) is None
    assert restart_live.host_code_stale(lambda: {"stale": False}) == []
    assert restart_live.host_code_stale(lambda: {"stale": True, "changed": ["a"]}) == ["a"]
    assert restart_live.host_code_stale(lambda: {"stale": True, "changed": []}) == [
        "(the PTY host reports no code id)"]

    def boom():
        raise OSError("down")

    assert restart_live.host_code_stale(boom) is None


# -- waiting for running sweep jobs (claunch-tafim) -------------------------


def _jobs(value):
    def jobs(repo, **kw):
        return value

    return jobs


def test_sweep_idle_probe_exit_codes(capsys):
    assert restart_live.main(["--sweep-idle"], jobs=_jobs([])) == 0
    assert restart_live.main(["--sweep-idle"], jobs=_jobs(["j1"])) == 1
    assert "j1" in capsys.readouterr().out
    assert restart_live.main(["--sweep-idle"], jobs=_jobs(None)) == 2


def _queue(monkeypatch, jobs):
    """Pin the delayed-sweep queue document ``running_sweep_jobs`` reads."""
    import json
    import types

    monkeypatch.setattr(restart_live.shutil, "which", lambda name: "/fake/claunch")

    def run(argv, **kw):
        return types.SimpleNamespace(stdout=json.dumps({"jobs": jobs}))

    return run


def test_sweep_idle_skips_the_job_this_round_enqueued(monkeypatch):
    """claunch-lrq3r: ``--skip-own-round`` drops jobs created at or after the
    branch's newest first-parent commit, and keeps an earlier round's."""
    run = _queue(monkeypatch, [
        {"id": "own", "status": "running", "created": 2000.0},
        {"id": "earlier", "status": "running", "created": 1000.0},
    ])
    monkeypatch.setattr(restart_live, "own_round_start", lambda repo, branch: 1500.0)
    assert restart_live.main(["--sweep-idle", "--skip-own-round"],
                             jobs=lambda repo, since=None: restart_live.running_sweep_jobs(
                                 repo, run=run, since=since)) == 1


def test_without_the_flag_every_running_job_counts(monkeypatch):
    run = _queue(monkeypatch, [{"id": "own", "status": "running", "created": 2000.0}])
    monkeypatch.setattr(restart_live, "own_round_start", lambda repo, branch: 1500.0)
    seen = {}

    def jobs(repo, since=None):
        seen["since"] = since
        return restart_live.running_sweep_jobs(repo, run=run, since=since)

    assert restart_live.main(["--sweep-idle"], jobs=jobs) == 1
    assert seen["since"] is None


def test_an_undatable_job_is_still_counted(monkeypatch):
    run = _queue(monkeypatch, [{"id": "nodate", "status": "running"}])
    assert restart_live.running_sweep_jobs(Path("."), run=run, since=1500.0) == ["nodate"]


def test_a_branch_whose_commit_time_cannot_be_read_counts_every_job(monkeypatch, capsys):
    monkeypatch.setattr(restart_live, "own_round_start", lambda repo, branch: None)
    seen = {}

    def jobs(repo, since=None):
        seen["since"] = since
        return ["j1"]

    assert restart_live.main(["--sweep-idle", "--skip-own-round"], jobs=jobs) == 1
    assert seen["since"] is None
    assert "every running job counts" in capsys.readouterr().err


def test_own_round_start_reads_the_first_parent_commit_time(monkeypatch):
    seen = {}

    def git(repo, *args):
        seen["args"] = args
        return "1700000000\n"

    monkeypatch.setattr(restart_live.deploy_check, "_git", git)
    assert restart_live.own_round_start(Path("."), "master") == 1700000000.0
    assert seen["args"] == ("log", "-1", "--first-parent", "--format=%ct", "master")

    def boom(repo, *args):
        raise LookupError("no branch")

    monkeypatch.setattr(restart_live.deploy_check, "_git", boom)
    assert restart_live.own_round_start(Path("."), "master") is None


class _Clock:
    """Fake time: ``sleep`` moves the clock, so a retry loop ends instantly."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def fast():
    """A :class:`_Clock` for the re-read loop: no test waits 30 s."""
    return _Clock()


def test_a_cannot_tell_answer_is_re_read_until_the_daemon_answers(monkeypatch):
    """claunch-jb6dj: the new daemon's ``daemon.json`` is written a moment
    after the restart command returns; one read saw only its absence."""
    answers = iter([deploy_check.CANNOT_TELL, deploy_check.CANNOT_TELL,
                    deploy_check.SERVING])
    clock = _Clock()
    verdict, _ = restart_live.settle_verdict(
        lambda: next(answers), sleep=clock.sleep, monotonic=clock.monotonic)
    assert verdict == deploy_check.SERVING
    assert clock.now == 2 * restart_live.DEPLOY_RETRY_INTERVAL


def test_a_cannot_tell_that_never_settles_is_returned_after_the_limit():
    clock = _Clock()
    verdict, _ = restart_live.settle_verdict(
        lambda: deploy_check.CANNOT_TELL, sleep=clock.sleep, monotonic=clock.monotonic)
    assert verdict == deploy_check.CANNOT_TELL
    assert clock.now >= restart_live.DEPLOY_RETRY_LIMIT


def test_the_new_daemons_verdict_is_printed_after_the_restart(verdict, restarts, capsys):
    answers = iter([deploy_check.NOT_RESTARTED, deploy_check.SERVING])
    clock = _Clock()

    def deploy():
        code = next(answers)
        print("serving master tip 264d8d50", file=__import__("sys").stdout)
        return code

    verdict(deploy_check.NOT_RESTARTED)
    calls, run = restarts
    code = restart_live.main([], run=run, deploy=deploy,
                             sleep=clock.sleep, monotonic=clock.monotonic)
    assert code == 0 and len(calls) == 1
    assert "serving master tip 264d8d50" in capsys.readouterr().out


def test_a_cannot_tell_before_the_restart_is_re_read_first(verdict, restarts):
    """The verdict drives the decision, so a daemon that is merely between
    boots must not be read as "start it again"."""
    answers = iter([deploy_check.CANNOT_TELL, deploy_check.SERVING])
    clock = _Clock()
    verdict(deploy_check.NOT_RESTARTED)
    calls, run = restarts
    assert restart_live.main(
        [], run=run, deploy=lambda: next(answers),
        sleep=clock.sleep, monotonic=clock.monotonic,
    ) == 0
    assert calls == []


def test_sweep_idle_probe_restarts_nothing(verdict, restarts):
    verdict(deploy_check.NOT_RESTARTED)
    calls, run = restarts
    restart_live.main(["--sweep-idle"], run=run, jobs=_jobs([]))
    assert calls == []


def test_the_limit_covers_one_full_sweep():
    """Round 41 measured 969.8 s and 1108.4 s for a full sweep."""
    assert restart_live.SWEEP_WAIT_LIMIT > 1108.4


def test_running_jobs_read_from_the_queue_status(monkeypatch):
    import json
    import types

    monkeypatch.setattr(restart_live.shutil, "which", lambda name: "/fake/claunch")
    doc = {"jobs": [{"id": "a", "status": "running"}, {"id": "b", "status": "queued"},
                    {"id": "c", "status": "passed"}], "pauses": []}
    seen = {}

    def run(argv, **kw):
        seen["argv"] = argv
        return types.SimpleNamespace(stdout=json.dumps(doc))

    assert restart_live.running_sweep_jobs(Path("r"), run=run) == ["a"]
    assert seen["argv"] == ["/fake/claunch", "delayed-sweep", "status", "--repo", "r"]


def test_an_unreadable_queue_does_not_block_the_restart(monkeypatch):
    monkeypatch.setattr(restart_live.shutil, "which", lambda name: "/fake/claunch")

    def boom(argv, **kw):
        raise OSError("no queue")

    assert restart_live.running_sweep_jobs(Path("."), run=boom) is None
    monkeypatch.setattr(restart_live.shutil, "which", lambda name: None)
    assert restart_live.running_sweep_jobs(Path(".")) is None


def test_a_running_job_is_named_on_the_gate_card(verdict, restarts):
    verdict(deploy_check.NOT_RESTARTED)
    calls, run = restarts
    assert restart_live.main([], run=run, jobs=_jobs(["abb6d803"])) == 0
    reason = calls[0][calls[0].index("--reason") + 1]
    assert "abb6d803" in reason and "interrupts" in reason


def test_an_idle_or_unreadable_queue_leaves_the_card_unchanged(verdict, restarts):
    verdict(deploy_check.NOT_RESTARTED)
    calls, run = restarts
    for value in ([], None):
        calls.clear()
        restart_live.main([], run=run, jobs=_jobs(value))
        assert "WARNING" not in calls[0][calls[0].index("--reason") + 1]


def _leader_nodes():
    import yaml

    wf = TOOLS.parent / "src/claude_launcher/workflows/v2/improv-leader-v2.yaml"
    return yaml.safe_load(wf.read_text(encoding="utf-8"))


def test_the_leader_waits_for_idle_sweeps_before_reflect():
    """claunch-tafim: the wait is a workflow node placed before ``reflect``, with
    the probe above, the limit above, and a timeout that goes on to the gate."""
    doc = _leader_nodes()
    retry = doc["procedures"]["reflect-live"]["body"]["cond"][0]["then"][0]["try"]["retry"]["do"]["seq"]
    ids = [n.get("id") if isinstance(n, dict) else n for n in retry]
    assert ids.index("sweep-idle") < ids.index("deployed-wait")
    node = next(n for n in retry if isinstance(n, dict) and n.get("id") == "sweep-idle")
    assert "restart_live.py --sweep-idle" in node["wait"]["probe"]
    # claunch-lrq3r: the round's own job is not what this wait is for.
    assert "--skip-own-round" in node["wait"]["probe"]
    assert node["wait"]["seconds"] == restart_live.SWEEP_WAIT_LIMIT
    handlers = node.get("on", node.get(True))  # PyYAML (YAML 1.1) reads a bare `on` as True
    assert handlers["timeout"] == [] and handlers["undecidable"] == []


def test_the_reflect_restart_timeout_stays_within_the_model_cap():
    """The wait cannot live in the script: ``restart.timeout`` is capped at 900 s
    and a full sweep takes longer."""
    timeout = _leader_nodes()["nodes"]["reflect"]["restart"]["timeout"]
    assert timeout <= 900 < restart_live.SWEEP_WAIT_LIMIT
