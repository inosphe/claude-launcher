from __future__ import annotations

import argparse
import io
import sys

import pytest

from claude_launcher import cli_window


@pytest.fixture(autouse=True)
def _no_head_read(monkeypatch):
    """``window run`` records the commit it measures (claunch-yoqw5) by
    reading HEAD of its cwd -- this repository here, whose history a test
    must not read (tests/_repo_history_guard.py)."""
    from claude_launcher import test_window

    monkeypatch.setattr(test_window, "head_commit", lambda cwd: None)


class _Client:
    def __init__(self, response):
        self.response = response
        self.posts = []

    def post(self, path, body, **kwargs):
        self.posts.append((path, body))
        return self.response


def test_window_cancel_uses_the_current_session(monkeypatch, capsys):
    client = _Client({"cancelled": 2})
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.setattr(cli_window, "_client", lambda: client)

    assert cli_window._cmd_cancel(argparse.Namespace(grant_id=None, session=None)) == 0
    assert client.posts == [("/api/window/cancel", {"session": "s1"})]
    assert capsys.readouterr().out.strip() == "cancelled: 2"


def test_window_cancel_can_address_one_waiting_request(monkeypatch, capsys):
    client = _Client({"cancelled": 1})
    monkeypatch.setattr(cli_window, "_client", lambda: client)

    assert cli_window._cmd_cancel(argparse.Namespace(grant_id="q1", session=None)) == 0
    assert client.posts == [("/api/window/cancel", {"grant_id": "q1"})]
    assert capsys.readouterr().out.strip() == "cancelled: 1"


def _no_daemon():
    raise AssertionError("an operator command inside a session reached the daemon")


def test_operator_overrides_are_refused_inside_a_managed_session(monkeypatch, capsys):
    """claunch-8kald: an agent that could reorder or force the queue could
    always put itself first."""
    monkeypatch.setenv("CLAUNCH_SESSION", "agent")
    monkeypatch.setattr(cli_window, "_client", _no_daemon)

    assert cli_window._cmd_prioritize(argparse.Namespace(grant_id="q1", priority=None)) == 2
    assert cli_window._cmd_force(argparse.Namespace(grant_id="q1")) == 2
    acquire = argparse.Namespace(
        cls="sweep", session=None, label="", wait=0.0, workers=None, force=True
    )
    assert cli_window._cmd_acquire(acquire) == 2
    err = capsys.readouterr().err
    assert err.count("is an operator command") == 3
    assert "managed session 'agent'" in err


def test_prioritize_and_force_from_the_operator_shell(monkeypatch, capsys):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    client = _Client({"priority": 3, "granted": False, "position": 1})
    monkeypatch.setattr(cli_window, "_client", lambda: client)
    assert cli_window._cmd_prioritize(argparse.Namespace(grant_id="q1", priority=3)) == 0
    assert client.posts == [("/api/window/prioritize", {"grant_id": "q1", "priority": 3})]
    assert "priority 3: q1 (position 1)" in capsys.readouterr().out

    client = _Client({"forced": True, "holder": {
        "grant_id": "q1", "cls": "sweep", "session": "s2", "workers": 8, "forced": True,
    }})
    monkeypatch.setattr(cli_window, "_client", lambda: client)
    assert cli_window._cmd_force(argparse.Namespace(grant_id="q1")) == 0
    assert client.posts == [("/api/window/force", {"grant_id": "q1"})]
    out = capsys.readouterr().out
    assert "forced: q1 sweep:s2" in out and "-n 8, forced" in out


def test_prioritize_top_sends_no_priority(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    client = _Client({"priority": 1, "granted": True, "position": None})
    monkeypatch.setattr(cli_window, "_client", lambda: client)
    assert cli_window._cmd_prioritize(argparse.Namespace(grant_id="q1", priority=None)) == 0
    assert client.posts == [("/api/window/prioritize", {"grant_id": "q1"})]


def test_the_operator_parser_knows_the_new_subcommands():
    import argparse as ap

    parser = ap.ArgumentParser()
    cli_window.register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["window", "prioritize", "q1", "--priority", "-2"])
    assert (args.grant_id, args.priority) == ("q1", -2)
    args = parser.parse_args(["window", "force", "q1"])
    assert args.func is cli_window._cmd_force
    args = parser.parse_args(["window", "acquire", "--class", "targeted", "--workers", "2"])
    assert (args.workers, args.force) == (2, False)
    args = parser.parse_args(["window", "acquire", "--priority", "-1"])
    assert args.priority == -1


