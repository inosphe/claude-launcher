"""One lease run end to end, without a daemon (claunch-i5bqz.2)."""

from __future__ import annotations

import asyncio
import sys

import pytest

from claude_launcher import worker_lease as wl

from _pool_daemon import make_repo

PLATFORM = {"os": "linux", "arch": "x86_64", "python": "3.12.1"}


def lease_for(repo, sha, tree, files, lease_id="l-unit"):
    return {"lease_id": lease_id, "job": {
        "job_id": "j-1", "kind": "targeted", "workspace": "ws", "commit": sha,
        "tree": tree, "files": files}}


def workspace(repo):
    return {"path": str(repo), "python": sys.executable, "setup": [sys.executable, "-c", "pass"]}


#: Each test writes into tmp_path, so pytest creates the basetemp; a suite
#: that never asks for tmp_path leaves none and the check would be vacuous.
SUITES = {
    "tests/test_ok.py": "def test_ok(tmp_path):\n    (tmp_path / 'mark').write_text('x')\n",
    "tests/test_bad.py": "def test_bad(tmp_path):\n    (tmp_path / 'mark').write_text('x')\n"
                         "    assert False\n",
}


@pytest.mark.parametrize("files, outcome", [(["tests/test_ok.py"], "passed"),
                                            (["tests/test_bad.py"], "failed")])
def test_a_finished_lease_removes_its_basetemp(tmp_path, files, outcome):
    """Review R1: the pytest basetemp pool-<lease>w is removed with the checkout,
    whether the suite passed or failed."""
    repo, sha, tree = make_repo(tmp_path, SUITES)
    seen = []
    posted = []

    async def post(path, body):
        posted.append((path, body))
        if path.endswith("/result"):
            # The suite has finished: its basetemp exists until cleanup.
            seen.append(run.state["basetemp"].exists())
        return 200, {"accepted": True}

    run = wl.LeaseRun(lease_for(repo, sha, tree, files), post=post,
                      workspace=workspace(repo), width=1, platform=PLATFORM,
                      root=tmp_path / "runs")
    verdict = asyncio.run(run.run())
    assert verdict == "accepted"
    result = next(b for p, b in posted if p.endswith("/result"))
    assert result["outcome"] == outcome
    basetemp = run.state["basetemp"]
    assert basetemp.name == "pool-l-unitw"
    assert seen == [True]
    assert not basetemp.exists()
    assert not (tmp_path / "runs" / "l-unit").exists()


