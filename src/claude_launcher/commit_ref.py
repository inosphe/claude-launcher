"""Does this commit exist on the remote, at the ref it was named with?

The cross-machine commit check of ``docs/remote-commit-protocol.md``
(claunch-yq80p.7), as a library: ``tools/commit_check.py`` is its command line,
and ``claunch milestone publish`` / ``integrate --worker-ref`` (claunch-u5ql1)
run the same two checks in a milestone's target repository, where this
repository's ``tools/`` is not on disk.

* :func:`check_pushed` -- sending side: ``git ls-remote <remote>
  refs/heads/<ref>`` must print the SHA.
* :func:`check_received` -- receiving side: fetch ``<ref>``, then the SHA must
  exist and the ref must equal it (``exact``) or contain it (``contains``),
  optionally with ``parent_of`` among the SHA's parents.

Both return ``(code, lines)``; the codes are the command's exit codes and the
first line is the protocol's reply (``OK ...`` or ``NOT FOUND ...``). Nothing
here substitutes a nearby commit for the one named.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import List, Optional, Union

CONFIRMED = 0
REF_ELSEWHERE = 1
SHA_MISSING = 2
FETCH_FAILED = 3
BAD_ARGS = 4

#: A cross-machine reference names a full 40-hex SHA, never a short one.
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_FULL_SHA = FULL_SHA


def _git(repo: Union[str, Path], *args: str) -> subprocess.CompletedProcess:
    # git writes UTF-8; the locale codec would kill the reader thread
    # (claunch-gds6-subprocess-decode-cp949-ja5ih).
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )


def normalize_ref(ref: str) -> Optional[str]:
    """``refs/heads/x`` or ``x`` -> ``x``; a relative or remote-qualified name -> None.

    ``HEAD``, ``@{upstream}``, ``x~1`` and the like mean different commits on
    different machines, so they are refused rather than resolved.
    """
    name = ref.strip()
    if name.startswith("refs/heads/"):
        name = name[len("refs/heads/"):]
    elif name.startswith("refs/"):
        return None
    if (not name or name in ("HEAD", "@") or "@{" in name or name.endswith("/")
            or any(c in name for c in "~^:* ")):
        return None
    return name


def _not_found(sha: str, remote: str, ref: str, current: Optional[str], why: str) -> List[str]:
    return [f"NOT FOUND {sha} @ {remote}/{ref} (fetched {current or '-'})", why]


def check_pushed(repo: Union[str, Path], remote: str, ref: str, sha: str) -> tuple:
    proc = _git(repo, "ls-remote", remote, f"refs/heads/{ref}")
    if proc.returncode != 0:
        return FETCH_FAILED, [f"ls-remote {remote} refs/heads/{ref} failed: {proc.stderr.strip()}"]
    current = None
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == f"refs/heads/{ref}":
            current = parts[0]
    if current is None:
        return SHA_MISSING, _not_found(sha, remote, ref, None, f"{remote} has no refs/heads/{ref}; do not send")
    if current != sha:
        return REF_ELSEWHERE, _not_found(
            sha, remote, ref, current, f"{remote}/{ref} is {current}; push did not land {sha}; do not send")
    return CONFIRMED, [f"OK {sha} @ {remote}/{ref} (pushed)"]


def check_received(repo: Union[str, Path], remote: str, ref: str, sha: str, mode: str,
                   parent_of: Optional[str]) -> tuple:
    tracking = f"refs/remotes/{remote}/{ref}"
    # An explicit refspec: the remote-tracking ref is updated even when the
    # remote's configured fetch refspec is narrower (a single-branch clone).
    proc = _git(repo, "fetch", "--no-tags", remote, f"+refs/heads/{ref}:{tracking}")
    if proc.returncode != 0:
        return FETCH_FAILED, [f"fetch {remote} refs/heads/{ref} failed: {proc.stderr.strip()}"]
    head = _git(repo, "rev-parse", "--verify", "--quiet", f"{tracking}^{{commit}}")
    current = head.stdout.strip() if head.returncode == 0 else None
    if _git(repo, "cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:
        return SHA_MISSING, _not_found(sha, remote, ref, current, f"{sha} is not in this clone after the fetch")
    if current is None:
        return FETCH_FAILED, [f"fetch succeeded but {tracking} does not resolve"]
    if mode == "exact":
        if current != sha:
            return REF_ELSEWHERE, _not_found(sha, remote, ref, current, f"{remote}/{ref} is {current}, not {sha}")
    else:
        if _git(repo, "merge-base", "--is-ancestor", sha, current).returncode != 0:
            return REF_ELSEWHERE, _not_found(
                sha, remote, ref, current, f"{sha} is not an ancestor of {remote}/{ref} ({current})")
    if parent_of is not None:
        parents = _git(repo, "rev-list", "--parents", "-n", "1", sha).stdout.split()[1:]
        if parent_of not in parents:
            return REF_ELSEWHERE, _not_found(
                sha, remote, ref, current,
                f"{sha} does not have {parent_of} as a parent (parents: {' '.join(parents) or '-'})")
        mode = f"{mode}, parent {parent_of}"
    return CONFIRMED, [f"OK {sha} @ {remote}/{ref} ({mode})"]
