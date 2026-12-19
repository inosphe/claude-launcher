"""Removing a launcher checkout: the one deletion every caller goes through
(claunch-t9ska.4, design th-a0dbf0 v3 section 3, invariants I2 I9 I10 I11).

``claunch worktree remove``, the Worktrees page, ``claunch worktree prune``
and ``claunch milestone scope-prune`` all end in :func:`remove`. It answers
``{"state": removed|partial|kept, "reason", "left", "links", ...}`` and never
raises for a checkout it decided to keep.

**A link is never followed** (the user's first requirement, th-a0dbf0
m-4b5f63a9; spec m-150dcc52). The rules this file keeps:

1. Whether an entry is a link is read from ``os.lstat`` alone -- its reparse
   attribute and tag -- through :func:`worktree_clone.links.classify`, the
   one shared test. Any reparse point is a link, whatever its tag; nothing
   here calls ``os.path.isdir``, ``Path.is_dir`` or ``DirEntry.is_junction``.
2. A link is removed as itself with :func:`worktree_clone.links.remove_link`
   (a directory link with ``os.rmdir``, a file link with ``os.unlink``). The
   walk enters only an entry classified ``dir``.
3. No ``shutil.rmtree``, ``Remove-Item -Recurse``, ``rd /s``, ``git clean``
   or ``git worktree remove`` (with or without ``--force``): git is asked only
   to list (``status``, ``worktree list``, ``rev-parse``, and for a nested
   clone ``rev-list`` -- :func:`clone_verdict`, claunch-t9ska.19). The registration
   of the removed checkout goes with its own admin entry only
   (:func:`_unregister`): ``git worktree prune`` would unregister *every*
   worktree whose directory is out of sight at that moment -- another
   session's on a drive that is briefly away included -- and the cleanup
   rules do not prune globally (claunch-u87as, claunch-wuaup.1,
   claunch-t9ska.14).
4. Before an entry is deleted, the real path of the directory holding it must
   lie inside the real path of the checkout; otherwise the removal stops
   there and the checkout is kept, with what was left.
5. Proven by a real junction in ``tests/test_worktree_remove.py`` (I10) on
   every deletion path: :func:`remove`, :func:`delete_entries` (a ``temp``
   checkout's ``??`` cleanup), a second :func:`remove` of a ``partial`` one,
   and a tree deeper than MAX_PATH (``\\\\?\\`` paths).

What is kept (I11): a modified tracked file, and a ``??`` file that the
creation snapshot (:func:`worktree.read_snapshot`) does not hold as it is now.
Ignored files go. A checkout without a snapshot therefore keeps every ``??``
file -- which is what ``git worktree remove`` without ``--force`` refused.

Whose checkout (I9): the owner is the creation record's ``owner``
(:func:`worktree.create`) or, for a scope checkout made before
``worktree.create`` made them, the ``session`` of its scope owner record. An
automatic removal (``explicit=False``) takes only its own session's; one with
no record is kept as "owner unknown". An explicit removal takes a checkout with
no record, and refuses another session's while it runs inside a session.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import worktree as worktree_mod
from .worktree_clone import links

#: Whether a link inside a checkout is removed (as itself) or keeps the whole
#: checkout. Switched on once the real-junction tests (I10) passed on every
#: deletion path (tests/test_worktree_remove.py pins the value); False keeps a
#: checkout holding a link whole, as scope_prune did before.
REMOVE_LINKS = True

#: The scope owner record milestone.py wrote before ``worktree.create`` made
#: scope checkouts (claunch-l3pur.1); read here as a second owner source.
SCOPE_OWNER = "claunch-scope-owner.json"

#: Seconds before the one retry of a walk that met a held file (a file another
#: process held made the first attempt fail and the second succeed on two of
#: the checkouts removed by hand, claunch-l3pur.1; holder: cause unknown).
RETRY_SECONDS = 3.0

#: How many leftover paths an answer lists.
LEFT_SHOWN = 20

REMOVED, PARTIAL, KEPT = "removed", "partial", "kept"

#: Why a checkout was kept (the answer's ``code``; ``removed``/``partial``
#: otherwise): a guarded path (main checkout, the caller's own, a link at the
#: path), not a worktree of the repository, its owner, changes that would be
#: lost (I11), a link while :data:`REMOVE_LINKS` is off, and a walk stopped by
#: the boundary check; a checkout with a creation record outside the
#: worktrees root (claunch-t9ska.12).
GUARDED, NOT_WORKTREE, OWNER, CHANGES, LINK, OUTSIDE, OUTSIDE_ROOT = (
    "guarded", "not_worktree", "owner", "changes", "link", "outside", "outside_root")

#: How :func:`remove` decided the checkout is one it may take (the answer's
#: ``judged_by``): its creation record and the worktrees root, the record's
#: named path (``worktree.create(named_path=True)``), or -- no record -- its
#: git registration alone. ``registration`` rows are the exception path the
#: epic counts down to zero (claunch-t9ska.12 DESIGN).
BY_RECORD, BY_NAMED_PATH, BY_REGISTRATION = "record", "named_path", "registration"

_HELD = {errno.EACCES, errno.EBUSY, errno.EPERM}
_HELD_WINERRORS = {5, 32, 33, 145}  # denied, sharing, lock violation, not empty


class _Outside(Exception):
    """A directory the walk reached resolves outside the checkout."""


def _ext(path: str) -> str:
    """``path`` in the form every os call here uses: absolute, and on Windows
    with the ``\\\\?\\`` prefix so a path over MAX_PATH works."""
    p = os.path.abspath(path)
    if sys.platform != "win32" or p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def _plain(path: str) -> str:
    """``path`` without the extended prefix (what an answer reports)."""
    if path.startswith("\\\\?\\UNC\\"):
        path = "\\\\" + path[len("\\\\?\\UNC\\"):]
    elif path.startswith("\\\\?\\"):
        path = path[len("\\\\?\\"):]
    return os.path.normpath(path)


def _real(path: str) -> str:
    """The real path of ``path``, normalised for comparison."""
    return os.path.normcase(_plain(os.path.realpath(path)))


def _within(child_real: str, parent_real: str) -> bool:
    return child_real == parent_real or child_real.startswith(parent_real.rstrip(os.sep) + os.sep)


def _held(exc: OSError) -> bool:
    return exc.errno in _HELD or getattr(exc, "winerror", None) in _HELD_WINERRORS


def linked_checkout(directory: str) -> bool:
    """``directory`` is a linked worktree ``git worktree add`` made: its
    ``.git`` is a file (not a link) naming ``gitdir: <admin>``, and that
    admin directory holds a ``commondir`` file. A submodule checkout's admin
    (``<repo>/.git/modules/<name>``) has none, and a ``gitdir:`` file whose
    admin is gone names no repository: both are ordinary files of a tree
    (claunch-t9ska.17 review, s1433-bl (f)(g)). Judged by
    :func:`links.classify` and the file's text; nothing followed.

    The admin's back reference (its own ``gitdir`` file) is not asked: a
    candidate is never deleted as an ordinary directory, whatever that says
    (s1433-bl @2549fa528)."""
    dotgit = os.path.join(directory, ".git")
    if links.classify(dotgit) != links.FILE:
        return False
    try:
        with open(dotgit, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(4096).strip()
    except OSError:
        return False
    if not text.startswith("gitdir:"):
        return False
    admin = text[len("gitdir:"):].strip()
    if not admin:
        return False
    if not os.path.isabs(admin):
        # normpath: under an extended (``\\?\``) path Windows takes ``..``
        # literally and refuses the name (WinError 123)
        admin = os.path.normpath(os.path.join(directory, admin))
    try:
        return links.classify(os.path.join(admin, "commondir")) == links.FILE
    except OSError:
        return True  # cannot tell: a candidate, which is kept, never deleted


#: A directory name pytest makes inside a basetemp (claunch-t9ska.19): an
#: xdist worker's ``popen-gw<N>``, or ``test_<name><N>``, the directory
#: pytest's ``tmp_path`` fixture makes directly under a basetemp. An
#: unanchored git clone below a path component matching this is a test
#: fixture and goes with the tree; a name that does not match is kept.
#: One pattern; pinned by ``tests/test_nested_clones.py``.
PYTEST_ARTIFACT_DIR = re.compile(r"^(?:popen-gw\d+|test_.*\d+)$")

#: The two names above apart: an xdist worker directory (counts anywhere
#: below the top) and a per-test tmp_path directory pytest makes directly
#: under a basetemp root (counts only when its parent reads as that root).
_POPEN_WORKER_DIR = re.compile(r"^popen-gw\d+$")
_PYTEST_TMP_DIR = re.compile(r"^test_.*\d+$")

#: A directory name pytest's ``tmp_path_factory.mktemp`` makes inside a
#: basetemp (claunch-ef0q8): ``<name><N>``, and the ``-wt`` / ``-clone``
#: siblings tests make beside it (``repo-templates0``, ``explicit0``,
#: ``explicit0-wt``, ``upstream0-clone``). Counts only as an entry directly
#: under a pytest basetemp root (one that also holds at least one
#: :data:`PYTEST_ARTIFACT_DIR` name, :func:`_basetemp_entries`), never by
#: itself.
PYTEST_MKTEMP_DIR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\d+(?:-(?:wt|clone))?$")

#: How much of a directory must hold strict pytest names (:data:`PYTEST_ARTIFACT_DIR`)
#: to read as a basetemp root: at least this share, whether the remaining
#: entries are mktemp-shaped or plain (one test may make a plain
#: ``tree-checkout`` beside its tmp dirs; a person's directory with one
#: ``test_api1`` and their ``project2``, ``v3`` must not qualify --
#: s1433 msg-a7e9d8435db6).
BASETEMP_STRICT_RATIO = (9, 10)

#: A remote URL with a scheme (``ssh://``, ``https://``, ``git://``) or
#: scp-like (``user@host:path``, ``host:path``): outside whatever tree is
#: being deleted. A Windows drive path (``C:\...``, ``C:/...``) is a local
#: path and is checked before this (s1433 msg-38e49beb5160).
_NETWORK_REMOTE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://|^[^/\\:]+:")
_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")

#: Seconds one git question about a nested clone may take.
CLONE_GIT_TIMEOUT = 60

#: Why a nested git clone was kept (the ``code`` of a ``kept_clones`` row,
#: :func:`clone_verdict`): no remote outside the tree and not in a test
#: basetemp (``unanchored_clone``); anchored, but with uncommitted files
#: (:data:`CHANGES`), a stash (``stash``), commits reachable from no
#: remote-tracking ref (``unpushed``), or unreadable to git (``unreadable``).
UNANCHORED_CLONE, STASH, UNPUSHED_CLONE, UNREADABLE_CLONE = (
    "unanchored_clone", "stash", "unpushed", "unreadable")


def _remote_urls(git_dir: str) -> Optional[List[str]]:
    """The URLs of the clone's ``[remote ...]`` sections, or ``None`` when
    its config cannot be read. ``[submodule ...]`` URLs are not remotes."""
    try:
        with open(os.path.join(git_dir, "config"), "r", encoding="utf-8",
                  errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    urls: List[str] = []
    in_remote = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("["):
            in_remote = s == "[remote]" or s.startswith("[remote ")
            continue
        if in_remote:
            key, sep, val = s.partition("=")
            if sep and key.strip().lower() == "url" and val.strip():
                urls.append(val.strip())
    return urls


def _remote_is_outside(url: str, clone_dir: str, top_written: str) -> bool:
    """Whether a clone's remote URL names something outside the tree being
    deleted: a network URL (other than ``file://``) is outside; a local
    path -- ``file://`` or a plain path, relative taken from the clone --
    is outside when it is not under ``top_written``. Compared as written, no
    link resolved (invariant 1): a junction inside the tree that leads out
    reads as inside."""
    u = url.strip().strip('"')
    if not u:
        return False
    if u.lower().startswith("file://"):
        target = u[len("file://"):]
        if re.match(r"^/[A-Za-z]:", target):
            target = target[1:]
    elif not _DRIVE_PATH.match(u) and _NETWORK_REMOTE.match(u):
        return True
    else:
        target = u if os.path.isabs(u) else os.path.join(clone_dir, u)
    return not _under(target, top_written)


def _mktemp_name(name: str) -> bool:
    """Whether ``name`` has the :data:`PYTEST_MKTEMP_DIR` shape (a strict
    :data:`PYTEST_ARTIFACT_DIR` name matches it too; callers that need the
    strict set apart check that first)."""
    return bool(PYTEST_MKTEMP_DIR.match(name))


def _basetemp_strict(entries) -> bool:
    """Whether every entry is a strict :data:`PYTEST_ARTIFACT_DIR` name (the
    t9ska.19 rule; claunch-ef0q8 keeps this strict test for the worktree
    judgement of a session's own repository, without the mktemp widening)."""
    return bool(entries) and all(PYTEST_ARTIFACT_DIR.match(n) for n in entries)


def _basetemp_entries(names) -> bool:
    """Whether a directory's entry names read as those of a pytest basetemp
    directory (claunch-ef0q8): at least one strict pytest name
    (:data:`PYTEST_ARTIFACT_DIR`, a ``test_<name><N>`` tmp_path or a
    ``popen-gw<N>`` worker directory), and at least :data:`BASETEMP_STRICT_RATIO`
    of the entries are strict (the rest may be :data:`PYTEST_MKTEMP_DIR`
    names or a few plain ones like ``tree-checkout``). A person's directory
    with one ``test_api1`` beside ``project2``, ``v3``, or ``run1``/``run2``,
    or ``test_feature2`` beside their notes, is not one (s1433
    msg-38e49beb5160, msg-a7e9d8435db6)."""
    names = list(names)
    if not names:
        return False
    strict = sum(1 for n in names if PYTEST_ARTIFACT_DIR.match(n))
    if not strict:
        return False
    num, den = BASETEMP_STRICT_RATIO
    return strict * den >= len(names) * num


def _basetemp_root(path: str) -> bool:
    """Whether ``path`` holds as a pytest basetemp directory right now."""
    try:
        entries = os.listdir(path)
    except OSError:
        return False
    return _basetemp_entries(entries)


def _basetemp_root_strict(path: str) -> bool:
    """Whether ``path`` holds a strict pytest basetemp directory right now
    (:func:`_basetemp_strict`)."""
    try:
        entries = os.listdir(path)
    except OSError:
        return False
    return _basetemp_strict(entries)


def _pytest_artifact(clone_dir: str, top_written: str, is_basetemp=None,
                     allow_mktemp: bool = True) -> bool:
    """Whether ``clone_dir`` sits under a name pytest makes below
    ``top_written``, as written: a ``popen-gw<N>`` directory anywhere, or a
    ``test_<name><N>`` or :data:`PYTEST_MKTEMP_DIR` directory directly under
    a pytest basetemp root (claunch-ef0q8). ``is_basetemp(path)`` says
    whether a directory was a basetemp root; the deletion walk passes the
    entries it saw before it removed any of them (:meth:`_Walk._tree`),
    ``None`` lists the directory now."""
    rel = os.path.relpath(_as_written(clone_dir), top_written)
    if rel in (os.curdir, os.pardir) or rel.startswith(os.pardir + os.sep):
        return False
    root = is_basetemp or _basetemp_root
    here = top_written
    for part in rel.split(os.sep):
        if _POPEN_WORKER_DIR.match(part):
            return True
        if _PYTEST_TMP_DIR.match(part) or (allow_mktemp and _mktemp_name(part)):
            if root(here):
                return True
        here = os.path.join(here, part)
    return False


def strict_pytest_artifact(path: str, top) -> bool:
    """Whether ``path`` sits under a strict pytest basetemp artifact name
    below ``top`` as written: a ``popen-gw<N>`` directory anywhere, or a
    ``test_<name><N>`` directory directly under a basetemp root whose entries
    are all strict :data:`PYTEST_ARTIFACT_DIR` names. The mktemp widening and
    its ratio guard do not apply here (claunch-ef0q8, s1433 msg-9737cb3fe9c6).
    Links are not resolved."""
    return _pytest_artifact(path, _as_written(top), _basetemp_root_strict,
                            allow_mktemp=False)


def _clone_git(clone_dir: str, *args: str, stdin: Optional[str] = None):
    """One read-only git question about ``clone_dir`` (listing only, as the
    module docstring allows: ``status``, ``rev-parse``, ``rev-list``)."""
    return subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
                           "-C", clone_dir, *args], capture_output=True, text=True,
                          input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL,
                          encoding="utf-8", errors="replace", timeout=CLONE_GIT_TIMEOUT)


