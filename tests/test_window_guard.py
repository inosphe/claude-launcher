"""Window guard (daemon/window_guard.py): a managed session's Bash call that starts a
non-pytest test runner outside ``claunch window run`` is refused; the hook settings
carry it next to the VM guard and the shell prefilter keeps Python out of most calls."""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys

import pytest

from claude_launcher import cli_window, profile, store
from claude_launcher.daemon import harness, kill_guard, vm_guard, window_guard

SESSION = {"CLAUNCH_SESSION": "s1"}
CFG = {"window_guard": True, "window_targeted_width": 4}


def payload(command):
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def denied(command, env=SESSION, config=CFG):
    return window_guard.decide(payload(command), env=env, config=config)


DENY = [
    ("npm test", "npm test"),
    ("npm t", "npm test"),
    ("npm run test:unit", "npm run test:unit"),
    ("npm --prefix web test", "npm test"),
    ("pnpm test", "pnpm test"),
    ("pnpm -r test", "pnpm test"),
    ("pnpm test:e2e", "pnpm test:e2e"),
    ("yarn test", "yarn test"),
    ("yarn workspace web test", "yarn test"),
    ("pnpm exec vitest run", "vitest"),
    ("npx tsx --test src/a.test.ts", "tsx --test"),
    ("tsx --test", "tsx --test"),
    ("node --test", "node --test"),
    ("node --import tsx --test tests/", "node --test"),
    ("npx playwright test", "playwright test"),
    ("npx -y playwright test --project chromium", "playwright test"),
    ("playwright test", "playwright test"),
    ("./node_modules/.bin/vitest run", "vitest"),
    ("vitest", "vitest"),
    ("npx jest --ci", "jest"),
    ("cargo test", "cargo test"),
    ("cargo +nightly test -p core", "cargo test"),
    ("go test ./...", "go test"),
    ("ctest --output-on-failure", "ctest"),
    ("dotnet test", "dotnet test"),
    # wrappers and composition
    ("timeout 600 npm test", "npm test"),
    ("timeout -k 5 600 npx tsx --test", "tsx --test"),
    ("env CI=1 npm test", "npm test"),
    ("CI=1 FOO=bar npm test", "npm test"),
    ("nohup npm test > log 2>&1 &", "npm test"),
    ("setsid nohup npm test &", "npm test"),
    ("setsid -f nice -n 10 node --test", "node --test"),
    ("cd web && npm test", "npm test"),
    ("cd web; npm test | tee out.log", "npm test"),
    ("false || npm test", "npm test"),
    ("npm test & npm test &", "npm test"),
    ("bash -c 'cd web && npm test'", "npm test"),
    ('sh -c "timeout 60 node --test"', "node --test"),
    ("bash -lc 'bash -c \"npx vitest\"'", "vitest"),
    ("echo \"$(npm test)\"", "npm test"),
    ("for d in a b; do (cd $d && npm test); done", "npm test"),
    ("echo ok\nnpm test", "npm test"),
    # only part of the command is inside the window
    ("claunch window run -- npm test && npm test", "npm test"),
]