def test_window_history_prints_the_retention_statistics_and_rows(monkeypatch, capsys):
    class _Reader(_Client):
        def get(self, path):
            self.posts.append(("get", path))
            return {
                "retention_days": 7, "days": 7, "total": 1,
                "stats": {"classes": {"targeted": {
                    "runs": 1, "gave_up_waiting": 0, "forced": 0,
                    "no_grant_ends": {},
                    "outcomes": {"passed": 1},
                    "wait_seconds": {"p50": 5, "p90": 5, "max": 5},
                    "held_seconds": {"p50": 90, "p90": 90, "max": 90},
                }}},
                "entries": [{
                    "ended_at": "2026-09-28T08:00:00+00:00", "cls": "targeted",
                    "session": "s1", "end": "released", "wait_seconds": 5,
                    "held_seconds": 90, "workers": 2, "label": "pytest x",
                    "result": {"outcome": "passed", "passed": 12},
                }],
            }

    client = _Reader(None)
    monkeypatch.setattr(cli_window, "_client", lambda: client)
    args = argparse.Namespace(days=None, cls="targeted", session=None, limit=20, json=False)
    assert cli_window._cmd_history(args) == 0
    assert client.posts == [("get", "/api/window/history?limit=20&class=targeted")]
    out = capsys.readouterr().out
    assert "keeps 7 days, then drops them" in out
    assert "targeted: 1 run(s) [1 passed]; wait p50 5s" in out
    assert "held p50 1.5m" in out
    assert "released wait 5s held 1.5m -n 2 passed (12 passed) -- pytest x" in out


def test_window_history_prints_the_grant_less_ends_beside_gave_up(monkeypatch, capsys):
    """The narrowed count must not make rows look like they vanished.

    ``gave up waiting`` counts only ``end == "timeout"`` now; the other rows
    that got no grant are named beside it, so the total a reader adds up is
    the same as before (claunch-d4klf).
    """

    class _Reader(_Client):
        def get(self, path):
            self.posts.append(("get", path))
            return {
                "retention_days": 7, "days": 7, "total": 1,
                "stats": {"classes": {"targeted": {
                    "runs": 1441, "gave_up_waiting": 1, "forced": 0,
                    "no_grant_ends": {"timeout": 1, "reaped": 19,
                                      "disconnected": 11, "cancelled": 2},
                    "outcomes": {"passed": 1017},
                    "wait_seconds": {"p50": 0, "p90": 156, "max": 1218},
                    "held_seconds": {"p50": 17, "p90": 198, "max": 2535},
                }}},
                "entries": [],
            }

    client = _Reader(None)
    monkeypatch.setattr(cli_window, "_client", lambda: client)
    args = argparse.Namespace(days=None, cls="targeted", session=None, limit=20, json=False)
    assert cli_window._cmd_history(args) == 0
    out = capsys.readouterr().out
    assert "gave up waiting 1," in out
    # The other 32 grant-less rows are still on screen, by reason.
    assert "no grant 33:" in out
    assert "reaped 19" in out and "disconnected 11" in out and "cancelled 2" in out


def test_window_cancel_reports_an_empty_match(monkeypatch, capsys):
    client = _Client({"cancelled": 0})
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.setattr(cli_window, "_client", lambda: client)

    assert cli_window._cmd_cancel(argparse.Namespace(grant_id=None, session=None)) == 1
    assert "nothing to cancel" in capsys.readouterr().err


def _run_args(*command, cls="targeted"):
    return argparse.Namespace(cls=cls, wait=5.0, label=None, workers=None,
                              command=["--", *command])