def _tag_refs(git_dir: str) -> Optional[Tuple[List[str], List[str]]]:
    """``(fetched, local)``: the clone's tags as ``refs/tags/<name>``, split
    by where git keeps them, or ``None`` when that cannot be read or the
    clone keeps its refs in reftable (no loose/packed split to read).

    ``git clone`` writes every tag it fetched into ``packed-refs`` and none
    as a loose file; ``git tag`` writes a loose one (claunch-cy8jk). So a
    tag only in ``packed-refs`` is read as fetched, a loose one as made in
    the clone -- or fetched later by ``git fetch``, which this cannot tell
    apart and keeps (errs to keep). A local tag that ``git pack-refs``/gc
    later packed reads as fetched. Reading these is a file read: no git
    write and no network."""
    # read from lstat, as every test of an entry here (no isdir: rule 1)
    if os.path.lexists(os.path.join(git_dir, "reftable")):
        return None
    base = os.path.join(git_dir, "refs", "tags")
    local: List[str] = []
    try:
        for root, _dirs, files in os.walk(base, followlinks=False):
            for f in files:
                rel = os.path.relpath(os.path.join(root, f), base).replace(os.sep, "/")
                local.append("refs/tags/" + rel)
    except OSError:
        return None
    packed: List[str] = []
    try:
        with open(os.path.join(git_dir, "packed-refs"), "r", encoding="utf-8",
                  errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) == 2 and not line.startswith(("#", "^")) \
                        and parts[1].startswith("refs/tags/"):
                    packed.append(parts[1])
    except FileNotFoundError:
        pass
    except OSError:
        return None
    mine = set(local)
    return sorted(t for t in packed if t not in mine), sorted(local)


