"""Upload a commit's LFS objects before its ref is pushed (claunch-r1mxf).

git-lfs uploads object bodies from its ``pre-push`` hook. A push that skips
the hook (``git push --no-verify``, a checkout whose ``core.hooksPath`` holds
no git-lfs hook, a repository where ``git lfs install`` never ran) puts the
commit on the remote and leaves its LFS objects only in the local store: every
other clone then fails the smudge on checkout (shelter-zero-2, th-40922e,
claunch-5gomd).

The hook cannot be relied on even when it runs: it, like ``git lfs push
<remote> <ref>``, treats every commit reachable from a remote-tracking ref as
already uploaded, so an object first pushed without the hook stays missing.
:func:`ensure_objects` therefore names the objects themselves: the LFS files
that differ between a base (the merge-base with the first remote-tracking ref
the caller names that exists) and the pushed commit, uploaded with ``git lfs
push --object-id --stdin`` -- the oids go on stdin, so their number meets no
command-line limit. The server's batch API skips objects it already holds.

What it does not cover: an LFS object present only in a commit between the
base and the tip and changed again before the tip (the tip's tree is what is
compared), and objects of commits already pushed before this check existed
(operator repair: ``git lfs push --all <remote>`` from a checkout that holds
them).

An oid whose body is not in the local store would fail the upload even when
the server already holds it: ``git lfs push --object-id`` stats every named
object before it asks the server (measured with git-lfs 3.6.1: "Unable to stat
local media path", exit 2, also for an object the remote had). So the bodies
missing here (a ``GIT_LFS_SKIP_SMUDGE`` checkout, a merge of a commit fetched
without its objects) are first fetched from the same remote with ``git lfs
fetch <remote> <sha> -I <their paths>``. One still missing after that is on
neither side -- the shape of the shelter-zero-2 gap -- and fails the push with
its oid and path. A path with a comma cannot be named to ``-I`` (git-lfs splits
on commas), so its body, if missing, is reported the same way.

A repository whose pushed tree carries no ``filter=lfs`` attribute costs one
``git grep`` and nothing else.
"""

from __future__ import annotations

import os
import subprocess
from typing import Dict, Iterable, List, Optional, Sequence

#: Lines of git-lfs output an error carries.
TAIL_LINES = 5

#: Characters of one ``-I`` list: well inside the Windows command line limit
#: (32767) with the rest of the argv.
INCLUDE_CHUNK = 8000

#: Missing objects an error names one by one.
NAMED_MISSING = 10

#: The least a caller with a short push budget gives the upload: LFS bodies
#: (Unreal assets) run to hundreds of MB, which a budget sized for a ref
#: update does not cover.
MIN_UPLOAD_TIMEOUT = 1800.0


def upload_timeout(push_timeout: Optional[float]) -> Optional[float]:
    """The upload budget for a caller whose ref push has ``push_timeout``:
    at least :data:`MIN_UPLOAD_TIMEOUT`, ``None`` (no bound) stays ``None``."""
    return None if push_timeout is None else max(float(push_timeout), MIN_UPLOAD_TIMEOUT)


class LfsPushError(Exception):
    """The commit's LFS objects could not be uploaded: the ref must not be
    pushed."""


def _run(cwd: str, args: Sequence[str], *, timeout: Optional[float],
         stdin: Optional[str] = None, env: Optional[dict] = None):
    """One git call; a hang or a missing binary is an :class:`LfsPushError`
    (the ref is then not pushed), never a crash of the caller."""
    try:
        return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              input=stdin,
                              stdin=None if stdin is not None else subprocess.DEVNULL,
                              env=env)
    except subprocess.TimeoutExpired:
        raise LfsPushError(f"git {' '.join(args[:3])}: no answer within "
                           f"{timeout:.0f}s") from None
    except OSError as exc:
        raise LfsPushError(f"git {' '.join(args[:3])}: {exc}") from None


def _tail(text: str, n: int = TAIL_LINES) -> str:
    lines = [ln for ln in (text or "").strip().splitlines() if ln.strip()]
    return " | ".join(lines[-n:]) or "(no output)"


def uses_lfs(cwd: str, sha: str, *, env: Optional[dict] = None) -> bool:
    """True when the tree of ``sha`` has a ``.gitattributes`` naming
    ``filter=lfs``. One local ``git grep``."""
    proc = _run(cwd, ["grep", "-l", "-F", "-e", "filter=lfs", sha, "--",
                      ":(glob)**/.gitattributes"], timeout=60, env=env)
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _base(cwd: str, sha: str, refs: Iterable[str], env: Optional[dict]) -> str:
    for ref in refs:
        if not ref:
            continue
        got = _run(cwd, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                   timeout=60, env=env)
        if got.returncode != 0 or not got.stdout.strip():
            continue
        mb = _run(cwd, ["merge-base", got.stdout.strip(), sha], timeout=60, env=env)
        if mb.returncode == 0 and mb.stdout.strip():
            return mb.stdout.strip()
    return ""


