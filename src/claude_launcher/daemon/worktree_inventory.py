"""The launcher worktrees on this machine, who stands in them, and removing them.

Every session created with a worktree leaves a checkout under
``<repo>/.claude/worktrees/<name>`` (see :mod:`claude_launcher.worktree`), and
nothing ever takes one away: the session ends, is archived, and the checkout
stays with its branch and whatever was left in it. This module is the reading
the web UI's Worktrees page draws, and the one verb that clears them.

Which repositories are looked at: the registered workspaces, plus the
repository of every session record's directory. A session record carries its
directory and not the worktree it was cut into, so the two are joined on the
path — a session belongs to a worktree when its directory is that checkout or
inside it.

Three states, from the sessions joined to a checkout:

- ``active``   — at least one session that is not archived (running, paused
  or killed). Such a session can come back into that directory, so the
  checkout is not removed unless those sessions are archived with it.
- ``orphaned`` — sessions were joined, and every one of them is archived.
- ``unlinked`` — no session record names the checkout (records cleared, or a
  worktree made outside a session).

Removal never follows a link. ``git worktree remove`` deletes through a
directory junction or symlink inside the checkout into the tree it points at
(claunch-4m2s9: a borrowed ``node_modules`` junction took 562 tracked files of
another worktree with it), so every link inside the checkout is unlinked
first and only then is the checkout handed to git. The branch is kept: a
branch is history, and whether it can go is a separate decision.
"""

from __future__ import annotations

import bisect
import os
import stat
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from .. import worktree as worktree_mod

#: Read-only git calls are bounded; see ``worktree._READ_TIMEOUT``.
_READ_TIMEOUT = 20.0

STATE_ACTIVE = "active"
STATE_ORPHANED = "orphaned"
STATE_UNLINKED = "unlinked"

#: Candidate trunk names, in the order they are preferred.
TRUNKS = ("master", "main")

#: ``repo_root`` answers per directory, kept for the daemon's life. A session
#: directory's repository does not change, and the rail holds hundreds of
#: records whose directories would otherwise each cost a git process on every
#: page load.
_ROOT_CACHE: Dict[str, Optional[str]] = {}


def _key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _git(args: List[str], cwd: str, timeout: Optional[float] = _READ_TIMEOUT):
    return worktree_mod._git(args, cwd=cwd, timeout=timeout)


def _root_of(cwd: str) -> Optional[str]:
    """The main checkout of ``cwd``'s repository, cached, without git when the
    directory is itself a launcher worktree (the common case)."""
    if not cwd:
        return None
    marker = os.sep + str(worktree_mod.WORKTREES_SUBDIR) + os.sep
    norm = os.path.abspath(cwd)
    at = norm.lower().find(marker.lower())
    if at > 0:
        return norm[:at]
    key = _key(norm)
    if key not in _ROOT_CACHE:
        if not os.path.isdir(norm):
            return None  # not cached: a directory can appear later
        root = worktree_mod.repo_root(norm)
        _ROOT_CACHE[key] = str(root) if root else None
    return _ROOT_CACHE[key]


def repo_roots(dirs: Iterable[str]) -> List[str]:
    """Distinct repository roots of ``dirs`` that still exist, in first-seen
    order."""
    seen: Dict[str, str] = {}
    for d in dirs:
        root = _root_of(d)
        if root and _key(root) not in seen and os.path.isdir(root):
            seen[_key(root)] = root
    return list(seen.values())


def trunk(root: str) -> str:
    """The repository's trunk branch name, or ``""`` when it has neither."""
    done = _git(
        ["for-each-ref", "--format=%(refname:short)",
         *[f"refs/heads/{t}" for t in TRUNKS]],
        cwd=root,
    )
    have = set((done.stdout or "").split()) if done.returncode == 0 else set()
    return next((t for t in TRUNKS if t in have), "")


def _porcelain(root: str) -> List[dict]:
    """``git worktree list --porcelain`` as one dict per checkout."""
    done = _git(["worktree", "list", "--porcelain"], cwd=root)
    if done.returncode != 0:
        return []
    out: List[dict] = []
    cur: dict = {}
    for line in (done.stdout or "").splitlines() + [""]:
        if not line.strip():
            if cur:
                out.append(cur)
            cur = {}
            continue
        key, _, value = line.partition(" ")
        cur[key] = value.strip() if value else True
    return out