def _unpushed(clone_dir: str) -> Tuple[str, str]:
    """``(UNPUSHED_CLONE, why)`` when the clone has commits that removing it
    would lose, ``(UNREADABLE_CLONE, why)`` when git cannot say, else
    ``("", "")``. Lost means reachable from any ref of the clone (``--all``:
    branches, ``HEAD``, a tag made here, ``refs/notes``, ``refs/original``,
    any other) and from no remote-tracking ref and no tag fetched with the
    clone (:func:`_tag_refs`) -- the fetched tags stand on the ``--not``
    side. A fetched tag is the remote's: a FetchContent clone of googletest
    has release tags on commits no branch of origin reaches, and nothing of
    them is lost (claunch-cy8jk; before, ``rev-list --all --not --remotes``
    counted them). The refs go to git on stdin (a clone may hold many tags;
    ``--not`` and ``--all`` on stdin need git 2.x, which this host has)."""
    tags = _tag_refs(os.path.join(clone_dir, ".git"))
    fetched, local = tags if tags is not None else ([], [])

    def ask(mine: List[str]):
        r = _clone_git(clone_dir, "rev-list", "--max-count=1", "--stdin",
                       stdin="\n".join([*mine, "--not", "--remotes", *fetched]) + "\n")
        if r.returncode != 0:
            return None, "git rev-list failed: " + (r.stderr or "").strip()[:200]
        return bool((r.stdout or "").strip()), ""

    hit, err = ask(["--all"])
    if hit is None:
        return UNREADABLE_CLONE, err
    if not hit:
        return "", ""
    # Which refs hold it, for the reason only: a tag made here, or another.
    if local:
        by_tag, _ = ask(local)
        if by_tag:
            shown = ", ".join(local[:3]) + (f" (+{len(local) - 3})" if len(local) > 3 else "")
            return UNPUSHED_CLONE, (f"a tag made here ({shown}) or another local ref reaches "
                                    "commits on no remote-tracking ref or fetched tag")
    return UNPUSHED_CLONE, ("has commits reachable from no remote-tracking ref or fetched tag"
                            if tags is not None else
                            "has commits reachable from no remote-tracking ref")