def _listing(listing: str) -> Dict[str, List[str]]:
    """``git lfs ls-files -l`` lines (``<oid> <*|-> <path>``) as oid -> paths,
    in listing order."""
    out: Dict[str, List[str]] = {}
    for line in listing.splitlines():
        parts = line.split(" ", 2)
        if len(parts) == 3 and len(parts[0]) == 64:
            out.setdefault(parts[0], []).append(parts[2])
    return out


def _media_dir(cwd: str, env: Optional[dict]) -> str:
    got = _run(cwd, ["lfs", "env"], timeout=60, env=env)
    for line in (got.stdout or "").splitlines():
        if line.startswith("LocalMediaDir="):
            return line[len("LocalMediaDir="):].strip()
    raise LfsPushError(f"git lfs env names no LocalMediaDir: "
                       f"{_tail(got.stderr or got.stdout, 2)}")


def _missing(media: str, oids: Iterable[str]) -> List[str]:
    return [o for o in oids
            if not os.path.isfile(os.path.join(media, o[:2], o[2:4], o))]


def _chunks(paths: Sequence[str]) -> List[str]:
    out, cur = [], ""
    for path in paths:
        if "," in path:
            continue
        if cur and len(cur) + 1 + len(path) > INCLUDE_CHUNK:
            out.append(cur)
            cur = ""
        cur = f"{cur},{path}" if cur else path
    return out + ([cur] if cur else [])


def _fetch_missing(cwd: str, remote: str, sha: str, files: Dict[str, List[str]],
                   media: str, timeout: Optional[float], env: Optional[dict]) -> dict:
    """Fetch from ``remote`` the bodies of ``files`` absent from ``media``;
    raise naming the ones still absent. Answers ``{missing, fetched}``."""
    missing = _missing(media, files)
    if not missing:
        return {"missing": 0, "fetched": 0}
    said = ""
    for chunk in _chunks([p for o in missing for p in files[o]]):
        got = _run(cwd, ["lfs", "fetch", remote, sha, "-I", chunk],
                   timeout=timeout, env=env)
        if got.returncode != 0:
            said = got.stderr or got.stdout
    still = _missing(media, missing)
    if still:
        named = "; ".join(f"{o} ({', '.join(files[o])})" for o in still[:NAMED_MISSING])
        more = f" and {len(still) - NAMED_MISSING} more" if len(still) > NAMED_MISSING else ""
        raise LfsPushError(
            f"{len(still)} LFS object(s) of {sha[:12]} are neither in the local store nor "
            f"on {remote}: {named}{more}"
            + (f" (git lfs fetch: {_tail(said, 3)})" if said else ""))
    return {"missing": len(missing), "fetched": len(missing)}


def ensure_objects(cwd: str, remote: str, sha: str, *, base_refs: Sequence[str] = (),
                   timeout: Optional[float] = None, env: Optional[dict] = None) -> dict:
    """Upload to ``remote`` the LFS objects ``sha`` adds over its base.

    ``base_refs`` are refs (remote-tracking ones, in the order the caller
    prefers) whose merge-base with ``sha`` is the base; with none present the
    whole tree of ``sha`` is listed. ``timeout`` bounds the upload only and
    should be the caller's own push budget or longer (``None``: no bound).

    Answers ``{"lfs": False}`` for a tree without ``filter=lfs``, else
    ``{"lfs": True, "base": <sha or "">, "oids": <count>}``, with
    ``"fetched": <count>`` when bodies missing here were fetched first. Raises
    :class:`LfsPushError` when git-lfs is missing, the listing fails, a body is
    on neither side or the upload fails. ``timeout`` also bounds each fetch."""
    if not uses_lfs(cwd, sha, env=env):
        return {"lfs": False}
    ver = _run(cwd, ["lfs", "version"], timeout=60, env=env)
    if ver.returncode != 0:
        raise LfsPushError(
            f"{sha[:12]} has filter=lfs attributes but git-lfs is not installed "
            f"(git lfs version: {_tail(ver.stderr or ver.stdout, 2)}); its LFS objects "
            "cannot be uploaded, so the ref is not pushed")
    base = _base(cwd, sha, base_refs, env)
    listed = _run(cwd, ["lfs", "ls-files", "-l", *([base] if base else []), sha],
                  timeout=600, env=env)
    if listed.returncode != 0:
        raise LfsPushError(f"git lfs ls-files {base[:12] + ' ' if base else ''}"
                           f"{sha[:12]}: {_tail(listed.stderr or listed.stdout)}")
    files = _listing(listed.stdout)
    oids = list(files)
    out = {"lfs": True, "base": base, "oids": len(oids)}
    if not oids:
        return out
    got = _fetch_missing(cwd, remote, sha, files, _media_dir(cwd, env), timeout, env)
    if got["fetched"]:
        out["fetched"] = got["fetched"]
    up = _run(cwd, ["lfs", "push", "--object-id", "--stdin", remote],
              timeout=timeout, stdin="\n".join(oids) + "\n", env=env)
    if up.returncode != 0:
        raise LfsPushError(f"git lfs push --object-id {remote} ({len(oids)} objects): "
                           f"{_tail(up.stderr or up.stdout)}")
    return out