def _ahead_behind(root: str, base: str) -> Dict[str, Tuple[int, int]]:
    """``branch -> (ahead, behind)`` against ``base`` for every local branch,
    in one git call. Empty when git cannot answer (``ahead-behind`` needs git
    2.41); :func:`_merged_set` is the fallback."""
    done = _git(
        ["for-each-ref", f"--format=%(refname:short)\t%(ahead-behind:{base})",
         "refs/heads"],
        cwd=root,
    )
    if done.returncode != 0:
        return {}
    out: Dict[str, Tuple[int, int]] = {}
    for line in (done.stdout or "").splitlines():
        name, _, counts = line.partition("\t")
        parts = counts.split()
        if len(parts) == 2 and all(p.isdigit() for p in parts):
            out[name] = (int(parts[0]), int(parts[1]))
    return out


def _merged_set(root: str, base: str) -> Optional[set]:
    done = _git(
        ["for-each-ref", f"--merged={base}", "--format=%(refname:short)",
         "refs/heads"],
        cwd=root,
    )
    if done.returncode != 0:
        return None
    return set((done.stdout or "").split())


def _is_ancestor(root: str, sha: str, base: str) -> Optional[bool]:
    done = _git(["merge-base", "--is-ancestor", sha, base], cwd=root)
    if done.returncode in (0, 1) and not (done.stderr or "").strip():
        return done.returncode == 0
    return None


#: The longest a :class:`_GitRead` is kept even while its signature holds, in
#: seconds: the bound on what the signature cannot see (a ``gitdir`` file
#: rewritten in place with an unchanged time, a clock stepped back).
GIT_READ_TTL = 60.0

#: A signature whose newest time is younger than this, in seconds, is not
#: kept: a file's modification time is taken from a coarse clock, so a second
#: change within the same tick leaves the time where the first one put it,
#: and a reading kept under that time would hide the second change.
_RACY_SECONDS = 2.0


@dataclass(frozen=True)
class _GitRead:
    """What git answered about one repository, and the state it answered for.

    The Worktrees page asked git the same four questions on every load --
    the trunk, every branch's ahead/behind count, ``git worktree list``, and
    ``merge-base --is-ancestor`` for each detached checkout -- and nothing
    was kept, so a second load cost what the first did (claunch-lrt95.25:
    four of four stack samples of a live ``GET /api/worktrees`` were waiting
    on one of those children, 2.1 s a call with 1,550 checkouts). They change
    only when a local branch moves or a checkout is cut, removed, locked,
    moved or switched, and each of those moves a modification time
    :func:`_signature` reads; measured on the live repository, the local refs
    moved once in a minute and the worktree entries not at all.
    """

    sig: tuple
    when: float
    trunk: str
    counts: Dict[str, Tuple[int, int]]
    merged: Optional[frozenset]
    entries: Tuple[dict, ...]
    #: ``merge-base --is-ancestor`` per detached HEAD, asked the first time a
    #: listed row needs it: most detached entries of a repository are
    #: checkouts no listing shows (session scratch trees), and asking for all
    #: of them cost 13 s against 0.8 s for the listed ones.
    ancestors: Dict[str, Optional[bool]]
    #: Whether each entry's ``<checkout>/.git`` existed, in ``entries``
    #: order: ``git worktree list`` calls a checkout whose ``.git`` is gone
    #: prunable, and deleting a directory moves no time in the git directory.
    present: Tuple[bool, ...]


#: main checkout key -> :class:`_GitRead`.
_GIT_READS: Dict[str, _GitRead] = {}
_GIT_READS_LOCK = threading.Lock()


def _signature(root: str) -> Optional[tuple]:
    """The times that move when :class:`_GitRead` of ``root`` would answer
    differently, or None when ``root`` has no ``.git`` directory to read
    them from (nothing is kept then)."""
    from . import work_checkout

    common = os.path.join(root, ".git")
    if not os.path.isdir(common):
        return None
    return work_checkout.repo_signature(
        common, entry_files=("HEAD", "locked", "gitdir"), ref_tops=("heads",))


def _newest(sig: tuple) -> int:
    """The largest modification time anywhere in ``sig``, in nanoseconds."""
    best = -1
    for item in sig:
        if isinstance(item, tuple):
            best = max(best, _newest(item))
        elif isinstance(item, int):
            best = max(best, item)
    return best


def _present(entries: Iterable[dict]) -> Tuple[bool, ...]:
    return tuple(
        os.path.exists(os.path.join(str(e.get("worktree", "")), ".git"))
        for e in entries
    )


