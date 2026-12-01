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

Each caller passes the directory its child will run in (``cwd``): the
answer is about that repository's configuration, not the daemon's. The
delayed-sweep runner is the one caller with no directory to name -- it
starts without one, and its commits are made in scratch repositories the
environment cannot point at -- so it keeps the old, directory-less answer.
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
#: plus ``PATH`` (whether there is a git to ask at all). The directory the
#: question is asked in decides it too -- a repository's own identity lives
#: in its ``.git/config`` -- so the caller's ``cwd`` joins this signature.
#: Two calls that agree on all of them resolve the same identity, so the
#: answer is cached per signature: a probe polls a wait every few seconds,
#: and every poll must not start two ``git`` processes to learn something
#: that cannot have changed inside the same daemon process. A daemon restart
#: (or a new config file path, or another working directory) re-reads it.
_MATTERS = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM",
            "HOME", "XDG_CONFIG_HOME", "PATH")

_RESOLVED: Dict[Tuple[str, ...], Dict[str, bool]] = {}


def _ask(env: Mapping[str, str], key: str, cwd: str = "") -> bool:
    """Whether git resolves ``key`` from ``env``'s configuration *in* ``cwd``.

    The question is the child's, not this process's: a repository that keeps
    its identity only in ``.git/config`` answers yes from inside it and no
    from anywhere else, and a wrong "no" here is what fills
    ``GIT_AUTHOR_*`` over that repository's own author (claunch-hq7aw.1).
    ``git -C <cwd>`` asks where the child will run; with no ``cwd`` the
    answer is this process's own, as the delayed-sweep runner has always
    asked it.

    A git that fails or is absent answers ``False`` -- no identity, never a
    wrong one.
    """
    argv = ["git"] + (["-C", str(cwd)] if cwd else []) + ["config", "--get", key]
    try:
        found = subprocess.run(argv, env=dict(env),
                               capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return found.returncode == 0 and bool(found.stdout.strip())


def _resolved(env: Mapping[str, str], key: str, cwd: str = "") -> bool:
    signature = (str(cwd or ""),) + tuple(str(env.get(var) or "")
                                          for var in _MATTERS)
    answers = _RESOLVED.get(signature)
    if answers is None:
        answers = _RESOLVED[signature] = {k: _ask(env, k, cwd) for k, _ in _IDENTITY}
    return answers[key]


def ensure_git_identity(env: MutableMapping[str, str], *, cwd: str = "",
                        name: str = ENGINE_NAME,
                        email: str = ENGINE_EMAIL) -> List[str]:
    """Give ``env`` a commit identity when git resolves none in it.

    ``env`` is one child process's environment, mutated in place; it is
    handed to ``git config --get``, so what counts as "already configured"
    is exactly what that child would resolve.

    ``cwd`` is the directory the child will run in. Pass it whenever the
    caller knows it: a repository that keeps ``user.name``/``user.email``
    only in its own ``.git/config`` resolves an identity there and nowhere
    else, and asking anywhere else would fill ``GIT_AUTHOR_*`` over that
    repository's author -- environment variables outrank ``.git/config``
    (claunch-hq7aw.1). With no ``cwd`` the question is this process's own,
    exactly as before.

    Variables already present and non-empty are never replaced
    (``setdefault``, the rule the delayed-sweep runner has always used).

    Returns the variables it set, so a caller that must report what it did
    (and a test that must pin it) has the list rather than a re-read.
    """
    default = {"NAME": name, "EMAIL": email}
    changed: List[str] = []
    for key, var in _IDENTITY:
        if _resolved(env, key, cwd):
            continue
        value = default[var]
        for side in ("AUTHOR", "COMMITTER"):
            target = f"GIT_{side}_{var}"
            if str(env.get(target) or "").strip():
                continue
            env[target] = value
            changed.append(target)
    return changed