def test_window_run_holds_a_grant_for_any_command_and_reports_its_exit(monkeypatch, tmp_path):
    # claunch-ersj2: tests that are not this repository's pytest (another
    # repository's npm test) never took the window and never showed on it.
    import sys
    from claude_launcher import test_window

    calls = []

    class _Grant:
        grant_id = "g-run"
        # The CLAUNCH_WINDOW=off grant: defer (on by default since
        # claunch-tp3ih.1) starts a runner only for a daemon grant, and this
        # case is about the command running in this process.
        source = "disabled"

        def child_env(self):
            import os
            return {**os.environ, test_window.WINDOW_GRANT_ENV: "g-run"}

        def release(self):
            calls.append("release")

        def verdict(self):
            return None

    def acquire(cls, **kw):
        calls.append(("acquire", cls, kw["label"]))
        return _Grant()

    monkeypatch.setattr(test_window, "acquire", acquire)
    monkeypatch.setattr(test_window, "report_result",
                        lambda gid, result: calls.append(("report", gid, result["outcome"],
                                                          result["exit_code"])))
    monkeypatch.setattr(cli_window, "_reported", lambda gid: False)
    out = tmp_path / "grant.txt"
    code = cli_window._cmd_run(_run_args(
        sys.executable, "-c",
        f"import os,sys; open({str(out)!r},'w').write(os.environ['CLAUNCH_WINDOW_GRANT_ID']); sys.exit(3)"))
    assert code == 3
    assert out.read_text() == "g-run"  # a pytest inside inherits the grant
    assert calls[0][:2] == ("acquire", "targeted") and sys.executable in calls[0][2]
    assert calls[1:] == [("report", "g-run", "error", 3), "release"]


def test_window_run_reports_a_missing_command_without_a_leftover_name_error(monkeypatch, capsys):
    # (1) a command that cannot start: the same error line and exit code as
    # before (claunch-brdp5 review), and the report carries no leftover keys.
    import sys
    from claude_launcher import test_window

    reports = []
    calls = []

    class _Grant:
        grant_id = "g-run"
        source = "disabled"

        def child_env(self):
            import os
            return {**os.environ, test_window.WINDOW_GRANT_ENV: "g-run"}

        def release(self):
            calls.append("release")

        def verdict(self):
            return None

    monkeypatch.setattr(test_window, "acquire", lambda cls, **kw: _Grant())
    monkeypatch.setattr(test_window, "report_result",
                        lambda gid, result: reports.append((gid, result)))
    monkeypatch.setattr(cli_window, "_reported", lambda gid: False)
    missing = "claude-no-such-command-9f3a" + ("x" * 0)
    code = cli_window._cmd_run(_run_args(missing))
    err = capsys.readouterr().err
    assert code == 127
    assert f"window run: command not found: {missing}" in err
    assert calls == ["release"]
    assert len(reports) == 1 and reports[0][0] == "g-run"
    result = reports[0][1]
    assert result["exit_code"] == 127 and result["outcome"] == "error"
    assert "left_by_command" not in result and "ended_by_job" not in result


def test_window_run_keeps_a_nested_pytests_own_report(monkeypatch):
    import sys
    from claude_launcher import test_window

    reports = []
    grant = type("G", (), {"grant_id": "g2", "child_env": lambda self: None,
                           "release": lambda self: None,
                           # no runner: this case is about a nested pytest's own
                           # report, and defer is on by default (claunch-tp3ih.1)
                           "source": "disabled",
                           "verdict": lambda self: None})()
    monkeypatch.setattr(test_window, "acquire", lambda cls, **kw: grant)
    monkeypatch.setattr(test_window, "report_result", lambda *a: reports.append(a))
    monkeypatch.setattr(cli_window, "_reported", lambda gid: True)
    assert cli_window._cmd_run(_run_args(sys.executable, "-c", "pass")) == 0
    assert reports == []


def test_window_run_sends_the_command_and_replays_a_remote_result(monkeypatch, capsys):
    # claunch-i5bqz.32: window run offers its command to the pool; when a
    # worker ran it, the output, a REMOTE RESULT line and the exit end it, and
    # the command is not run here.
    from claude_launcher import test_window

    seen = {}

    def acquire(cls, **kw):
        seen.update(kw)
        raise test_window.RemoteResult({"exit_code": 4, "machine": "horde-uba-1",
                                        "platform": "windows", "tree": "a" * 40,
                                        "output": "3 passed, 1 failed"})

    monkeypatch.setattr(test_window, "acquire", acquire)
    assert cli_window._cmd_run(_run_args("false")) == 4
    assert seen["borrow_command"] == ["false"]
    out = capsys.readouterr()
    assert out.out == "3 passed, 1 failed\n"
    assert "window run: REMOTE RESULT exit 4 on horde-uba-1" in out.err