def _read_git(root: str) -> _GitRead:
    """The git answers for ``root``, kept while :func:`_signature` holds."""
    sig = _signature(root)
    now = time.monotonic()
    key = _key(root)
    if sig is not None:
        with _GIT_READS_LOCK:
            hit = _GIT_READS.get(key)
        if (hit is not None and hit.sig == sig and now - hit.when < GIT_READ_TTL
                and _present(hit.entries) == hit.present):
            return hit
    base = trunk(root)
    counts = _ahead_behind(root, base) if base else {}
    merged = None if counts or not base else _merged_set(root, base)
    entries = tuple(_porcelain(root))
    read = _GitRead(sig=sig or (), when=now, trunk=base, counts=counts,
                    merged=frozenset(merged) if merged is not None else None,
                    entries=entries, ancestors={}, present=_present(entries))
    if sig is not None and _newest(sig) < time.time_ns() - int(_RACY_SECONDS * 1e9):
        with _GIT_READS_LOCK:
            _GIT_READS[key] = read
    return read


def _ancestor(root: str, git: _GitRead, head: str) -> Optional[bool]:
    """Whether the detached ``head`` is in the trunk, kept in ``git``."""
    with _GIT_READS_LOCK:
        if head in git.ancestors:
            return git.ancestors[head]
    answer = _is_ancestor(root, head, git.trunk)
    with _GIT_READS_LOCK:
        git.ancestors[head] = answer
    return answer


def created_at(path: str) -> Optional[str]:
    """When the checkout was made, as ISO-8601 UTC.

    Read from the worktree's administrative ``commondir`` file, which
    ``git worktree add`` writes once and nothing rewrites; the checkout
    directory's own times move with every edit. Falls back to the
    directory's birth time where the platform keeps one.
    """
    stamp: Optional[float] = None
    try:
        text = Path(path, ".git").read_text(encoding="utf-8", errors="replace")
        if text.startswith("gitdir:"):
            admin = Path(text[len("gitdir:"):].strip())
            if not admin.is_absolute():
                admin = Path(path) / admin
            stamp = (admin / "commondir").stat().st_mtime
    except OSError:
        stamp = None
    if stamp is None:
        try:
            st = os.stat(path)
            stamp = getattr(st, "st_birthtime", None) or (
                st.st_ctime if sys.platform == "win32" else st.st_mtime
            )
        except OSError:
            return None
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds")


def _inside(child: str, parent: str) -> bool:
    c, p = _key(child), _key(parent)
    return c == p or c.startswith(p.rstrip(os.sep) + os.sep)


class _SessionsByPath:
    """The sessions of one inventory read, sorted by their directory's key.

    A checkout's sessions are those whose directory is the checkout or below
    it -- the :func:`_inside` test. Asking it of every session for every
    checkout is checkouts x sessions comparisons: 1,544 x 11,697 = 18 million
    on the live fleet, 25.6 s of a 42 s read (claunch-lrt95.24). Every key
    below a directory shares the prefix ``<dir key><sep>``, so with the keys
    sorted once those sessions are one contiguous run, found by bisection.
    """

    def __init__(self, sessions: List[dict]):
        keyed = sorted(
            (_key(s["cwd"]), at) for at, s in enumerate(sessions) if s.get("cwd")
        )
        self._keys = [k for k, _ in keyed]
        self._at = [at for _, at in keyed]
        self._sessions = sessions

    def _run(self, low: str, high: str) -> List[int]:
        return self._at[bisect.bisect_left(self._keys, low):
                        bisect.bisect_left(self._keys, high)]

    def inside(self, path: str) -> List[dict]:
        """The sessions :func:`_inside` ``path``, in the order given."""
        key = _key(path)
        below = key.rstrip(os.sep) + os.sep
        found = set(self._run(key, key + "\0"))
        found.update(self._run(below, below[:-1] + chr(ord(os.sep) + 1)))
        return [self._sessions[at] for at in sorted(found)]


def _state(sessions: List[dict]) -> str:
    if any(s.get("category") != "archived" for s in sessions):
        return STATE_ACTIVE
    return STATE_ORPHANED if sessions else STATE_UNLINKED


