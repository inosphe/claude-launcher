"""A git commit identity for the commands the engine runs on a session's behalf.

The daemon starts without ``GIT_CONFIG_GLOBAL``: a session's shell sets it,
the daemon process does not. A command the daemon spawns that writes a
commit object -- ``git commit-tree`` in ``tools/merge_ready.py``, a test that
commits in a scratch repository -- therefore dies with ``Author identity
unknown`` and leaves nothing behind. Measured twice: the delayed-sweep
runner could not commit (claunch-bgya6, the workaround this module grew
out of), and a landing gate answered ``ready`` while the preview ref its
own landing receipt promised was never written (claunch-hq7aw).

The rule is one: fill an identity **only when git resolves none in that
environment**, and never overwrite one already there -- an explicit
``GIT_AUTHOR_NAME`` in the environment, or a ``user.name`` the config files
in it supply. The identity reaches exactly one child process's environment
and is never the process's own: a daemon identity that leaked into a
session's commits would stamp them with the wrong author.

Who fills it, and with which name:

``claunch engine``
    the engine's probes and verification commands
    (:func:`claude_launcher.daemon.instance_manifest.engine_env`, and
    cflow2's environment for verify and ``do: run``).
``claunch delayed sweep``
    the delayed-sweep runner (``daemon/delayed_sweep.py``), whose commits
    are the sweep's and whose name a test pins.
"""

from __future__ import annotations

import subprocess
from typing import Dict, List, Mapping, MutableMapping, Tuple

ENGINE_NAME = "claunch engine"
ENGINE_EMAIL = "engine@claunch.invalid"
SWEEP_NAME = "claunch delayed sweep"
SWEEP_EMAIL = "delayed-sweep@claunch.invalid"

#: ``(git config key, variable suffix)`` -- what git resolves, and the
#: ``GIT_<AUTHOR|COMMITTER>_<suffix>`` pair that answers the same question.
_IDENTITY = (("user.name", "NAME"), ("user.email", "EMAIL"))


#: The environment variables that decide what ``git config --get`` answers,
#: plus ``PATH`` (whether there is a git to ask at all). Two environments
#: that agree on these resolve the same identity, so the answer is cached per
#: signature: a probe polls a wait every few seconds, and every poll must not
#: start two ``git`` processes to learn something that cannot have changed
#: inside the same daemon process. A daemon restart (or a new config file
#: path) is what re-reads it.
_MATTERS = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM",
            "HOME", "XDG_CONFIG_HOME", "PATH")

_RESOLVED: Dict[Tuple[str, ...], Dict[str, bool]] = {}


def _ask(env: Mapping[str, str], key: str) -> bool:
    """Whether git resolves ``key`` from ``env``'s configuration.

    Run with no ``cwd``, exactly as the runner always asked it: the answer
    is about the configuration files the child would read. A git that fails
    or is absent answers ``False`` -- no identity, never a wrong one.
    """
    try:
        found = subprocess.run(["git", "config", "--get", key], env=dict(env),
                               capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return found.returncode == 0 and bool(found.stdout.strip())


def _resolved(env: Mapping[str, str], key: str) -> bool:
    signature = tuple(str(env.get(var) or "") for var in _MATTERS)
    answers = _RESOLVED.get(signature)
    if answers is None:
        answers = _RESOLVED[signature] = {k: _ask(env, k) for k, _ in _IDENTITY}
    return answers[key]


def ensure_git_identity(env: MutableMapping[str, str], *, name: str = ENGINE_NAME,
                        email: str = ENGINE_EMAIL) -> List[str]:
    """Give ``env`` a commit identity when git resolves none in it.

    ``env`` is one child process's environment, mutated in place; it is
    handed to ``git config --get``, so what counts as "already configured"
    is exactly what that child would resolve. Variables already present and
    non-empty are never replaced (``setdefault``, the rule the delayed-sweep
    runner has always used).

    Returns the variables it set, so a caller that must report what it did
    (and a test that must pin it) has the list rather than a re-read.
    """
    default = {"NAME": name, "EMAIL": email}
    changed: List[str] = []
    for key, var in _IDENTITY:
        if _resolved(env, key):
            continue
        value = default[var]
        for side in ("AUTHOR", "COMMITTER"):
            target = f"GIT_{side}_{var}"
            if str(env.get(target) or "").strip():
                continue
            env[target] = value
            changed.append(target)
    return changed