def clone_verdict(clone_dir: str, top, is_basetemp=None) -> Tuple[str, str]:
    """Whether the git clone at ``clone_dir`` -- a directory under ``top``
    whose ``.git`` is a directory -- goes with the tree, and if not, the
    code and why (claunch-t9ska.19).

    ``("", "")`` when it may go. **Anchored** (a remote outside the tree,
    :func:`_remote_is_outside`) goes by git whatever its path shape: it
    stays with modified or untracked files (:data:`CHANGES`), a stash
    (``stash``), a commit of its own reachable from no remote-tracking ref
    (``unpushed``, :func:`_unpushed`: a local branch, ``HEAD`` or a tag made
    here -- tags fetched with the clone do not count), or when git cannot
    answer (``unreadable``).
    **Unanchored** (no remote, or only remotes inside the tree) goes when it
    is below a pytest basetemp directory (:func:`_pytest_artifact`), and
    elsewhere only when it is empty -- no commit and no change; otherwise it
    stays as ``unanchored_clone``. A judgement that cannot be made keeps
    the clone."""
    top_written = _as_written(top)
    urls = _remote_urls(os.path.join(clone_dir, ".git"))
    if urls is None:
        return UNREADABLE_CLONE, "its .git/config cannot be read"
    if any(_remote_is_outside(u, clone_dir, top_written) for u in urls):
        try:
            st = _clone_git(clone_dir, "status", "--porcelain")
            if st.returncode != 0:
                return UNREADABLE_CLONE, "git status failed: " + (st.stderr or "").strip()[:200]
            if (st.stdout or "").strip():
                return CHANGES, "modified or untracked files"
            stash = _clone_git(clone_dir, "rev-parse", "--verify", "--quiet", "refs/stash")
            if stash.returncode == 0 and (stash.stdout or "").strip():
                return STASH, "has a stash"
            return _unpushed(clone_dir)
        except (OSError, subprocess.SubprocessError) as exc:
            return UNREADABLE_CLONE, f"git could not be run: {exc}"
    if _pytest_artifact(clone_dir, top_written, is_basetemp):
        return "", ""
    try:
        st = _clone_git(clone_dir, "status", "--porcelain")
        if st.returncode != 0:
            return UNANCHORED_CLONE, ("no remote outside the tree and git status failed: "
                                      + (st.stderr or "").strip()[:200])
        if (st.stdout or "").strip():
            return UNANCHORED_CLONE, "no remote outside the tree; has untracked or modified files"
        anyref = _clone_git(clone_dir, "rev-list", "--all", "--max-count=1")
        if anyref.returncode != 0:
            return UNANCHORED_CLONE, ("no remote outside the tree and git rev-list failed: "
                                      + (anyref.stderr or "").strip()[:200])
        if (anyref.stdout or "").strip():
            return UNANCHORED_CLONE, "no remote outside the tree; has commits"
        return "", ""
    except (OSError, subprocess.SubprocessError) as exc:
        return UNANCHORED_CLONE, f"no remote outside the tree; git could not be run: {exc}"


