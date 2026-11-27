"""The branch a branch integrates into, read the one way every gate reads it.

``tools/merge_ready.py`` (the alignment gate), ``claunch gate abandoned-pr`` and
``tools/changed_tests.py --base auto`` (the targeted-test selection) all need the
answer, and for a year only the first one had a rule for a branch
with no upstream: merge_ready fell back to ``master``, abandoned-pr passed
``@{upstream}`` to ``git merge-base`` and answered "cannot tell" three times in
a row, sending the round to a person (claunch-05d2q, s7458-g on
``s7458-0ephi2-create-git-offloop``). Same branch state, two answers. The rule
lives here so that the two cannot drift again.

The rule:

* ``<branch>@{upstream}`` when git records one (``how == "upstream"``). A
  worker sets it with ``git branch --set-upstream-to=<base>`` -- a stacked
  child's upstream is its parent's branch, a PR worker's is ``<remote>/<base>``.
* otherwise :data:`DEFAULT_TARGET` (``how == "default"``).

Why the fallback is the local ``master`` and not ``origin/master``: it is the
value merge_ready (and ``tools/changed_tests.py``) already used. What the local
name does to a range ``merge-base(<target>, HEAD)..HEAD`` depends on where the
local ``master`` stands, and the two cases point in opposite directions:

* a local ``master`` that lags ``origin/master`` moves the merge-base to an
  older commit, so the range grows and a range-based check reads *more*
  commits than the remote base would give it;
* a local ``master`` that already contains commits of this branch (it was
  merged or fast-forwarded locally and not pushed yet) moves the merge-base to
  a newer commit, so the range shrinks -- to nothing when the whole branch is
  in it, and an empty range is what abandoned-pr reads as ``land``.

The fallback is a rule for a branch with no upstream, and the second case is
the reason a worker sets one (``git branch --set-upstream-to=<remote>/<base>``,
improv-worker-v2's remote-setup) instead of relying on the default.

Whether an upstream that is the branch's own remote copy (``origin/<branch>``,
what ``git push -u`` leaves) counts is the caller's question, and the callers
answer it differently on purpose: merge_ready reports it as "cannot tell" and
prints the command that puts the base back; abandoned-pr cannot afford a range
measured from its own pushed tip (it is empty, and an empty range is a false
``land``), so it falls back to the default. :func:`same_branch` is the test
both use. changed_tests asks git instead (``branch.<X>.merge`` is
``refs/heads/<X>``) and falls back to the default as well (claunch-d4yo).

Standard library only, like every gate module (``uv run --no-sync`` never
populates a worktree's ``.venv``).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Tuple, Union

#: The target a branch integrates into when git records no upstream.
DEFAULT_TARGET = "master"

UPSTREAM = "upstream"
DEFAULT = "default"


def integration_target(repo: Union[str, Path], branch: str) -> Tuple[str, str]:
    """``(target, how)`` for ``branch`` in ``repo``: its upstream when one is
    set (``how == "upstream"``), else :data:`DEFAULT_TARGET` (``"default"``).

    A missing upstream is an ordinary answer here, never an exception -- that
    is the whole point of the rule (claunch-05d2q)."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--abbrev-ref",
         "--symbolic-full-name", f"{branch}@{{upstream}}"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip(), UPSTREAM
    return DEFAULT_TARGET, DEFAULT


def same_branch(branch: str, target: str) -> bool:
    """Are these two names the same branch? ``master`` and ``origin/master``
    are one branch under two names; a branch whose upstream is its own remote
    copy is asking "is X ready to go into X"."""
    return branch == target or target.endswith("/" + branch)