def test_window_run_replays_a_pytest_jobs_result_in_the_same_shape(monkeypatch, capsys):
    # claunch-i5bqz.38: a pytest command is a pytest job in the pool. Its
    # result carries what a pytest job's does (junit, the window result, the
    # pool's baseline note); the caller still gets the output on stdout, one
    # REMOTE RESULT line on stderr and the exit, exactly as for a command.
    from claude_launcher import test_window

    def acquire(cls, **kw):
        assert kw["borrow_command"] == ["uv", "run", "--no-sync", "pytest", "-q"]
        raise test_window.RemoteResult({
            "exit_code": 1, "machine": "pool:horde-uba-1", "platform": "windows",
            "tree": "b" * 40, "output": "1 failed, 5 passed", "junit": "<testsuites/>",
            "window_result": {"outcome": "failed"},
            "pool": {"baseline": {"skipped": "a targeted run keeps every failure"}}})

    monkeypatch.setattr(test_window, "acquire", acquire)
    assert cli_window._cmd_run(_run_args("uv", "run", "--no-sync", "pytest", "-q")) == 1
    out = capsys.readouterr()
    assert out.out == "1 failed, 5 passed\n"
    assert out.err.strip() == ("window run: REMOTE RESULT exit 1 on pool:horde-uba-1 "
                               "(windows, tree " + "b" * 12 + ")")


def test_replay_remote_does_not_crash_on_characters_the_console_cannot_encode(
        monkeypatch):
    from claude_launcher import test_window

    exc = test_window.RemoteResult({
        "exit_code": 1, "machine": "pool:horde-uba-1", "platform": "windows",
        "tree": "c" * 40, "output": "prefix \ufffd FAILED t.py::x\n"})
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp949", errors="strict", newline="")
    err = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", err)
    assert cli_window._replay_remote(exc) == 1
    stream.flush()
    written = raw.getvalue().decode("cp949")
    assert written == "prefix ? FAILED t.py::x\n"
    assert "window run: REMOTE RESULT exit 1 on pool:horde-uba-1" in err.getvalue()


def test_replay_remote_keeps_the_truncation_note_and_line_end(monkeypatch):
    from claude_launcher import test_window

    exc = test_window.RemoteResult({
        "exit_code": 0, "machine": "pool:horde-uba-1", "platform": "windows",
        "tree": "d" * 40, "output": "tail �", "output_truncated": True})
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp949", errors="strict", newline="")
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    assert cli_window._replay_remote(exc) == 0
    stream.flush()
    assert raw.getvalue().decode("cp949") == (
        "[... earlier output cut; the tail follows]\ntail ?\n")
    assert cli_window._stdout_writable("plain pass\n") == "plain pass\n"


def test_window_run_refusal_and_missing_command(monkeypatch, capsys):
    from claude_launcher import test_window

    def refuse(cls, **kw):
        raise test_window.WindowUnavailable("test window targeted timed out after 5s")

    monkeypatch.setattr(test_window, "acquire", refuse)
    assert cli_window._cmd_run(_run_args("true")) == 1
    assert "timed out" in capsys.readouterr().err
    assert cli_window._cmd_run(_run_args()) == 2


def test_window_run_turns_a_verdict_into_its_exit(monkeypatch, capsys):
    # claunch-az237.8: a person's skip/reject on the run replaces the exit of
    # the command the daemon ended -- skip 0, reject 1, with a marker line.
    import sys
    from claude_launcher import test_window

    reports = []
    verdicts = iter([{"verdict": "skip", "by": "user (web)", "reason": "slow"},
                     {"verdict": "reject", "by": "user (web)"}])

    class _Grant:
        grant_id = "g3"
        source = "disabled"   # see the case above: no runner, the command runs here

        def child_env(self):
            return None

        def release(self):
            pass

        def verdict(self):
            return next(verdicts)

    monkeypatch.setattr(test_window, "acquire", lambda cls, **kw: _Grant())
    monkeypatch.setattr(test_window, "report_result",
                        lambda gid, result: reports.append(result["exit_code"]))
    monkeypatch.setattr(cli_window, "_reported", lambda gid: False)
    assert cli_window._cmd_run(_run_args(sys.executable, "-c", "import sys; sys.exit(143)")) == 0
    err = capsys.readouterr().err
    assert "HUMAN VERDICT: skip by user (web)" in err and "counted as passed" in err
    assert cli_window._cmd_run(_run_args(sys.executable, "-c", "pass")) == 1
    assert "counted as failed" in capsys.readouterr().err
    assert reports == [0, 1]