class _Walk:
    """One deletion pass over entries of a checkout: what it removed, which
    links it removed, what it could not.

    A directory below the top that is a linked worktree
    (:func:`linked_checkout`) is never entered: it goes to ``left`` and
    ``nested``, whatever depth a caller searched to before deleting (the
    last line of defence, claunch-t9ska.12). Its files and its git
    registration stay; :func:`remove` is the way to take it.

    A directory below the top whose ``.git`` is a directory is a nested git
    clone: :func:`clone_verdict` says whether it goes with the tree. A kept
    one is not entered; it goes to ``left`` and ``kept_clones`` with its
    files (claunch-t9ska.19)."""

    def __init__(self, boundary_real: str, remove_links: bool, top: str = "") -> None:
        self.boundary = boundary_real
        self.remove_links = remove_links
        self.top = _as_written(top) if top else ""
        self.links: List[str] = []
        self.left: List[str] = []
        self.nested: List[str] = []
        self.kept_clones: List[dict] = []
        self.held = False
        #: Whether a directory read as a pytest basetemp root when it was
        #: listed, before any of its entries were removed.
        self._basetemp_like: Dict[str, bool] = {}

    def _fail(self, path: str, exc: OSError) -> None:
        self.left.append(_plain(path))
        self.held = self.held or _held(exc)

    def _check_dir(self, directory: str) -> None:
        if not _within(_real(directory), self.boundary):
            raise _Outside(_plain(directory))

    def entry(self, path: str) -> None:
        """Delete ``path`` -- a link as itself, a file, or a real directory
        with everything under it -- never following a link."""
        self._check_dir(os.path.dirname(path))
        kind = links.classify(path)
        if kind == links.MISSING:
            return
        if kind in (links.DIR_LINK, links.FILE_LINK):
            if not self.remove_links:
                self.left.append(_plain(path))
                return
            try:
                links.remove_link(path)
                self.links.append(_plain(path))
            except OSError as exc:
                self._fail(path, exc)
            return
        if kind == links.FILE:
            self._unlink(path)
            return
        self._tree(path)

    def _unlink(self, path: str) -> None:
        try:
            os.unlink(path)
        except PermissionError:
            try:  # a read-only file (git object, packed file) on Windows
                os.chmod(path, stat.S_IWRITE)
                os.unlink(path)
            except OSError as exc:
                self._fail(path, exc)
        except OSError as exc:
            self._fail(path, exc)

    def _tree(self, top: str) -> None:
        """Post-order over a real directory: enter only ``dir`` entries."""
        stack: List[Tuple[str, bool]] = [(top, False)]
        while stack:
            directory, done = stack.pop()
            if done:
                try:
                    os.rmdir(directory)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    if not any(p.startswith(_plain(directory) + os.sep) for p in self.left):
                        self._fail(directory, exc)
                continue
            self._check_dir(directory)
            if linked_checkout(directory):
                self.left.append(_plain(directory))
                self.nested.append(_plain(directory))
                continue
            if self.top and links.classify(os.path.join(directory, ".git")) == links.DIR:
                code, why = clone_verdict(
                    _plain(directory), self.top,
                    lambda path: self._basetemp_like.get(
                        _as_written(path), _basetemp_root(path)))
                if code:
                    plain = _plain(directory)
                    self.left.append(plain)
                    self.kept_clones.append({"path": plain, "state": KEPT, "code": code,
                                             "reason": why, "kind": "clone"})
                    continue
            stack.append((directory, True))
            try:
                names = os.listdir(directory)
            except OSError as exc:
                self._fail(directory, exc)
                continue
            self._basetemp_like[_as_written(_plain(directory))] = _basetemp_entries(names)
            for name in names:
                path = os.path.join(directory, name)
                kind = links.classify(path)
                if kind == links.DIR:
                    stack.append((path, False))
                elif kind in (links.DIR_LINK, links.FILE_LINK):
                    if not self.remove_links:
                        self.left.append(_plain(path))
                        continue
                    try:
                        links.remove_link(path)
                        self.links.append(_plain(path))
                    except OSError as exc:
                        self._fail(path, exc)
                elif kind == links.FILE:
                    self._unlink(path)


def find_link(path: str) -> str:
    """The first link (any reparse point) under ``path``, not followed, else
    ``""``; judged by :func:`links.classify` alone."""
    stack = [_ext(path)]
    while stack:
        directory = stack.pop()
        for name in os.listdir(directory):
            entry = os.path.join(directory, name)
            kind = links.classify(entry)
            if kind in (links.DIR_LINK, links.FILE_LINK):
                return _plain(entry)
            if kind == links.DIR:
                stack.append(entry)
    return ""


def _admin(path: Path) -> Optional[Path]:
    return worktree_mod._admin_dir(path)