def default_bases(root: str) -> List[str]:
    """The directories a launcher worktree of ``root`` is cut into.

    One: ``<root>/.claude/worktrees``. :func:`list_repo` and :func:`index`
    take a wider list when a caller wants the checkouts under the session
    scratch trees as well (``claunch worktree list|prune``, whose whole
    reason for existing is the ones the page cannot see) -- those are real
    linked worktrees of the same repository, made by tools that cut into
    ``$CLAUNCH_SCRATCH`` rather than by :mod:`claude_launcher.worktree`.

    Plus, while checkouts made before I15 remain, an absolute
    ``CLAUNCH_WORKTREE_DIR`` read the old way (the value itself, not
    ``<value>/<repo name>``): :func:`worktree.legacy_bases`.
    """
    return [str(worktree_mod.worktrees_dir(Path(root))),
            *(str(p) for p in worktree_mod.legacy_bases(Path(root)))]


def _name_in(path: str, bases: List[str]) -> Optional[str]:
    """``path`` relative to the first base that contains it."""
    for base in bases:
        if _inside(path, base) and _key(path) != _key(base):
            return os.path.relpath(path, base).replace(os.sep, "/")
    return None


def list_repo(root: str, sessions: List[dict],
              bases: Optional[Iterable[str]] = None) -> dict:
    """Every launcher worktree of ``root`` with its branch, merge state and
    the sessions joined to it.

    ``sessions`` are ``{"name", "cwd", "category", "status", "created_at"}``
    dicts — the daemon's records reduced to what the join needs, so this can
    be read without a live manager. ``bases`` narrows or widens which
    directories count as a launcher worktree of this repository; see
    :func:`default_bases`.
    """
    wanted = list(bases) if bases is not None else default_bases(root)
    base_dir = str(worktree_mod.worktrees_dir(Path(root)))
    git = _read_git(root)
    base, counts, merged = git.trunk, git.counts, git.merged
    by_path = _SessionsByPath(sessions)
    items: List[dict] = []
    for entry in git.entries:
        path = os.path.abspath(str(entry.get("worktree", "")))
        if not path or _key(path) == _key(base_dir):
            continue
        name = _name_in(path, wanted)
        if name is None:
            continue
        ref = entry.get("branch")
        branch = ref[len("refs/heads/"):] if isinstance(ref, str) and \
            ref.startswith("refs/heads/") else ""
        head = str(entry.get("HEAD", "") or "")
        ahead = behind = None
        is_merged: Optional[bool] = None
        if base and branch and branch in counts:
            ahead, behind = counts[branch]
            is_merged = ahead == 0
        elif base and branch and merged is not None:
            is_merged = branch in merged
        elif base and head and not branch:
            is_merged = _ancestor(root, git, head)
        joined = by_path.inside(path)
        joined.sort(key=lambda s: s.get("created_at") or "")
        items.append({
            "name": name,
            "path": path,
            "branch": branch,
            "head": head[:12],
            "detached": not branch,
            "trunk": base,
            "merged": is_merged,
            "ahead": ahead,
            "behind": behind,
            "is_trunk": bool(branch) and branch == base,
            "missing": not os.path.isdir(path),
            "locked": "locked" in entry,
            "prunable": "prunable" in entry,
            "created_at": created_at(path),
            # How claunch made it ("cow", "git", ...); "" when unrecorded.
            "create_mode": worktree_mod.created_mode(Path(path)),
            # What its creation record says beyond the mode (a2): purpose,
            # owner, copy counts, warnings, post steps, error; {} when none.
            "create": worktree_mod.creation_summary(Path(path)),
            "sessions": joined,
            "state": _state(joined),
        })
    items.sort(key=lambda w: w.get("created_at") or "", reverse=True)
    return {"root": root, "trunk": base, "worktrees": items,
            "create": worktree_mod.creation_mode(Path(root))}


def inventory(roots: Iterable[str], sessions: List[dict],
              bases: Optional[Iterable[str]] = None) -> dict:
    """:func:`list_repo` for every root; a root git cannot read is reported,
    not raised."""
    repos: List[dict] = []
    errors: List[dict] = []
    for root in roots:
        try:
            repo = list_repo(root, sessions, bases=bases)
        except worktree_mod.WorktreeError as exc:
            errors.append({"root": root, "error": str(exc)})
            continue
        if repo["worktrees"]:
            repos.append(repo)
    return {"repos": repos, "errors": errors}


# --------------------------------------------------------------------------- #
# removing
# --------------------------------------------------------------------------- #
class RemoveError(Exception):
    """A checkout that was not removed, and why."""


def index(roots: Iterable[str],
          bases: Optional[Iterable[str]] = None) -> Dict[str, Tuple[str, dict]]:
    """``normalised path -> (root, porcelain entry)`` of every launcher
    worktree of ``roots`` -- one ``git worktree list`` per repository, read
    once for a whole batch rather than once per path in it."""
    out: Dict[str, Tuple[str, dict]] = {}
    for root in roots:
        wanted = list(bases) if bases is not None else default_bases(root)
        for entry in _porcelain(root):
            p = os.path.abspath(str(entry.get("worktree", "")))
            if _name_in(p, wanted) is not None:
                out[_key(p)] = (root, entry)
    return out


