"""The measuring ref of a test window request (claunch-i5bqz.19,
docs/test-worker-pool.md section 10.2).

A request that may be run by a pool worker names the commit the run measures.
The client makes it a local ref under :data:`WINDOW_PREFIX` and reports it with
the request (``borrow_info["ref"]``):

* a clean tree: the ref points at HEAD, no commit is made;
* a tree with changes: a snapshot commit -- parent HEAD, the tree of the
  working directory (tracked changes and the untracked files ``.gitignore``
  does not exclude), built in a scratch index. The checkout's branch, index
  and working tree are not touched, and snapshots do not pile up: a request
  makes one child of HEAD, never a child of an earlier snapshot.

The ref's name is unique to the request (:func:`new_token`), so no ref is ever
moved to another commit and a push of it never needs force. The daemon pushes
it to the remote under :data:`POOL_PREFIX` only when a worker is to run the
request, and deletes it when the request ends (``daemon/pool_scheduler.py``).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import List, Optional

#: local refs of requests, in the repository's common git dir (every worktree
#: of a repository sees them)
WINDOW_PREFIX = "refs/claunch/window/"
#: refs on the remote of requests a worker runs
POOL_PREFIX = "refs/claunch/pool/"

#: untracked file names a request reports; the count is reported whole
UNTRACKED_REPORTED = 100
GIT_TIMEOUT = 60.0

_SNAPSHOT_ENV = {
    "GIT_AUTHOR_NAME": "claunch test window", "GIT_AUTHOR_EMAIL": "window@claunch.invalid",
    "GIT_COMMITTER_NAME": "claunch test window", "GIT_COMMITTER_EMAIL": "window@claunch.invalid",
}


def new_token() -> str:
    """A name part no other request has."""
    return uuid.uuid4().hex[:16]


def window_ref(token: str) -> str:
    return f"{WINDOW_PREFIX}{token}"


def pool_ref(grant_id: str) -> str:
    """The remote name of a request's ref: its grant id (unique per request)."""
    return f"{POOL_PREFIX}{grant_id}"


def public_url(url: str) -> str:
    """``url`` without the userinfo of a scheme URL
    (``https://user:token@host/x`` -> ``https://host/x``): what a lease, a log
    line or a refusal may carry of a remote (claunch-r1u0c). An scp-style
    address (``git@host:x``) names a login, never a secret, and is kept."""
    url = str(url or "").strip()
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url
    netloc, slash, path = rest.partition("/")
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    return f"{scheme}{sep}{netloc}{slash}{path}"


def repo_key(url: str) -> str:
    """What two remote URLs share when they name the same repository: host
    and path, lower case, without the scheme, the login, the port of an
    ``ssh://`` URL, a trailing ``.git`` or ``/``. ``https://h/o/r.git``,
    ``ssh://git@h:22/o/r`` and ``git@h:o/r`` give one key; a local path gives
    itself with ``/`` separators. Empty for an empty URL."""
    url = public_url(url)
    if not url:
        return ""
    scheme, sep, rest = url.partition("://")
    if sep and scheme.lower() == "file":
        # file:///C:/x and file:///srv/x name the paths C:/x and /srv/x
        rest = rest[1:] if len(rest) > 2 and rest[0] == "/" and rest[2] == ":" else rest
        sep, url = "", rest
    if sep:
        host, _, path = rest.partition("/")
        if scheme.lower() in ("ssh", "git+ssh", "ssh+git", "git"):
            host = host.split(":", 1)[0]
        key = f"{host}/{path}"
    elif _scp_host(url):
        host, _, path = url.partition(":")  # scp form: [user@]host:path
        key = f"{host.rsplit('@', 1)[-1]}/{path}"
    else:
        key = url.replace("\\", "/")
    key = key.rstrip("/")
    if key.endswith(".git"):
        key = key[:-4]
    return key.rstrip("/").lower()


def _scp_host(url: str) -> bool:
    """Whether a URL without a scheme is git's scp form ``[user@]host:path``:
    a colon before any slash, after more than one character (``C:/x`` and
    ``C:\\x`` are paths)."""
    head, sep, _ = url.partition(":")
    return bool(sep) and len(head) > 1 and "/" not in head and "\\" not in head