@pytest.mark.parametrize("command, rule", DENY)
def test_a_runner_outside_the_window_is_denied(home, command, rule):
    reply = denied(command)
    assert reply is not None, command
    out = reply["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert f"`{rule}`" in out["permissionDecisionReason"]


ALLOW = [
    "pytest tests/test_x.py -q",
    "uv run --no-sync pytest tests/ -k window",
    "python -m pytest",
    "claunch window run -- npm test",
    "claunch window run --workers 4 -- npx tsx --test",
    "claunch window run --workers 4 -- bash -c 'cd web && npm test --test-concurrency=$CLAUNCH_WINDOW_ADVISORY_N'",
    "timeout 900 claunch window run -- bash -c 'npm test'",
    "cd web && claunch window run -- npm test",
    "npm install",
    "npm run build",
    "npm run lint",
    "node script.js --test",
    "node build.js",
    "cargo build",
    "go vet ./...",
    "git log --grep test",
    "grep -rn 'npm test' docs/",
    "echo npm test",
    "ls tests/",
    "test -f x && echo y",
    "bash -c 'unterminated",
    "",
]


@pytest.mark.parametrize("command", ALLOW)
def test_other_commands_are_allowed(home, command):
    assert denied(command) is None, command


def test_the_gates_before_the_rule(home):
    assert denied("npm test", env={}) is None                                   # not a managed session
    assert denied("npm test", env={**SESSION, "CLAUNCH_WINDOW_GRANT_ID": "g-1"}) is None  # inside a grant
    assert denied("npm test", config={"window_guard": False}) is None           # switched off
    assert window_guard.decide({"tool_name": "Read", "tool_input": {"command": "npm test"}}, env=SESSION,
                               config=CFG) is None
    assert window_guard.decide(None, env=SESSION, config=CFG) is None
    assert window_guard.decide({"tool_name": "Bash", "tool_input": None}, env=SESSION, config=CFG) is None


def test_the_switch_is_read_from_the_daemon_config(home):
    assert store.DAEMON_DEFAULTS["window_guard"] is True
    assert window_guard.decide(payload("npm test"), env=SESSION) is not None
    store.set_daemon_field("window_guard", False)
    assert window_guard.decide(payload("npm test"), env=SESSION) is None


def test_the_reason_shows_the_wrapped_command(home):
    reason = denied("npx tsx --test")["hookSpecificOutput"]["permissionDecisionReason"]
    assert "claunch window run --workers 4 -- npx tsx --test" in reason
    assert "$CLAUNCH_WINDOW_ADVISORY_N" in reason and "--test-concurrency" in reason
    assert "setsid" in reason
    reason = denied("cd web && npm test &", config={**CFG, "window_targeted_width": 2})
    reason = reason["hookSpecificOutput"]["permissionDecisionReason"]
    assert "claunch window run --workers 2 -- bash -c 'cd web && npm test'" in reason


def test_blocks_are_recorded(home):
    denied("npm test")
    denied("cargo test")
    rows = window_guard.blocks("s1")
    assert [r["rule"] for r in rows] == ["cargo test", "npm test"]


def test_the_cli_hook_is_fail_open(home, monkeypatch, capsys):
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.delenv("CLAUNCH_WINDOW_GRANT_ID", raising=False)
    for stdin, expect in ((json.dumps(payload("npm test")), True), (json.dumps(payload("ls")), False),
                          ("not json", False), ("", False)):
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        assert cli_window._cmd_guard(argparse.Namespace()) == 0
        out = capsys.readouterr().out
        assert bool(out) is expect
        if expect:
            assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


# ---- the Claude Code adapter ---------------------------------------------------------------- #
def test_the_hook_settings_carry_both_guards(home, tmp_path):
    profile.create("work")
    sdef = harness.normalize(harness.SessionDef(name="x", profile="work", cwd=str(tmp_path)))
    argv, _, _ = harness.build_command(sdef, restoring=False)
    settings = json.loads(argv[argv.index("--settings") + 1])
    (entry,) = settings["hooks"]["PreToolUse"]
    assert entry["matcher"] == "Bash"
    assert entry["hooks"] == [{"type": "command", "command": vm_guard.HOOK_COMMAND},
                              {"type": "command", "command": window_guard.HOOK_COMMAND},
                              {"type": "command", "command": kill_guard.HOOK_COMMAND}]


def test_the_literal_in_harness_is_the_one_in_window_guard():
    assert harness.WINDOW_GUARD_COMMAND == window_guard.HOOK_COMMAND


@pytest.mark.parametrize("shell", ["sh", "bash", "dash"])
def test_the_hook_command_starts_claunch_only_for_a_runner_word(tmp_path, shell):
    """Run the literal hook command with a fake claunch on PATH."""
    if sys.platform == "win32":
        pytest.skip("the hook runs under sh")
    if subprocess.run(["sh", "-c", f"command -v {shell}"], capture_output=True).returncode:
        pytest.skip(f"no {shell}")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claunch"
    fake.write_text("#!/bin/sh\necho \"guard ran: $* $(cat | head -c 40)\"\n")
    fake.chmod(0o755)
    base = {k: v for k, v in os.environ.items() if k not in ("CLAUNCH_SESSION", "CLAUNCH_WINDOW_GRANT_ID")}
    base["PATH"] = f"{bin_dir}:{os.environ['PATH']}"

    def hook(command, **env):
        stdin = json.dumps({"session_id": "x", "cwd": "/w", **payload(command)})
        res = subprocess.run([shell, "-c", window_guard.HOOK_COMMAND], env={**base, **env}, input=stdin,
                             capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
        return res.stdout.startswith("guard ran: window guard")

    for command in ("npm test", "cd web && npm run test:unit", "npx tsx --test", "vitest run", "npx jest",
                    "ctest", "go test ./...", "bash -c \"npm test\"", "node --test --test-concurrency=2"):
        assert hook(command, CLAUNCH_SESSION="s1"), command
    for command in ("ls", "pytest tests/", "uv run pytest tests/test_x.py", "git status", "cat tests/x"):
        assert not hook(command, CLAUNCH_SESSION="s1"), command
    assert not hook("npm test")                                                 # no session
    assert not hook("npm test", CLAUNCH_SESSION="s1", CLAUNCH_WINDOW_GRANT_ID="g-1")