def test_a_cancelled_lease_removes_its_basetemp(tmp_path):
    repo, sha, tree = make_repo(tmp_path, {
        "tests/test_slow.py": "import time\n\n\ndef test_slow(tmp_path):\n"
                              "    (tmp_path / 'mark').write_text('x')\n    time.sleep(60)\n"})

    async def post(path, body):
        return 200, {"accepted": True}

    run = wl.LeaseRun(lease_for(repo, sha, tree, ["tests/test_slow.py"], "l-cancel"), post=post,
                      workspace=workspace(repo), width=1, platform=PLATFORM,
                      root=tmp_path / "runs")

    async def scenario():
        task = asyncio.ensure_future(run.run())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 60
        # Wait until pytest has written into its basetemp.
        while not (run.state.get("basetemp") and any(run.state["basetemp"].rglob("mark"))):
            assert loop.time() < deadline, "pytest never started"
            await asyncio.sleep(0.1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return "cancelled"
        return "finished"

    assert asyncio.run(scenario()) == "cancelled"
    assert run.outcome == "cancelled"
    assert not run.state["basetemp"].exists()
    assert not (tmp_path / "runs" / "l-cancel").exists()


# ------------------------------------------------ uv system certificates (claunch-i5bqz.21)


def _env_probe(tmp_path, monkeypatch, *, setting, ambient=None):
    """Run one lease; what UV_SYSTEM_CERTS was in the setup command's and in the
    pytest run's environment (``absent`` when unset)."""
    monkeypatch.delenv("UV_SYSTEM_CERTS", raising=False)
    if ambient is not None:
        monkeypatch.setenv("UV_SYSTEM_CERTS", ambient)
    seen = tmp_path / "seen"
    seen.mkdir()
    repo, sha, tree = make_repo(tmp_path, {
        "tests/test_env.py": "import os, pathlib\n\n\ndef test_env():\n"
                             f"    pathlib.Path({str(seen / 'suite')!r}).write_text("
                             "os.environ.get('UV_SYSTEM_CERTS', 'absent'))\n"})
    ws = workspace(repo)
    ws["setup"] = [sys.executable, "-c",
                   "import os, pathlib; pathlib.Path(%r).write_text("
                   "os.environ.get('UV_SYSTEM_CERTS', 'absent'))" % str(seen / "setup")]

    async def post(path, body):
        return 200, {"accepted": True}

    run = wl.LeaseRun(lease_for(repo, sha, tree, ["tests/test_env.py"]), post=post,
                      workspace=ws, width=1, platform=PLATFORM, root=tmp_path / "runs",
                      uv_system_certs=setting)
    assert asyncio.run(run.run()) == "accepted"
    assert run.outcome == "passed"
    return (seen / "setup").read_text(), (seen / "suite").read_text()


def test_the_setting_puts_uv_system_certs_into_the_setup_command_only(tmp_path, monkeypatch):
    assert _env_probe(tmp_path, monkeypatch, setting=True) == ("1", "absent")


def test_without_the_setting_setup_gets_no_uv_system_certs(tmp_path, monkeypatch):
    assert _env_probe(tmp_path, monkeypatch, setting=False) == ("absent", "absent")


def test_an_environment_value_the_worker_already_has_wins_over_the_setting(tmp_path, monkeypatch):
    # Off in the settings, set by hand: the hand-set value is kept (it reaches
    # setup; the pytest run inherits it as before this setting existed).
    assert _env_probe(tmp_path, monkeypatch, setting=False, ambient="0")[0] == "0"
    # On in the settings: a value already there is not overwritten.
    (tmp_path / "b").mkdir()
    assert _env_probe(tmp_path / "b", monkeypatch, setting=True, ambient="0")[0] == "0"


def test_progress_facts_report_output_idle_and_liveness_only_while_a_command_runs(monkeypatch):
    """claunch-i5bqz.23: the heartbeat carries seconds since the last output."""
    async def post(path, body):
        return 200, {"accepted": True}

    run = wl.LeaseRun(lease_for(None, "a" * 40, "b" * 40, []), post=post, workspace=None,
                      width=1, platform=PLATFORM)
    assert run.progress_facts() == {}

    class Proc:
        pid = 1
        returncode = None

    monkeypatch.setattr(wl.time, "monotonic", lambda: 130.0)
    run.state.update(proc=Proc(), last_output=100.0)
    assert run.progress_facts() == {"proc_alive": True, "output_idle": 30.0}
    Proc.returncode = 0
    assert run.progress_facts()["proc_alive"] is False


# ------------------------------------- command jobs and the setup protocol (claunch-i5bqz.32)


def _run_lease(tmp_path, files, *, job=None, ws_of=None, allow=("ws",)):
    """One lease over a repo of ``files``; the result body and every post.
    ``ws_of(repo)`` is the worker's workspace entry (default: one with a
    setup setting that does nothing)."""
    repo, sha, tree = make_repo(tmp_path, files)
    lease = lease_for(repo, sha, tree, [])
    lease["job"].update(job or {})
    posted = []

    async def post(path, body):
        posted.append((path, body))
        return 200, {"accepted": True}

    run = wl.LeaseRun(lease, post=post, workspace=(ws_of or workspace)(repo),
                      width=1, platform=PLATFORM, root=tmp_path / "runs",
                      command_workspaces=allow)
    asyncio.run(run.run())
    return next(b for p, b in posted if p.endswith("/result")), posted


def _no_setting(repo):
    return {"path": str(repo), "python": sys.executable}


PROBE = {"probe.py": "import sys\nprint('ARGS', sys.argv[1:])\nsys.exit(int(sys.argv[1]))\n"}


def test_a_command_job_runs_its_command_with_the_python_token_replaced(tmp_path):
    result, _ = _run_lease(tmp_path, PROBE, job={"command": ["{python}", "probe.py", "3", "x y"]})
    assert (result["outcome"], result["exit_code"]) == ("failed", 3)
    assert "ARGS ['3', 'x y']" in result["output_tail"]
    assert result["junit"] is None and result["counts"] is None
    assert result["setup"]["source"] == "worker"


def test_a_command_job_finds_a_bare_program_on_path(tmp_path):
    result, _ = _run_lease(tmp_path, PROBE,
                           job={"command": ["git", "rev-parse", "--is-inside-work-tree"]})
    assert (result["outcome"], result["exit_code"]) == ("passed", 0)
    assert "true" in result["output_tail"]


def test_a_command_job_for_a_program_the_worker_lacks_is_refused(tmp_path):
    result, _ = _run_lease(tmp_path, PROBE, job={"command": ["no-such-program-i5bqz32"]})
    assert result["outcome"] == "error"
    assert "not on this worker's PATH" in result["output_tail"]


def test_a_command_job_in_a_workspace_that_does_not_allow_commands_is_refused(tmp_path):
    result, posted = _run_lease(tmp_path, PROBE, allow=("other",),
                                job={"command": ["{python}", "probe.py", "0"]})
    assert result["outcome"] == "error"
    assert "does not allow commands for workspace 'ws'" in result["output_tail"]
    # Refused before anything ran: no fetch, no setup.
    assert not any(b.get("phase") in ("fetching", "setup") for p, b in posted
                   if p.endswith("/progress"))


def test_a_malformed_command_is_refused(tmp_path):
    result, _ = _run_lease(tmp_path, PROBE, job={"command": ["ok", 3]})
    assert result["outcome"] == "error"
    assert "non-empty list of words" in result["output_tail"]


def test_a_command_whose_program_is_empty_is_refused(tmp_path):
    result, _ = _run_lease(tmp_path, PROBE, job={"command": ["", "probe.py"]})
    assert result["outcome"] == "error"
    assert "non-empty list of words" in result["output_tail"]


def test_an_empty_argument_reaches_the_child_process_unchanged(tmp_path):
    # The real launch path (test_exec._run_proc, create_subprocess_exec with
    # the list as it is): the child prints its argv, so an empty word that is
    # dropped, joined or quoted on the way shows up here.
    result, _ = _run_lease(tmp_path, PROBE,
                           job={"command": ["{python}", "probe.py", "3", "-m", ""]})
    assert (result["outcome"], result["exit_code"]) == ("failed", 3)
    assert "ARGS ['3', '-m', '']" in result["output_tail"]


def test_check_command_accepts_an_empty_argument_and_refuses_an_empty_program():
    assert wl.check_command(["pytest", "-q", "-m", ""]) == ["pytest", "-q", "-m", ""]
    assert wl.check_command(["", "-m", "x"]) == "command must be a non-empty list of words"
    assert wl.check_command(["pytest", 3]) == "command must be a non-empty list of words"


def test_windows_quotes_an_empty_argument_as_two_quote_marks():
    # On Windows the list is joined by subprocess.list2cmdline when it is
    # spawned; the empty word must survive that join as "" (not vanish).
    import subprocess
    assert subprocess.list2cmdline(["pytest", "-q", "-m", ""]) == 'pytest -q -m ""'


POOL_YAML = """setup:
  steps:
    - default: echo one > one.txt
    - windows: echo win > os.txt
      default: echo linux > os.txt
    - windows: echo only-windows
  timeout: 60
"""


def test_the_checkouts_pool_file_declares_the_setup_steps(tmp_path):
    files = {".claunch/pool.yaml": POOL_YAML,
             "check.py": "import pathlib, sys\n"
                         "sys.exit(0 if pathlib.Path('one.txt').exists() and "
                         "pathlib.Path('os.txt').read_text().strip() == 'linux' else 9)\n"}
    result, posted = _run_lease(tmp_path, files, ws_of=_no_setting,
                                job={"command": ["{python}", "check.py"]})
    assert (result["outcome"], result["exit_code"]) == ("passed", 0)
    setup = result["setup"]
    assert (setup["source"], setup["origin"]) == ("file", ".claunch/pool.yaml")
    assert [s.get("exit") for s in setup["steps"]] == [0, 0, None]
    assert setup["steps"][2]["skipped"] is True
    details = [b["detail"] for p, b in posted
               if p.endswith("/progress") and b.get("phase") == "setup" and b.get("detail")]
    assert details == ["1/3 echo one > one.txt", "2/3 echo linux > os.txt"]


def test_the_workspace_setting_wins_over_the_pool_file(tmp_path):
    files = {**PROBE, ".claunch/pool.yaml": "setup:\n  steps:\n    - default: exit 4\n"}
    result, _ = _run_lease(tmp_path, files, job={"command": ["{python}", "probe.py", "0"]})
    assert (result["outcome"], result["setup"]["source"]) == ("passed", "worker")


def test_a_failing_setup_step_refuses_the_lease(tmp_path):
    files = {**PROBE, ".claunch/pool.yaml": "setup:\n  steps:\n    - default: exit 4\n"}
    result, _ = _run_lease(tmp_path, files, ws_of=_no_setting,
                           job={"command": ["{python}", "probe.py", "0"]})
    assert result["outcome"] == "error"
    assert "setup step 1/1 (file) exit 4 exit 4" in result["output_tail"]
    assert [(s["command"], s["exit"]) for s in result["setup"]["steps"]] == [("exit 4", 4)]


def test_a_malformed_pool_file_refuses_the_lease(tmp_path):
    files = {**PROBE, ".claunch/pool.yaml": "setup:\n  steps: []\n"}
    result, _ = _run_lease(tmp_path, files, ws_of=_no_setting,
                           job={"command": ["{python}", "probe.py", "0"]})
    assert result["outcome"] == "error"
    assert "setup.steps: expected a non-empty list" in result["output_tail"]


def test_a_checkout_with_no_setup_at_all_is_refused(tmp_path):
    result, _ = _run_lease(tmp_path, PROBE, ws_of=_no_setting,
                           job={"command": ["{python}", "probe.py", "0"]})
    assert result["outcome"] == "error"
    assert "no setup for this checkout" in result["output_tail"]


def test_a_command_job_in_a_checkout_without_an_environment_uses_the_workers_python(tmp_path):
    """gds6 is an npm project: no .venv, and its runner is a stdlib script."""
    files = {**PROBE, "package-lock.json": "{}"}

    def npm_workspace(repo):
        return {"path": str(repo), "setup": [sys.executable, "-c", "pass"]}

    result, _ = _run_lease(tmp_path, files, ws_of=npm_workspace,
                           job={"command": ["{python}", "probe.py", "0"]})
    assert (result["outcome"], result["exit_code"]) == ("passed", 0)
    assert "ARGS ['0']" in result["output_tail"]
