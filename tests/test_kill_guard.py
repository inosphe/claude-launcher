"""Kill guard (daemon/kill_guard.py, claunch-mcd89): a managed session's pkill/killall
is denied once with what it matches (the dry run) and allowed when repeated; a match on
the daemon, the PTY host or a session harness is always denied."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from claude_launcher import cli_window
from claude_launcher.daemon import harness, kill_guard, session_memory

SESSION = {"CLAUNCH_SESSION": "s1"}
CFG = {"kill_guard": True}
DAEMON_CMD = "/x/claunch-nogil/tools/claude-launcher/bin/python3 -m claude_launcher.daemon"


def payload(command):
    return {"tool_name": "Bash", "tool_input": {"command": command}}


class Procs:
    """A fake ``pgrep``: answers from a pid -> command line table, ``-f`` on the full
    line, otherwise on the first word; records the argv it was given."""

    def __init__(self, table):
        self.table = dict(table)
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        args = cmd[2:]
        if "--" in args:
            pattern = args[args.index("--") + 1]
        else:
            pattern = [a for a in args if not a.startswith("-")][-1]
        full = any(a.startswith("-") and not a.startswith("--") and "f" in a for a in args)
        exact = "-x" in args
        lines = []
        for pid, line in sorted(self.table.items()):
            name = os.path.basename(line.split()[0])
            hay = line if full else name
            if (hay == pattern) if exact else (pattern in hay):
                lines.append(f"{pid} {line}")
        return subprocess.CompletedProcess(cmd, 0 if lines else 1, "\n".join(lines) + "\n", "")


def decide(command, procs, now=1000.0, guarded=None, env=SESSION, config=CFG):
    return kill_guard.decide(payload(command), env=env, config=config, now=now, run=procs,
                             guarded={} if guarded is None else guarded)


def reason(reply):
    assert reply["hookSpecificOutput"]["permissionDecision"] == "deny"
    return reply["hookSpecificOutput"]["permissionDecisionReason"]


def test_the_incident_pattern_is_denied_because_it_matches_the_daemon(home):
    procs = Procs({100: DAEMON_CMD, 200: "python3 -", 300: "bash"})
    text = reason(decide('pkill -f "python3 -" 2>/dev/null; kill 200', procs,
                         guarded={100: "claunch daemon"}))
    assert "100 [claunch daemon]" in text and "kill <pid>" in text
    # ... and stays denied however often it is repeated
    assert decide('pkill -f "python3 -"', procs, now=1001.0, guarded={100: "claunch daemon"})


def test_first_call_is_a_dry_run_and_the_repeat_runs(home):
    procs = Procs({200: "python3 - <<E", 201: "python3 -c x"})
    text = reason(decide('pkill -f "python3 -"', procs))
    assert "200 python3 - <<E" in text and "201 python3 -c x" in text
    assert procs.calls[0][:2] == ["pgrep", "-a"] and "-f" in procs.calls[0]
    assert decide('pkill -f "python3 -"', procs, now=1060.0) is None


def test_a_process_not_shown_in_the_dry_run_asks_again(home):
    procs = Procs({200: "python3 -"})
    assert decide('pkill -f "python3 -"', procs)
    procs.table[202] = "python3 - other"
    text = reason(decide('pkill -f "python3 -"', procs, now=1010.0))
    assert "202 python3 - other" in text and "없던" in text
    assert decide('pkill -f "python3 -"', procs, now=1020.0) is None


def test_processes_that_ended_since_the_dry_run_do_not_matter(home):
    procs = Procs({200: "node a", 201: "node b"})
    assert decide("pkill node", procs)
    del procs.table[201]
    assert decide("pkill node", procs, now=1030.0) is None


def test_the_dry_run_expires(home):
    procs = Procs({200: "node a"})
    assert decide("pkill node", procs)
    assert decide("pkill node", procs, now=1000.0 + kill_guard.TTL + 1)


def test_another_command_needs_its_own_dry_run(home):
    procs = Procs({200: "node a", 300: "vite"})
    assert decide("pkill node", procs)
    assert decide("pkill vite", procs, now=1001.0)
    assert decide("pkill -9 node", procs, now=1002.0)        # a different command line


def test_the_dry_run_is_per_session(home):
    procs = Procs({200: "node a"})
    assert decide("pkill node", procs)
    assert decide("pkill node", procs, now=1001.0, env={"CLAUNCH_SESSION": "s2"})


@pytest.mark.parametrize("command, dry", [
    ("pkill -9 -f foo", ["pgrep", "-a", "-f", "foo"]),
    ("pkill -KILL -f foo", ["pgrep", "-a", "-f", "foo"]),
    ("pkill --signal TERM -e -f foo", ["pgrep", "-a", "-f", "foo"]),
    ("pkill -fe foo", ["pgrep", "-a", "-f", "foo"]),
    ("pkill -c -u me foo", ["pgrep", "-a", "-u", "me", "foo"]),
    ("pkill -x -P 1 foo", ["pgrep", "-a", "-x", "-P", "1", "foo"]),
])
def test_pkill_options_become_the_pgrep_dry_run(command, dry):
    (argv,) = kill_guard._commands(command)
    assert kill_guard.dry_runs(argv) == [dry]


@pytest.mark.parametrize("command, dry", [
    ("killall node", [["pgrep", "-a", "-x", "--", "node"]]),
    ("killall -9 node vite", [["pgrep", "-a", "-x", "--", "node"], ["pgrep", "-a", "-x", "--", "vite"]]),
    ("killall -s KILL -u me node", [["pgrep", "-a", "-u", "me", "-x", "--", "node"]]),
    ("killall -r 'no.e'", [["pgrep", "-a", "--", "no.e"]]),
])
def test_killall_becomes_one_dry_run_per_name(command, dry):
    (argv,) = kill_guard._commands(command)
    assert kill_guard.dry_runs(argv) == dry


@pytest.mark.parametrize("command", [
    "pkill node", "sudo pkill node", "timeout 5 pkill node", "cd x && pkill -f y",
    "bash -c 'pkill node'", "echo $(pkill node)", "/usr/bin/pkill node", "killall node",
])
def test_kill_commands_are_found(command):
    assert kill_guard._commands(command)


@pytest.mark.parametrize("command", [
    "ls", "kill 123", "pgrep -af node", "echo pkill", "grep pkill file", "git log --grep killall",
])
def test_other_commands_are_not_kill_commands(command):
    assert kill_guard._commands(command) == []


def test_the_gates_before_the_rule(home):
    procs = Procs({200: "node"})
    assert decide("pkill node", procs, env={}) is None                       # not a managed session
    assert decide("pkill node", procs, config={"kill_guard": False}) is None
    assert kill_guard.decide({"tool_name": "Read", "tool_input": {}}, env=SESSION, config=CFG) is None
    assert procs.calls == []


def test_a_dry_run_that_cannot_tell_allows(home):
    def broken(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 2, "", "pgrep: bad option")
    assert kill_guard.decide(payload("pkill --weird node"), env=SESSION, config=CFG, run=broken,
                             guarded={}) is None

    def missing(cmd, **kw):
        raise FileNotFoundError("pgrep")
    assert kill_guard.decide(payload("pkill node"), env=SESSION, config=CFG, run=missing,
                             guarded={}) is None


def test_the_hook_and_its_shell_are_not_matches(home, monkeypatch):
    procs = Procs({os.getpid(): "claunch window kill-guard", os.getppid(): "sh -c ... pkill ...",
                   200: "pkill-target"})
    assert "pkill" in reason(decide("pkill -f pkill", procs))
    assert str(os.getpid()) + " " not in reason(decide("pkill -f pkill", procs, env={"CLAUNCH_SESSION": "s9"}))


def test_protected_reads_the_daemon_and_the_pty_host(home, monkeypatch):
    from claude_launcher.daemon import paths, runtime_state
    monkeypatch.setattr(runtime_state, "read_daemon_json", lambda: {"pid": 11})
    host = paths.ptyhost_dir()
    host.mkdir(parents=True, exist_ok=True)
    (host / "ptyhost.pid").write_text("12\n")
    monkeypatch.setattr(kill_guard, "_children", lambda pid: {13, 14} if pid == 12 else set())
    assert kill_guard.protected() == {11: "claunch daemon", 12: "claunch PTY host",
                                      13: "session harness (PTY host child)",
                                      14: "session harness (PTY host child)"}


def test_a_real_pgrep_sees_a_real_process(home):
    if sys.platform == "win32" or subprocess.run(["sh", "-c", "command -v pgrep"],
                                                 capture_output=True).returncode:
        pytest.skip("no pgrep")
    marker = f"kill-guard-marker-{os.getpid()}"
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", marker])
    try:
        found = kill_guard.matches(["pkill", "-f", marker])
        assert found is not None and proc.pid in found
    finally:
        proc.kill()
        proc.wait()


def test_the_cli_hook_is_fail_open(home, monkeypatch, capsys):
    import io
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert cli_window._cmd_kill_guard(None) == 0
    assert capsys.readouterr().out == ""


# ---- the Claude Code adapter ---------------------------------------------------------------- #
def test_the_literal_in_harness_is_the_one_in_kill_guard():
    assert harness.KILL_GUARD_COMMAND == kill_guard.HOOK_COMMAND
    hooks = harness.REBRIEF_HOOK_SETTINGS["hooks"]["PreToolUse"][0]["hooks"]
    assert {"type": "command", "command": kill_guard.HOOK_COMMAND} in hooks


@pytest.mark.parametrize("shell", ["sh", "bash", "dash"])
def test_the_hook_command_starts_claunch_only_for_a_kill_word(tmp_path, shell):
    if sys.platform == "win32":
        pytest.skip("the hook runs under sh")
    if subprocess.run(["sh", "-c", f"command -v {shell}"], capture_output=True).returncode:
        pytest.skip(f"no {shell}")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claunch"
    fake.write_text("#!/bin/sh\necho \"guard ran: $*\"\n")
    fake.chmod(0o755)
    base = {k: v for k, v in os.environ.items() if k != "CLAUNCH_SESSION"}
    base["PATH"] = f"{bin_dir}:{os.environ['PATH']}"

    def hook(command, **env):
        res = subprocess.run([shell, "-c", kill_guard.HOOK_COMMAND], env={**base, **env},
                             input=json.dumps(payload(command)), capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
        return res.stdout.startswith("guard ran: window kill-guard")

    assert hook("pkill -f x", CLAUNCH_SESSION="s1")
    assert hook("killall node", CLAUNCH_SESSION="s1")
    assert not hook("ls", CLAUNCH_SESSION="s1")
    assert not hook("pkill -f x")                                    # no session


# ---- the session memory watch notice (claunch-qh2ez) ---------------------------------------- #
def test_the_memory_notice_says_the_process_is_gone_and_to_kill_by_pid():
    action = session_memory.Action(session="s1", pid=42, rss=6 << 30, tree_total=8 << 30,
                                   reason="session_limit")
    text = session_memory.message(action, "python3 -", {"limit_mb": 8192, "system_pct": 90.0}, 55.0)
    assert "already gone" in text
    assert "`kill <pid>`" in text and "pkill -f" in text


@pytest.mark.parametrize("command, argv", [
    ('pkill -f "python3 -" 2>/dev/null', ["pkill", "-f", "python3 -"]),
    ("pkill -f x >/tmp/o 2>&1", ["pkill", "-f", "x"]),
    ("pkill node < /dev/null", ["pkill", "node"]),
])
def test_redirections_are_not_part_of_the_pattern(command, argv):
    assert kill_guard._commands(command) == [argv]


@pytest.mark.parametrize("tok, sig", [("-9", True), ("-KILL", True), ("-SIGTERM", True),
                                      ("-RTMIN+3", True), ("-P", False), ("-A", False),
                                      ("-G", False), ("-f", False), ("--signal", False)])
def test_signal_options_are_told_from_flags(tok, sig):
    assert kill_guard._is_signal(tok) is sig