def owner_of(path: Path) -> str:
    """The session that owns the checkout at ``path``, ``""`` when no record
    names one."""
    owner = worktree_mod._read_record(path).get("owner")
    if isinstance(owner, str) and owner:
        return owner
    admin = _admin(path)
    if admin is None:
        return ""
    try:
        data = json.loads((admin / SCOPE_OWNER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    got = data.get("session") if isinstance(data, dict) else None
    return got if isinstance(got, str) else ""


def _status(path: Path) -> Tuple[Optional[List[str]], List[str], str]:
    """``(tracked changes, ?? paths, error)`` of the checkout at ``path``."""
    # --no-optional-locks: a read of the changes must not rewrite the index
    # (s1433 msg-10920cd821ca); the deletion judge asks this before deleting.
    done = worktree_mod._git(["--no-optional-locks", "-c", "core.longpaths=true", "status",
                              "--porcelain=v1", "-z", "--untracked-files=all"],
                             cwd=str(path))
    if done.returncode != 0:
        return None, [], (done.stderr or done.stdout or "git status failed").strip()
    tracked: List[str] = []
    untracked: List[str] = []
    tokens = (done.stdout or "").split("\0")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if len(tok) < 4:
            continue
        code, rel = tok[:2], tok[3:]
        if code == "??":
            untracked.append(rel)
            continue
        tracked.append(rel)
        if code[0] in "RC":
            i += 1  # the rename's source path follows
    return tracked, untracked, ""


def _matches(path: Path, rel: str, item: dict) -> bool:
    """Whether the ``??`` file ``rel`` is still what the snapshot recorded."""
    full = _ext(str(path / rel))
    if item.get("via_link") or item.get("link"):
        return links.classify(full) != links.MISSING
    try:
        st = os.lstat(full)
    except OSError:
        return False
    if "size" in item and st.st_size != item["size"]:
        return False
    if "sha1" in item:
        h = hashlib.sha1()
        try:
            with open(full, "rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    h.update(block)
        except OSError:
            return False
        return h.hexdigest() == item["sha1"]
    return st.st_mtime_ns == item.get("mtime_ns")


def unsaved(path: Path) -> Tuple[List[str], List[str], str]:
    """What removing the checkout would lose (I11): ``(modified tracked
    files, ?? files not as the creation snapshot holds them, error)``."""
    tracked, untracked, error = _status(path)
    if tracked is None:
        return [], [], error
    snap: Dict[str, dict] = {}
    for item in worktree_mod.read_snapshot(path).get("entries") or []:
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            snap[item["path"]] = item
    changed = [rel for rel in untracked if rel not in snap or not _matches(path, rel, snap[rel])]
    return tracked, changed, ""


#: Written to the checkout's git admin directory before the first file is
#: deleted; :func:`_unregister` takes it with the admin directory.
REMOVING = "claunch-removing.json"


def _removing(path: Path) -> Optional[dict]:
    admin = _admin(path)
    if admin is None:
        return None
    try:
        data = json.loads((admin / REMOVING).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _mark_removing(path: Path, session: str, force: bool) -> None:
    """Record the first attempt: when, by whom, whether forced. Written only
    once the checks passed (I11, or ``force``) and just before the first
    file is deleted, so a checkout kept for its changes never carries one."""
    admin = _admin(path)
    if admin is None:
        return
    try:
        (admin / REMOVING).write_text(json.dumps({
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "session": session, "force": force}), encoding="utf-8")
    except OSError:
        pass


def _answer(root: Path, path: Path, state: str, reason: str = "", *, left=(), link_paths=(),
            dry_run: bool = False, owner: str = "", code: str = "",
            judged_by: str = "") -> dict:
    left = list(left)
    return {"path": str(path), "root": str(root), "state": state, "reason": reason,
            "code": code or state,
            "left": left[:LEFT_SHOWN], "left_count": len(left), "links": list(link_paths),
            "owner": owner, "dry_run": dry_run, "judged_by": judged_by}


def _as_written(path) -> str:
    """``path`` for a comparison that resolves no link: absolute, normalised,
    case-folded where the file system folds case."""
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def _under(path, base) -> bool:
    child, parent = _as_written(path), _as_written(base)
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def _registered_as_written(root: Path, path: Path) -> bool:
    """Whether git lists ``path`` as a worktree of ``root``, compared as
    written: a path reached through a junction is not the one git recorded
    (git records the resolved path) and does not match."""
    done = worktree_mod._git(["worktree", "list", "--porcelain"], cwd=str(root))
    if done.returncode != 0:
        return False
    want = _as_written(path)
    return any(_as_written(line[len("worktree "):].strip()) == want
               for line in (done.stdout or "").splitlines() if line.startswith("worktree "))


def _boundary(root: Path, main: Optional[Path], path: Path, record: dict) -> Tuple[str, str]:
    """``(judged_by, refusal)`` for a checkout with a creation record
    (claunch-t9ska.12, DESIGN option 2 + DECISION iii): inside the worktrees
    root (or a legacy base) -> ``record``; at the path its record names as
    the one a person or the planner chose -> ``named_path``; else a refusal
    saying why and what to do. Compared as written: no link resolved."""
    repo = main or root
    bases = [worktree_mod.worktrees_dir(repo), *worktree_mod.legacy_bases(repo)]
    if any(_under(path, base) for base in bases):
        return BY_RECORD, ""
    named = record.get("path_named")
    if record.get("named_path") and isinstance(named, str) and named \
            and _as_written(named) == _as_written(path):
        return BY_NAMED_PATH, ""
    return BY_RECORD, (
        f"claunch made this checkout (it has a creation record) but it is not under the "
        f"worktrees root {bases[0]}"
        + (f" or {', '.join(str(b) for b in bases[1:])}" if bases[1:] else "")
        + ": if CLAUNCH_WORKTREE_DIR changed after it was made, set it back; check the path "
        "git worktree list records for it; a path through a link or junction is refused -- "
        "name the checkout by the path git lists")


def _session() -> str:
    """The calling session: the request's in the daemon, the process's in a
    shell (claunch-th97i)."""
    from . import request_context

    return request_context.session()


def remove(root, path, *, session: Optional[str] = None, explicit: bool = False,
           force: bool = False, dry_run: bool = False, owner_hint: str = "") -> dict:
    """Remove the checkout ``path`` of the repository ``root`` (the branch
    stays). See the module docstring for what is kept and why.

    ``session`` defaults to ``CLAUNCH_SESSION``. ``explicit``: a person or a
    command named this checkout (not a sweep). ``force``: lose modified and
    ``??`` files too (the Worktrees page's "discard" -- a person's choice);
    a link is still never followed, and the answer's ``discarded`` lists what
    was lost. ``dry_run``: decide, delete nothing. ``owner_hint``: the owner
    the caller's own record names, used when the checkout carries none (a
    temporary checkout milestone.py made beside an ``<name>.owner.json``)."""
    root = Path(os.path.abspath(str(root)))
    path = Path(os.path.abspath(str(path)))
    me = _session() if session is None else session

    def kept(reason: str, code: str, **kw) -> dict:
        return _answer(root, path, KEPT, reason, dry_run=dry_run, code=code, **kw)

    main = worktree_mod.repo_root(str(root)) if links.classify(str(root)) == links.DIR else None
    for guarded in (root, main):
        if guarded is not None and _within(_real(str(guarded)), _real(str(path))):
            return kept(f"{guarded} is that checkout or inside it (the repository's main "
                        "checkout or the caller's own)", GUARDED)
    from . import request_context

    here = os.getcwd()  # mcp-env: process-global the directory this process stands in
    for cwd in (here, request_context.cwd()):
        if cwd and _within(_real(cwd), _real(str(path))):
            return kept(f"{cwd} (this process or its caller) is inside that checkout",
                        GUARDED)
    if not os.path.lexists(_ext(str(path))):
        gone = "" if dry_run else _unregister(root, path)
        return _answer(root, path, REMOVED, "the directory was already gone; "
                       + (gone or "git's record of it is removed"), dry_run=dry_run)
    # A record milestone wrote when it reused a checkout made before records
    # existed (``adopted``, milestone._claim_scope) is not one worktree.create
    # wrote: the checkout is judged as one without a record.
    record = worktree_mod._read_record(path)
    if record.get("adopted"):
        record = {}
    if record:
        if not worktree_mod._registered(root, path):
            return kept(f"not a worktree of {root} (not in git worktree list)", NOT_WORKTREE)
    elif not _registered_as_written(root, path):
        return kept(f"not a worktree of {root} as written (git worktree list does not name "
                    "this path; a path through a link is not the one git records)",
                    NOT_WORKTREE, judged_by=BY_REGISTRATION)
    if links.classify(_ext(str(path))) != links.DIR:
        return kept("the checkout path is itself a link or not a directory", GUARDED)
    if record:
        judged, refusal = _boundary(root, main, path, record)
        if refusal:
            return kept(refusal, OUTSIDE_ROOT, judged_by=judged)
    else:
        judged = BY_REGISTRATION
    note = "" if record else "no creation record: judged by its git registration"

    def kept(reason: str, code: str, **kw) -> dict:  # noqa: F811 -- judged_by from here on
        kw.setdefault("judged_by", judged)
        return _answer(root, path, KEPT, reason, dry_run=dry_run, code=code, **kw)

    owner = owner_of(path) or owner_hint
    if not explicit:
        if not owner:
            return kept("owner unknown: no owner record", OWNER, owner=owner)
        if owner != me:
            return kept(f"owned by {owner}, not {me or '?'}", OWNER, owner=owner)
    elif owner and me and owner != me:
        return kept(f"owned by {owner}; this session is {me}", OWNER, owner=owner)
    # A removal that began and left files (partial) has deleted tracked
    # files and perhaps the .gitignore: its changes were judged before the
    # first attempt, and judging them again would keep it for ever.
    # Only the change check is skipped: ownership above, and the link test,
    # link removal and boundary check of the walk below, run again as ever.
    first = _removing(path)
    resumed = first is not None
    tracked, changed, error = ([], [], "") if resumed else unsaved(path)
    discarded = {"tracked": tracked, "untracked": changed} if force else None
    if error and not force:
        return kept(f"cannot read its changes: {error}", CHANGES, owner=owner)
    if not force:
        if tracked or changed:
            first = (tracked or changed)[0]
            return kept(f"{len(tracked)} modified tracked file(s) and {len(changed)} untracked "
                        f"file(s) not in the creation snapshot would be lost (first: {first})",
                        CHANGES, owner=owner)
    if not REMOVE_LINKS:
        try:
            link = find_link(str(path))
        except OSError as exc:
            return kept(f"cannot scan for links: {exc}", LINK, owner=owner)
        if link:
            return kept(f"holds a link or junction: {link}", LINK, owner=owner)
    def done(answer: dict) -> dict:
        if discarded is not None:
            answer["discarded"] = discarded
        if first is not None:
            answer["resumed"] = first  # the first attempt: at, session, force
        return answer

    if dry_run:
        return done(_answer(root, path, REMOVED, note, dry_run=True, owner=owner,
                            judged_by=judged))
    if not resumed:
        _mark_removing(path, me, force)
    left, link_paths, outside = _delete_checkout(path)
    if outside:
        return done(kept(f"stopped: {outside} resolves outside the checkout", OUTSIDE, left=left,
                         link_paths=link_paths, owner=owner))
    if left:
        return done(_answer(root, path, PARTIAL, f"{len(left)} path(s) could not be removed "
                            f"(first: {left[0]}); the checkout stays registered, run remove "
                            "again", left=left, link_paths=link_paths, owner=owner,
                            judged_by=judged))
    gone = _unregister(root, path)
    return done(_answer(root, path, REMOVED, "; ".join(x for x in (gone, note) if x),
                        left=left, link_paths=link_paths, owner=owner, judged_by=judged))


def _unregister(root, path) -> str:
    """Remove the git registration of the checkout ``path``, whose directory
    is gone: its own entry under ``<common dir>/worktrees/`` -- the one whose
    ``gitdir`` file names ``<path>/.git`` -- through :func:`delete_directory`
    (a plain directory; a link in it goes as itself). Never ``git worktree
    prune``, which takes every entry whose directory is not visible now.
    Answers ``""`` or what was left registered and why."""
    done = worktree_mod._git(["rev-parse", "--path-format=absolute", "--git-common-dir"],
                             cwd=str(root))
    common = (done.stdout or "").strip() if done.returncode == 0 else ""
    admin = Path(common) / "worktrees" if common else None
    if admin is None or links.classify(str(admin)) != links.DIR:
        return "git's record of it is left: no worktrees admin directory found"
    for entry in sorted(admin.iterdir()):
        if links.classify(str(entry)) != links.DIR:
            continue
        try:
            named = (entry / "gitdir").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        named_path = Path(named) if os.path.isabs(named) else entry / named
        # As written, no link resolved (claunch-t9ska.12, s1433 Q1): an
        # entry that names the same place through a junction is another
        # registration and stays.
        if _as_written(named_path.parent) != _as_written(path):
            continue
        result = delete_directory(entry)
        if result["removed"]:
            return ""
        return f"git's record of it is left at {entry}: {result['reason']}"
    return "git's record of it is left: no admin entry names it"


def _delete_checkout(path: Path) -> Tuple[List[str], List[str], str]:
    """Delete everything in the checkout, its ``.git`` file last and only when
    the rest is gone, then the checkout directory: ``(left, links, outside)``.
    A walk that met a held file runs once more after :data:`RETRY_SECONDS`."""
    top = _ext(str(path))
    boundary = _real(top)
    dotgit = os.path.join(top, ".git")
    walk = _Walk(boundary, REMOVE_LINKS, _plain(top))
    removed_links: List[str] = []
    for attempt in (0, 1):
        walk = _Walk(boundary, REMOVE_LINKS, _plain(top))
        try:
            for name in os.listdir(top):
                if name != ".git":
                    walk.entry(os.path.join(top, name))
        except _Outside as exc:
            return walk.left, removed_links + walk.links, str(exc)
        except OSError as exc:
            walk._fail(top, exc)
        removed_links += walk.links
        if not walk.left or not walk.held or attempt:
            break
        time.sleep(RETRY_SECONDS)
    if walk.left:
        return walk.left, removed_links, ""
    if links.classify(dotgit) == links.FILE:
        walk._unlink(dotgit)
    try:
        os.rmdir(top)
    except FileNotFoundError:
        pass
    except OSError as exc:
        walk._fail(top, exc)
    return walk.left, removed_links, ""


def delete_entries(checkout, rels: List[str]) -> dict:
    """Delete the entries ``rels`` (relative paths) of ``checkout`` -- a
    ``temp`` checkout's ``??`` cleanup -- the way :func:`remove` deletes:
    a link as itself, never followed, inside the checkout only. An entry
    below a link is skipped (writing or deleting there reaches the target).
    Answers ``{"removed", "skipped", "left", "links"}``."""
    top = _ext(str(checkout))
    walk = _Walk(_real(top), REMOVE_LINKS, _plain(top))
    removed: List[str] = []
    skipped: List[str] = []
    for rel in rels:
        parent = str(Path(rel).parent)
        if Path(rel).is_absolute() or ".." in Path(rel).parts:
            skipped.append(rel)
            continue
        if parent not in ("", ".") and links.link_on_path(Path(top), parent) is not None:
            skipped.append(rel)
            continue
        before = len(walk.left)
        try:
            # git lists with "/"; a \\?\ path takes no "/" separator
            walk.entry(os.path.join(top, str(Path(rel))))
        except _Outside:
            skipped.append(rel)
            continue
        if len(walk.left) == before:
            removed.append(rel)
    return {"removed": removed, "skipped": skipped, "left": walk.left, "links": walk.links}


def delete_directory(path) -> dict:
    """Delete a directory that is no checkout (a leftover git no longer
    lists) the way :func:`remove` deletes: links as themselves, nothing
    outside ``path``. Refuses a link at ``path`` itself and a directory that
    still holds a ``.git`` (another repository's checkout); a linked
    worktree below it is left whole (:class:`_Walk`, ``nested``). Answers
    ``{"removed": bool, "left", "links", "nested", "kept_clones", "reason"}``;
    a nested git clone with work the tree may not take is left whole
    (:func:`clone_verdict`, ``kept_clones``)."""
    top = _ext(str(path))
    kind = links.classify(top)
    if kind == links.MISSING:
        return {"removed": True, "left": [], "links": [], "nested": [], "kept_clones": [],
                "reason": ""}
    if kind != links.DIR:
        return {"removed": False, "left": [_plain(top)], "links": [], "nested": [],
                "kept_clones": [], "reason": "the path is a link or not a directory"}
    if links.classify(os.path.join(top, ".git")) != links.MISSING:
        return {"removed": False, "left": [_plain(top)], "links": [], "nested": [],
                "kept_clones": [], "reason": "it holds a .git: a checkout, not a leftover"}
    walk = _Walk(_real(top), REMOVE_LINKS, _plain(top))
    try:
        walk._tree(top)  # the top itself is the boundary; entry() checks its parent
    except _Outside as exc:
        return {"removed": False, "left": walk.left, "links": walk.links,
                "nested": walk.nested, "kept_clones": walk.kept_clones,
                "reason": f"stopped: {exc} resolves outside the directory"}
    reasons = []
    if walk.nested:
        reasons.append(f"holds {len(walk.nested)} linked worktree(s), left with their files "
                       f"and registration (first: {walk.nested[0]}); remove them as worktrees first")
    if walk.kept_clones:
        first = walk.kept_clones[0]
        reasons.append(f"holds {len(walk.kept_clones)} git clone(s) kept with the work in "
                       f"them (first: {first['path']}: {first['code']})")
    if not reasons:
        reasons.append("" if not walk.left else f"{len(walk.left)} path(s) left")
    return {"removed": not walk.left, "left": walk.left, "links": walk.links,
            "nested": walk.nested, "kept_clones": walk.kept_clones, "reason": "; ".join(reasons)}


#: Seconds a temporary checkout of an ended process is left before
#: :func:`reap_temp` takes it: a pid that has just ended may belong to a run
#: whose caller still reads the checkout's results (milestone's STALE_SLACK).
TEMP_STALE_SECONDS = 600

#: A temporary checkout's owner record beside it, as milestone.py wrote it
#: before ``worktree.create`` recorded temporary checkouts (claunch-5psuz):
#: ``<path>.owner.json`` with pid, host, session, started. Read by
#: :func:`reap_temp` for a checkout without a creation record.
LEGACY_OWNER_SUFFIX = ".owner.json"


def _temp_record(path: Path) -> Tuple[Optional[dict], str]:
    """``(record, legacy file)`` of a temporary checkout: the creation
    record when it says ``purpose: temp``, else a legacy ``<path>.owner.json``
    (its path second, to delete with the checkout); ``(None, "")`` for any
    other checkout."""
    record = worktree_mod._read_record(path)
    if record:
        return (record if record.get("purpose") == worktree_mod.PURPOSE_TEMP else None), ""
    legacy = str(path) + LEGACY_OWNER_SUFFIX
    try:
        data = json.loads(Path(legacy).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, ""
    return (data if isinstance(data, dict) else None), legacy


def _ended(record: dict, now: float) -> bool:
    """The process the record names ran on this host, has ended, and started
    long enough ago; anything that cannot be told is not ended."""
    import socket

    from .daemon_client import process_alive

    if record.get("host") != socket.gethostname():
        return False
    try:
        pid, started = int(record.get("pid")), float(record.get("started"))
    except (TypeError, ValueError):
        return False
    return now - started >= TEMP_STALE_SECONDS and process_alive(pid) is False


def reap_temp(root, *, now: Optional[float] = None) -> List[str]:
    """Remove the temporary checkouts of ``root`` whose process has ended
    (I12; replaces milestone's ``_clean_stale``): every registered worktree,
    wherever it is, whose creation record (or legacy ``.owner.json``) says
    temp and names a process of this host that is gone. Removal is
    :func:`remove` with ``force`` (a temporary checkout of an ended run does
    not stay), as the dead process's session; a link inside is removed as
    itself, and a path that is itself a link is not followed. Answers the
    paths removed."""
    root = Path(os.path.abspath(str(root)))
    now = time.time() if now is None else now
    done = worktree_mod._git(["worktree", "list", "--porcelain"], cwd=str(root))
    if done.returncode != 0:
        return []
    paths = [Path(line[len("worktree "):].strip()) for line in (done.stdout or "").splitlines()
             if line.startswith("worktree ")]
    reaped: List[str] = []
    for path in paths[1:]:  # the first is the main checkout
        record, legacy = _temp_record(path)
        if record is None or not _ended(record, now):
            continue
        who = str(record.get("owner") or record.get("session") or "") or \
            f"pid:{record.get('pid')}@{record.get('host')}"
        answer = remove(root, path, session=who, owner_hint=who, force=True)
        if answer["state"] != REMOVED:
            continue
        if legacy:
            try:
                os.remove(legacy)
            except OSError:
                pass
        reaped.append(str(path))
    return reaped