def find(roots: Iterable[str], path: str,
         bases: Optional[Iterable[str]] = None) -> Optional[Tuple[str, dict]]:
    """``(root, porcelain entry)`` of the launcher worktree at ``path``."""
    return index(roots, bases=bases).get(_key(path))


def changes(path: str) -> List[dict]:
    """Uncommitted files, including individual untracked files, read on demand.

    NUL delimiters preserve spaces, Unicode and newlines in paths. In v1 -z
    rename/copy records the destination precedes the original path.
    """
    done = _git(["--no-optional-locks", "status", "--porcelain=v1", "-z",
                 "--untracked-files=all", "--ignore-submodules=none"], cwd=path)
    if done.returncode:
        raise worktree_mod.WorktreeError((done.stderr or "git status failed").strip())
    records = iter(done.stdout.split("\0"))
    files = []
    for record in records:
        if not record:
            continue
        status = record[:2]
        item = {"path": record[3:], "status": status}
        if "R" in status or "C" in status:
            item["original_path"] = next(records)
        files.append(item)
    return files


def path_key(path: str) -> str:
    """The form two spellings of one path compare equal in."""
    return _key(path)


def inside(child: str, parent: str) -> bool:
    """Whether ``child`` is the directory ``parent`` or below it."""
    return _inside(child, parent)


def _is_link(entry: os.DirEntry) -> bool:
    try:
        if entry.is_symlink():
            return True
        is_junction = getattr(entry, "is_junction", None)
        if is_junction is not None and is_junction():
            return True
        attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
        return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    except OSError:
        return False


def unlink_links(path: str) -> List[str]:
    """Remove every symlink and junction under ``path`` — the link itself,
    never what it points at — and answer the paths removed.

    Walks without following a link, so a borrowed tree is never entered.
    """
    removed: List[str] = []
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            if _is_link(entry):
                try:
                    # A junction or directory symlink is removed with rmdir,
                    # which deletes the link and not the target's contents.
                    try:
                        os.rmdir(entry.path)
                    except OSError:
                        os.unlink(entry.path)
                    removed.append(entry.path)
                except OSError as exc:
                    raise RemoveError(
                        f"could not unlink {entry.path} before removal: {exc}"
                    ) from exc
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
            except OSError:
                continue
    return removed


def _hosts_this_daemon(path: str) -> bool:
    here = os.path.abspath(__file__)
    return _inside(here, path) or _inside(os.getcwd(), path)


def remove(root: str, path: str, *, force: bool = False) -> dict:
    """Remove the launcher worktree ``path`` of ``root``; the branch stays.

    Without ``force`` git refuses a checkout with modified or untracked
    files, and that refusal is passed on as the answer. With it, those files
    are discarded.
    """
    if _hosts_this_daemon(path):
        raise RemoveError("this daemon is running from that checkout")
    if not os.path.isdir(path):
        # The directory is already gone; only git's record of it is left.
        done = _git(["worktree", "prune"], cwd=root, timeout=None)
        if done.returncode != 0:
            raise RemoveError((done.stderr or "git worktree prune failed").strip())
        return {"path": path, "root": root, "unlinked": [], "pruned": True}
    if not force:
        # Ask the question git would refuse on *before* touching the tree:
        # unlinking first and then being refused would leave the checkout
        # standing with its links gone (claunch-0n31r).
        status = _git(["status", "--porcelain"], cwd=path)
        if status.returncode != 0:
            detail = (status.stderr or "").strip()
            raise RemoveError(detail or "git status failed")
        if (status.stdout or "").strip():
            raise RemoveError(
                f"'{path}' contains modified or untracked files, "
                "use --force to delete it"
            )
    links = unlink_links(path)
    args = ["worktree", "remove", *(["--force"] if force else []), path]
    done = _git(args, cwd=root, timeout=None)
    if done.returncode != 0 and os.path.isdir(path):
        # A session that was just archived can still hold a file open for a
        # moment on Windows; one retry covers that without hiding a refusal.
        time.sleep(1.0)
        done = _git(args, cwd=root, timeout=None)
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()
        raise RemoveError(detail or "git worktree remove failed")
    return {"path": path, "root": root, "unlinked": links}
