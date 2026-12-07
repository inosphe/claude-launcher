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

``claunch-hq7aw.1`` adds the second half of "already configured": *where*
the child runs. A repository may keep ``user.name``/``user.email`` only in
its own ``.git/config``; those resolve inside it and nowhere else, and an
``GIT_AUTHOR_*`` filled from a directory-less answer outranks them. So the
caller names the directory (:func:`_repo_with_a_local_identity` pins the
author a commit really lands with), the answer is cached per directory as
well as per environment, and a caller with no directory to name -- the
delayed-sweep runner -- asks exactly the argv it always did.
"""

from __future__ import annotations

import os
import subprocess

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


def _repo_with_a_local_identity(tmp_path, name="repo"):
    """A repository whose only identity is its own ``.git/config``."""
    repo = tmp_path / name
    env = {"HOME": str(tmp_path / "bare-home"), "PATH": os.environ.get("PATH", ""),
           "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q", str(repo)], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Repo Local"],
                   env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email",
                    "repo-local@example.com"], env=env, check=True)
    return repo


def _author_of_a_new_commit(repo, env):
    """What a commit made with ``env`` in ``repo`` is really authored by."""
    subprocess.run(["git", "-C", str(repo), "commit", "--allow-empty", "-m", "pin"],
                   env=env, check=True, capture_output=True)
    found = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%an <%ae>"],
                           capture_output=True, text=True, check=True)
    return found.stdout.strip()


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
                        lambda one, key, cwd="": (seen.append(key), real(one, key, cwd))[1])
    git_identity.ensure_git_identity(dict(env))
    assert len(seen) == 2
    git_identity.ensure_git_identity(dict(env))
    assert len(seen) == 2


def test_a_repositorys_own_identity_is_not_overwritten(tmp_path, monkeypatch):
    """The daemon's environment resolves no identity and the repository keeps
    one in ``.git/config``. Asked from *inside* the repository, git answers
    it, so nothing is filled -- and the commit that follows really carries
    that author (claunch-hq7aw.1: an env variable outranks ``.git/config``,
    so filling here would silently stamp the engine on the repository's
    commits)."""
    repo = _repo_with_a_local_identity(tmp_path)
    env = _bare(tmp_path, monkeypatch)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    assert git_identity.ensure_git_identity(env, cwd=str(repo)) == []
    assert "GIT_AUTHOR_NAME" not in env and "GIT_COMMITTER_NAME" not in env
    assert _author_of_a_new_commit(repo, env) == "Repo Local <repo-local@example.com>"


def test_a_directory_without_its_own_identity_still_gets_one(tmp_path, monkeypatch):
    """The same environment, asked in a repository with no identity of its
    own, resolves nothing -- so it is filled. Two directories, one answer
    each: the directory is part of the question."""
    plain = _repo_with_a_local_identity(tmp_path, "plain")
    for key in ("user.name", "user.email"):
        subprocess.run(["git", "-C", str(plain), "config", "--unset", key], check=True)
    env = _bare(tmp_path, monkeypatch)
    changed = git_identity.ensure_git_identity(env, cwd=str(plain))
    assert sorted(changed) == ["GIT_AUTHOR_EMAIL", "GIT_AUTHOR_NAME",
                               "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_NAME"]


def test_the_lookup_is_cached_per_directory(tmp_path, monkeypatch):
    """An answer asked in one directory says nothing about another: the
    cache key carries the directory, so a probing session that polls from
    a checkout and a run that commits in its worktree stay apart."""
    kept = _repo_with_a_local_identity(tmp_path, "kept")
    bare = _repo_with_a_local_identity(tmp_path, "bare")
    for key in ("user.name", "user.email"):
        subprocess.run(["git", "-C", str(bare), "config", "--unset", key], check=True)
    env = _bare(tmp_path, monkeypatch)
    assert git_identity.ensure_git_identity(dict(env), cwd=str(kept)) == []
    changed = git_identity.ensure_git_identity(dict(env), cwd=str(bare))
    assert "GIT_AUTHOR_NAME" in changed


def test_without_a_directory_the_question_is_the_processs_own(tmp_path, monkeypatch):
    """The delayed-sweep runner names no directory. Its call must stay the
    argv it always was -- a changed answer there changes what the sweep's
    commits are authored by, and that is outside this issue."""
    asked = []
    real = git_identity.subprocess.run
    monkeypatch.setattr(git_identity.subprocess, "run",
                        lambda argv, **kw: (asked.append(list(argv)), real(argv, **kw))[1])
    git_identity.ensure_git_identity(_bare(tmp_path, monkeypatch))
    assert asked == [["git", "config", "--get", "user.name"],
                     ["git", "config", "--get", "user.email"]]


def test_the_probe_and_v1_command_builder_fills_it(tmp_path, monkeypatch):
    base = _bare(tmp_path, monkeypatch)
    out = im.engine_env(dict(base), None)
    assert out["GIT_AUTHOR_NAME"] == git_identity.ENGINE_NAME
    assert out["GIT_COMMITTER_NAME"] == git_identity.ENGINE_NAME


def test_a_daemons_verify_and_run_environment_fills_it(tmp_path, monkeypatch):
    # runtime.engine_env reads this process's environment, not the dict
    # _bare returns: its HOME must be the bare one too, or git finds the
    # real ~/.gitconfig and resolves an identity there
    monkeypatch.setenv("HOME", _bare(tmp_path, monkeypatch)["HOME"])
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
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