def remote_url(top: str, remote: str, *, push: bool = False) -> Optional[str]:
    """The URL git uses for ``remote`` in ``top`` (``--push``: for a push),
    with its userinfo taken off (:func:`public_url`); None when it has none."""
    url = _out(top, "remote", "get-url", *(["--push"] if push else []), remote)
    return public_url(url) if url else None


def _git(top: str, *args: str, env: Optional[dict] = None, timeout: float = GIT_TIMEOUT):
    return subprocess.run(["git", "-C", top, *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout, env=env)


def _out(top: str, *args: str, env: Optional[dict] = None) -> Optional[str]:
    try:
        proc = _git(top, *args, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def untracked_files(top: str) -> Optional[List[str]]:
    """The untracked files a snapshot would carry (not ignored); None when git fails."""
    try:
        proc = _git(top, "ls-files", "--others", "--exclude-standard", "-z")
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return [name for name in proc.stdout.split("\0") if name]


def snapshot_tree(top: str, *, untracked: bool = True) -> Optional[str]:
    """The tree of the working directory, built in a scratch index.

    The scratch index starts empty (``changed_tests.worktree_tree`` explains
    why the real index's stat cache is not trusted): ``add -A`` hashes every
    file from disk. Without ``untracked`` the index starts from HEAD and
    ``add -u`` takes the tracked changes only."""
    scratch = tempfile.mkdtemp(prefix="claunch-window-index-")
    try:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(scratch) / "index"))
        if not untracked:
            if _out(top, "read-tree", "HEAD", env=env) is None:
                return None
        try:
            proc = _git(top, "add", "-A" if untracked else "-u", env=env)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        return _out(top, "write-tree", env=env)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def make(top: str, token: str, *, untracked: bool = True) -> Optional[dict]:
    """Make the request's local ref and describe it, or None when it cannot
    be made (not a repository, git failing): the request is then reported
    without a ref and no worker runs it.

    ``{name, commit, tree, snapshot, untracked: [...], untracked_total}``;
    ``untracked`` lists what the snapshot carries beyond HEAD's tree (at most
    :data:`UNTRACKED_REPORTED` names)."""
    head = _out(top, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    head_tree = _out(top, "rev-parse", "--verify", "-q", "HEAD^{tree}")
    status = _out(top, "status", "--porcelain")
    if not head or not head_tree or status is None:
        return None
    name = window_ref(token)
    carried: List[str] = []
    if not status:
        commit, tree, snapshot = head, head_tree, False
    else:
        tree = snapshot_tree(top, untracked=untracked)
        if not tree:
            return None
        if tree == head_tree:
            # Changes that leave HEAD's tree as it is (a touched file): no
            # snapshot to make.
            commit, snapshot = head, False
        else:
            snapshot = True
            if untracked:
                carried = untracked_files(top) or []
            made = _out(top, "commit-tree", tree, "-p", head, "-m",
                        "claunch test window snapshot", env=dict(os.environ, **_SNAPSHOT_ENV))
            if not made:
                return None
            commit = made
    try:
        if _git(top, "update-ref", name, commit).returncode != 0:
            return None
    except (OSError, subprocess.TimeoutExpired):
        return None
    return {"name": name, "commit": commit, "tree": tree, "snapshot": snapshot,
            "untracked": carried[:UNTRACKED_REPORTED], "untracked_total": len(carried)}


def delete_local(top: str, name: str) -> bool:
    """Delete a local ref under :data:`WINDOW_PREFIX`; anything else is refused."""
    if not name.startswith(WINDOW_PREFIX):
        return False
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        return _git(top, "update-ref", "-d", name).returncode == 0
    return False


def list_local(top: str) -> List[str]:
    """The local ``refs/claunch/window/*`` of a repository."""
    listed = _out(top, "for-each-ref", "--format=%(refname)", WINDOW_PREFIX) or ""
    return [line for line in listed.splitlines() if line.startswith(WINDOW_PREFIX)]
