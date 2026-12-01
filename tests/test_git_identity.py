"""One git identity rule for the commands the engine runs (claunch-hq7aw).

The daemon starts without ``GIT_CONFIG_GLOBAL`` -- a session's shell sets it,
the daemon process does not -- so a command the daemon spawns that writes a
commit object died with ``Author identity unknown``: ``tools/merge_ready.py``
could not leave the preview ref its landing receipt stands for, and answered
``ready`` anyway. What this file pins:

* an environment that resolves no identity gets one, and the caller picks the
  name (the engine's own commands and the delayed-sweep runner differ);
* an environment that already resolves one, or that already carries
  ``GIT_AUTHOR_*``/``GIT_COMMITTER_*``, is left alone -- a daemon identity on
  a session's commits would be the wrong author;
* the daemon fills it at the engine's two environment seams (the probe and
  v1 command builder, and cflow2's verify/``do: run`` builder), and a
  process-mode caller -- the CLI, the stdio server, a session's own commands
  -- never gets it.
"""

from __future__ import annotations

import os

from claude_launcher import git_identity, request_context
from claude_launcher.cflow2 import runtime
from claude_launcher.daemon import instance_manifest as im

_IDENTITY_VARS = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_AUTHOR_NAME",
                  "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")


def _bare(tmp_path, monkeypatch):
    """An environment git can resolve no identity from, on any machine."""
    home = tmp_path / "bare-home"
    home.mkdir()
    for name in _IDENTITY_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return {"HOME": str(home), "PATH": os.environ.get("PATH", "")}


def test_an_environment_that_resolves_no_identity_gets_one(tmp_path, monkeypatch):
    env = _bare(tmp_path, monkeypatch)
    changed = git_identity.ensure_git_identity(env)
    assert sorted(changed) == ["GIT_AUTHOR_EMAIL", "GIT_AUTHOR_NAME",
                               "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_NAME"]
    assert env["GIT_AUTHOR_NAME"] == git_identity.ENGINE_NAME
    assert env["GIT_COMMITTER_EMAIL"] == git_identity.ENGINE_EMAIL


def test_the_caller_chooses_the_name(tmp_path, monkeypatch):
    """The sweep's commits are the sweep's: its name stays its own."""
    env = _bare(tmp_path, monkeypatch)
    git_identity.ensure_git_identity(env, name=git_identity.SWEEP_NAME,
                                     email=git_identity.SWEEP_EMAIL)
    assert env["GIT_AUTHOR_NAME"] == "claunch delayed sweep"
    assert env["GIT_COMMITTER_EMAIL"] == "delayed-sweep@claunch.invalid"


def test_a_configured_identity_is_left_alone(tmp_path, monkeypatch):
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = Someone\n\temail = someone@example.com\n",
                      encoding="utf-8")
    env = {"HOME": str(tmp_path), "GIT_CONFIG_GLOBAL": str(config),
           "PATH": os.environ.get("PATH", "")}
    assert git_identity.ensure_git_identity(env) == []
    assert "GIT_AUTHOR_NAME" not in env and "GIT_COMMITTER_NAME" not in env


def test_an_explicit_variable_is_never_overwritten(tmp_path, monkeypatch):
    env = _bare(tmp_path, monkeypatch)
    env["GIT_AUTHOR_NAME"] = "Given By Hand"
    git_identity.ensure_git_identity(env)
    assert env["GIT_AUTHOR_NAME"] == "Given By Hand"
    assert env["GIT_AUTHOR_EMAIL"] == git_identity.ENGINE_EMAIL


def test_the_lookup_is_cached_per_environment_signature(tmp_path, monkeypatch):
    """A probe polls a wait every few seconds; every poll must not start two
    ``git`` processes to learn something that cannot have changed inside the
    process. The answer is cached per the variables that decide it."""
    env = _bare(tmp_path, monkeypatch)
    seen = []
    real = git_identity._ask
    monkeypatch.setattr(git_identity, "_ask",
                        lambda one, key: (seen.append(key), real(one, key))[1])
    git_identity.ensure_git_identity(dict(env))
    assert len(seen) == 2
    git_identity.ensure_git_identity(dict(env))
    assert len(seen) == 2


def test_the_probe_and_v1_command_builder_fills_it(tmp_path, monkeypatch):
    base = _bare(tmp_path, monkeypatch)
    out = im.engine_env(dict(base), None)
    assert out["GIT_AUTHOR_NAME"] == git_identity.ENGINE_NAME
    assert out["GIT_COMMITTER_NAME"] == git_identity.ENGINE_NAME


def test_a_daemons_verify_and_run_environment_fills_it(tmp_path, monkeypatch):
    _bare(tmp_path, monkeypatch)
    request_context.set_mode(request_context.DAEMON)
    env = runtime.engine_env()
    assert env["GIT_AUTHOR_NAME"] == git_identity.ENGINE_NAME


def test_the_shared_environ_adds_no_identity_of_its_own(tmp_path, monkeypatch):
    """``request_context.environ`` is read by gh, reposync, the worktree
    helpers and the MCP proxy too; the fill lives at the engine's seams, so
    this function answers exactly what it did before (claunch-hq7aw)."""
    _bare(tmp_path, monkeypatch)
    request_context.set_mode(request_context.DAEMON)
    assert "GIT_AUTHOR_NAME" not in request_context.environ()


def test_a_process_mode_caller_keeps_the_environment_it_was_given(tmp_path, monkeypatch):
    """The CLI, the stdio server and a session's own commands carry the
    session's git identity; the daemon's must never be stamped on them."""
    _bare(tmp_path, monkeypatch)
    env = runtime.engine_env()
    assert "GIT_AUTHOR_NAME" not in env and "GIT_COMMITTER_NAME" not in env