def test_window_run_judged_while_waiting_never_runs(monkeypatch, capsys, tmp_path):
    import sys
    from claude_launcher import test_window

    def judged(cls, **kw):
        raise test_window.HumanVerdict({"verdict": "skip", "by": "user (web)"})

    monkeypatch.setattr(test_window, "acquire", judged)
    marker = tmp_path / "ran"
    code = cli_window._cmd_run(_run_args(
        sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"))
    assert code == 0
    assert not marker.exists()
    assert "the tests did not run" in capsys.readouterr().err

    def rejected(cls, **kw):
        raise test_window.HumanVerdict({"verdict": "reject"})

    monkeypatch.setattr(test_window, "acquire", rejected)
    assert cli_window._cmd_run(_run_args("true")) == 1


def test_the_parser_takes_window_run_with_its_command():
    import argparse as ap

    parser = ap.ArgumentParser()
    cli_window.register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["window", "run", "--class", "sweep", "--", "npm", "test", "-w", "x"])
    assert args.func is cli_window._cmd_run
    assert (args.cls, args.command) == ("sweep", ["--", "npm", "test", "-w", "x"])


def test_status_reports_the_targeted_count_cap_it_reads(monkeypatch, capsys):
    """claunch-eec8a: the status line names the cap, and says so when it is off."""

    class _Read(_Client):
        def __init__(self, targeted):
            super().__init__({})
            self.targeted = targeted

        def get(self, path):
            return {
                "holders": [], "queue": [],
                "caps": {"sweep": 1, "targeted": self.targeted},
                "advisory_n_now": 4, "max_wait": 1800, "limits": {},
            }

    for targeted, phrase in ((3, "(caps: sweep 1; targeted 3;"),
                             (0, "bounded by the worker budget")):
        reply = _Read(targeted)
        monkeypatch.setattr(cli_window, "_client", lambda: reply)
        assert cli_window._cmd_status(argparse.Namespace()) == 0
        assert phrase in capsys.readouterr().out


def test_status_tags_a_request_lent_to_another_machine():
    line = cli_window._fmt_holder({
        "grant_id": "q1", "cls": "sweep", "session": "s1", "enqueued_at": "t",
        "borrow": {"machine": "box2", "phase": "testing"}})
    assert "borrowed by box2 (testing)" in line


def test_window_run_hands_the_command_to_a_runner_with_no_flag(monkeypatch, tmp_path):
    # claunch-az237.8.1, default on since claunch-tp3ih.1: a plain `window run`
    # runs nothing here; the runner is this same `window run` started again, and
    # its entry really is the CLI.
    import subprocess
    import sys
    from claude_launcher import test_window

    seen, handed = [], []

    class _Grant:
        grant_id = "g-defer"
        source = "daemon"

        def release(self):
            seen.append("release")

    def acquire(cls, **kw):
        seen.append(kw)
        return _Grant()

    monkeypatch.setattr(test_window, "acquire", acquire)
    monkeypatch.setattr(test_window, "run_deferrable",
                        lambda grant, argv: handed.append(argv) or 75)
    monkeypatch.setattr(sys, "argv", ["claunch", "window", "run", "--", "true"])
    marker = tmp_path / "ran"
    args = _run_args(sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')")
    assert cli_window._cmd_run(args) == 75
    assert seen[0]["defer_aware"] is True and seen[-1] == "release"
    assert not marker.exists(), "the root runs no command"
    (argv,) = handed
    assert argv[0] == sys.executable and argv[1] == "-c"
    assert argv[3:] == ["window", "run", "--", "true"]
    shown = subprocess.run([*argv[:3], "window", "run", "--help"],
                           capture_output=True, text=True, timeout=60)
    assert shown.returncode == 0 and "--defer-aware" in shown.stdout

    # The old flag is still accepted and asks for what is now the default.
    seen.clear()
    monkeypatch.setattr(sys, "argv", ["claunch", "window", "run", "--defer-aware", "--", "true"])
    args = _run_args(sys.executable, "-c", "pass")
    args.defer_aware = True
    assert cli_window._cmd_run(args) == 75
    assert seen[0]["defer_aware"] is True

    # A non-daemon grant (CLAUNCH_WINDOW=off, CI) keeps the command in this
    # process: the default asks for defer, but no runner is started.
    seen.clear()
    handed.clear()
    monkeypatch.setattr(test_window, "acquire", lambda cls, **kw: seen.append(kw) or type(
        "G", (), {"grant_id": "g", "source": "disabled",
                  "child_env": lambda self: None, "advisory_n": 1,
                  "release": lambda self: None, "verdict": lambda self: None})())
    monkeypatch.setattr(cli_window, "_reported", lambda gid: True)
    assert cli_window._cmd_run(_run_args(sys.executable, "-c", "pass")) == 0
    assert seen[0]["defer_aware"] is True and handed == []



def test_window_run_deferred_while_waiting_hands_its_place_to_a_runner(monkeypatch, tmp_path):
    # claunch-az237.8.3: a defer that comes while the run waits is raised as
    # QueuedDefer; a deferrable root (the default since claunch-tp3ih.1) hands
    # the place to the same command line and exits 75.
    import sys
    from claude_launcher import test_window

    grant = test_window.WindowGrant("targeted", "g-q", 1, "daemon", 0.0, None, _owns=False)
    exc = test_window.QueuedDefer({"verdict": "defer", "by": "user (web)"}, grant,
                                  wait=60, workers=1, label="x")

    def deferred(cls, **kw):
        raise exc

    handed = []
    monkeypatch.setattr(test_window, "acquire", deferred)
    monkeypatch.setattr(test_window, "defer_waiting",
                        lambda e, argv: handed.append((e, argv)) or 75)
    monkeypatch.setattr(sys, "argv", ["claunch", "window", "run", "--defer-aware", "--", "true"])
    marker = tmp_path / "ran"
    args = _run_args(sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')")
    args.defer_aware = True
    assert cli_window._cmd_run(args) == 75
    assert not marker.exists()
    [(got, argv)] = handed
    assert got is exc and argv[3:] == ["window", "run", "--defer-aware", "--", "true"]

    handed.clear()
    # Inside its own runner no root hands its place on again: the runner is the
    # same argv, so that would start a second runner for one run.
    monkeypatch.setattr(test_window, "is_runner", lambda: True)
    assert cli_window._cmd_run(args) == 1
    assert handed == [] and not marker.exists()
    monkeypatch.setattr(test_window, "is_runner", lambda: False)

    def refused(e, argv):
        raise test_window.WindowUnavailable("no place")

    monkeypatch.setattr(test_window, "defer_waiting", refused)
    assert cli_window._cmd_run(args) == 1

def test_window_run_as_a_runner_keeps_the_commands_exit_on_a_defer(monkeypatch, capsys):
    import sys
    from claude_launcher import test_window

    finished = []

    class _Grant:
        grant_id = "g-defer"
        source = "daemon"

        def child_env(self):
            return None

        def release(self):
            pass

        def verdict(self):
            return {"verdict": "defer", "by": "user (web)"}

    monkeypatch.setattr(test_window, "acquire", lambda cls, **kw: _Grant())
    monkeypatch.setattr(test_window, "is_runner", lambda: True)
    monkeypatch.setattr(test_window, "runner_exit", lambda code: finished.append(code) or code)
    monkeypatch.setattr(cli_window, "_reported", lambda gid: True)
    args = _run_args(sys.executable, "-c", "import sys; sys.exit(3)")
    args.defer_aware = True
    assert cli_window._cmd_run(args) == 3, "a deferred run exits with what it measured"
    assert finished == [3]
    assert "HUMAN VERDICT" not in capsys.readouterr().err
