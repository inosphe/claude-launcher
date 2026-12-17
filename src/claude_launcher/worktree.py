"""Git worktrees for a launch: ask once, branch off, start the agent there.

``claunch run`` and ``claunch new-session`` both put an agent in a directory,
and that directory is usually the repository the human is standing in. Two
agents standing in the *same* checkout is the failure this module exists to
prevent: they edit each other's files mid-edit, one's build races the other's,
and a branch switch by either one silently rewrites what the other is looking
at.

A git worktree is the cheap fix -- a second checkout of the same repository on
its own branch, sharing one object store. So both commands offer one at the
moment the agent is created, which is the only moment the answer is free: once
an agent has read files and started editing, moving it costs the session.

**The offer is a question, and only a human is ever asked it.** Most runs are
one person's own agent in their own checkout, and silently relocating that
would be a worse surprise than the race it prevents. So the question is put to
an interactive terminal with a person behind it, and to nobody else --
``--worktree[=NAME]`` and ``--no-worktree`` answer ahead of time for everyone
who already knows, including every caller that cannot be asked. See
:func:`interactive` for who counts as a person.

Worktrees live under ``<repo>/.claude/worktrees/<name>`` -- beside the ones
Claude Code makes itself, so one ``git worktree list`` shows every checkout an
agent is working in, whoever created it.

One thing does not come along with the checkout, and :func:`inherit_mcp_approval`
carries it: which ``.mcp.json`` servers the person has approved. See that
function for why the omission stops an agent dead.

**A repository may make its own checkouts.** ``git worktree add`` checks out
tracked files and nothing else, which for an Unreal project means a checkout
with no ``Intermediate/``, ``DerivedDataCache/`` or ``Binaries/`` -- hours of
rebuild before the agent can compile anything. ``.claunch/worktree.yaml`` can
name a command that creates the checkout instead (a copy-on-write clone on a
ReFS volume, say); see :func:`load_create_hook`. Whether a new checkout will
be such a clone is decided *before* it is made and shown to whoever is about
to make one (:func:`creation_mode`), and recorded on the checkout afterwards
(:func:`created_mode`), because "is this a full copy of my 200 GB tree or a
bare checkout" is not something to find out from the disk meter.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple, Union

from . import herdr, worktree_clone
from claude_launcher import request_context

#: Where worktrees are created, relative to the repository root. The same path
#: Claude Code's own worktree tool uses, so both kinds list together.
WORKTREES_SUBDIR = Path(".claude") / "worktrees"

#: Absolute (or repo-relative) override for that directory.
WORKTREE_DIR_ENV = "CLAUNCH_WORKTREE_DIR"

#: Set by the daemon in every managed session: an agent is at the keyboard,
#: not a person, even though the PTY looks exactly like a terminal.
SESSION_ENV = "CLAUNCH_SESSION"

#: What a name may contain. Slashes are allowed because ``feature/x`` is an
#: ordinary branch name and git nests the directory happily; the rest is
#: narrowed to what is safe in a path and quote-free in a shell.
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")

#: The spawn ``worktree`` field's two reserved words (claunch-ouvjx, user
#: decision th-14411f): ``auto`` is "a new checkout of its own, named
#: ``<parent>-<child>-<stamp>``" and ``none`` is "no checkout of its own, it
#: runs in its parent's directory". Any other string names a worktree.
SPAWN_AUTO = "auto"
SPAWN_NONE = "none"

#: Words no worktree may be named, in any case. ``auto``/``none`` because
#: they mean something else in the spawn field; ``true``/``false`` because a
#: boolean that travelled as a string (``worktree: "true"``) used to cut a
#: worktree called ``true`` that every later child re-entered.
RESERVED_NAMES = frozenset({SPAWN_AUTO, SPAWN_NONE, "true", "false"})

#: The sentence every refused spawn ``worktree`` value ends with.
SPAWN_HINT = (
    "use 'auto' for a new checkout of its own, 'none' for the parent's "
    "directory, or a worktree name"
)

#: A ``--worktree`` answer: a name, ``""`` for "yes, name it for me",
#: :data:`NEVER` for ``--no-worktree``, :data:`ASK` for "nobody said".
#: Spelled as a type because three commands hand it around.
Choice = Optional[Union[str, bool]]

#: Nobody said. The only value that can lead to a question.
ASK: Choice = None

#: What ``--no-worktree`` resolves to.
NEVER: Choice = False


#: Claude Code's per-directory settings file, relative to a checkout's root.
#: Its ``enabledMcpjsonServers`` is where the answer to "New MCP server found
#: in this project" is recorded -- see :func:`inherit_mcp_approval`.
LOCAL_SETTINGS = Path(".claude") / "settings.local.json"

#: The one key a new worktree inherits from the checkout it was cut from.
MCP_APPROVAL_KEY = "enabledMcpjsonServers"

#: A repository's own worktree settings, relative to its root.
CREATE_CONFIG = Path(".claunch") / "worktree.yaml"

#: Written into a checkout's git admin directory (``<common>/worktrees/<id>``)
#: by :func:`create`: how the checkout was made. There and not in the tree,
#: so it is never an untracked file and goes away with ``git worktree prune``.
CREATE_RECORD = "claunch-create.json"

#: Seconds a create hook may run when the config does not say. A block clone
#: of a large Unreal tree takes about a minute; a hook that falls back to a
#: full copy can take far longer, and is still better finished than killed.
DEFAULT_CREATE_TIMEOUT = 1800.0

#: How much of a create hook's warnings a session opening carries: at most
#: this many lines, each cut to this many characters. A hook that reports a
#: compiler's output one warning per line would otherwise fill the opening.
HOOK_WARNINGS_SHOWN = 20
HOOK_WARNING_CHARS = 300

#: Filesystems on which a Windows block clone (FSCTL_DUPLICATE_EXTENTS_TO_FILE)
#: is possible. NTFS is not one of them: a "copy-on-write" hook run there copies
#: every byte.
BLOCK_CLONE_FILESYSTEMS = frozenset({"ReFS"})

#: How a new checkout will be made, as :func:`creation_mode` reports it.
MODE_GIT = "git"                    # git worktree add: tracked files only
MODE_HOOK = "hook"                  # the repository's own command
MODE_COW = "cow"                    # block-cloned on ReFS (clone: or a cow hook)
MODE_FULL_COPY = "full_copy"        # clone: with allow_full_copy, no block cloning
MODE_COW_UNAVAILABLE = "cow-unavailable"  # declared cow, but cannot clone here
MODE_INVALID = "invalid"            # the config is broken; creating fails

#: What a checkout is for (``create(purpose=...)``). The purpose picks the
#: short subdirectory of the worktrees root a default path goes in, and which
#: ``post_steps`` run. ``session`` keeps the flat ``<root>/<name>`` layout every
#: existing checkout has, so they are still found and reused.
PURPOSE_SESSION = "session"
PURPOSE_SCOPE = "scope"
PURPOSE_INTEGRATION = "integration"
PURPOSE_TEMP = "temp"
#: A milestone worker's fixed checkout ``sc/w-<worker>``, reused for every
#: scope that worker takes (claunch-xneb1.1). ``milestone.scope_checkout``
#: makes it with purpose ``scope`` -- so the create hook and the post steps
#: that name ``scope`` run for it as for any scope checkout -- and then
#: records it as ``worker``.
PURPOSE_WORKER = "worker"
PURPOSES = (PURPOSE_SESSION, PURPOSE_SCOPE, PURPOSE_INTEGRATION, PURPOSE_TEMP, PURPOSE_WORKER)
PURPOSE_DIRS = {PURPOSE_SCOPE: "sc", PURPOSE_INTEGRATION: "in", PURPOSE_TEMP: "t",
                PURPOSE_WORKER: "sc"}

#: The purposes a post step runs for when it names none: every one but
#: ``temp``, whose checkouts are throwaway verification trees.
DEFAULT_STEP_PURPOSES = (PURPOSE_SESSION, PURPOSE_SCOPE, PURPOSE_INTEGRATION, PURPOSE_WORKER)

#: ue-setup's spec file, read (with a warning) when ``.claunch/worktree.yaml``
#: declares neither ``clone:`` nor ``create:``.
LEGACY_SPEC = Path(".cow-worktree-spec.yaml")

#: Beside :data:`CREATE_RECORD`: the ``??`` files of a new checkout once its
#: post steps ran, with what to compare them by (:func:`_snapshot`).
CREATE_SNAPSHOT = "claunch-snapshot.json"

#: Files larger than this are snapshotted by size and mtime only, no sha1.
SNAPSHOT_HASH_LIMIT = 64 * 1024 * 1024

#: A snapshot that takes longer than this many seconds says so in warnings.
SNAPSHOT_SLOW_SECONDS = 30.0

#: In ``<CLAUNCH_WORKTREE_DIR>/<repo name>/``: which repository owns that
#: directory, so two clones with one name do not share it (:func:`worktree_root`).
REPO_MARK = ".claunch-repo"

#: The longest path (characters) a checkout's files may have; ``None`` where
#: no limit is checked. Windows MAX_PATH is 260 including the terminator, and
#: build tools (UBT, MSVC) are held to it whatever ``core.longpaths`` says.
PATH_LIMIT: Optional[int] = 259 if os.name == "nt" else None


class WorktreeError(Exception):
    """Raised when a worktree was asked for and could not be made."""


@dataclass(frozen=True)
class Worktree:
    """A checkout a launch was moved into."""

    path: Path
    name: str
    branch: str
    #: False when an existing worktree of that name was reused.
    created: bool
    #: The branch it was rebased onto on the way in, if it was asked for.
    #: Only ever set for a *reused* checkout: a fresh one is cut from the
    #: base and has nothing to catch up on.
    rebased: str = ""
    #: What a *new* checkout was asked to branch from (``branch_from``), as
    #: the caller named it -- a branch, a commit, or another worktree. Only
    #: ever set for a fresh checkout, so it and ``rebased`` never both hold.
    branched_from: str = ""
    #: How a *fresh* checkout was made (one of the ``MODE_*`` values); for a
    #: reused one, what its creation record says, or ``""`` when it has none.
    create_mode: str = ""
    #: Where a *newly cut* branch was started -- the ``start`` git was given.
    #: Empty when the checkout was reused or the branch already existed: the
    #: start was ignored then, so it is not a fact about this tree
    #: (claunch-lf9ks.1.1). ``spawn.make_worktree`` reads it to record a base
    #: only where one was actually applied.
    cut_from: str = ""


@dataclass(frozen=True)
class CreateHook:
    """A repository's own command for making a checkout (``create:``)."""

    #: argv, run with the repository root as the working directory.
    command: List[str] = field(default_factory=list)
    timeout: float = DEFAULT_CREATE_TIMEOUT
    #: The repository says the command block-clones. Only a claim: whether the
    #: volume can honour it is :func:`creation_mode`'s question.
    cow: bool = False


# --------------------------------------------------------------------------- #
# git
# --------------------------------------------------------------------------- #
#: Seconds a *read-only* git (branch, root, listing) may take before it is
#: given up on. Generous for the answer — these are local, index-only reads
#: that finish in milliseconds — and finite for the case that matters: a git
#: that wedges (a lock held by something else, a checkout on a filesystem
#: that stopped answering) must not become a caller that wedges with it.
_READ_TIMEOUT = 10.0


def _git(
    args: List[str], *, cwd: str, timeout: Optional[float] = None
) -> subprocess.CompletedProcess:
    """Run git in ``cwd`` and hand back the finished process.

    ``timeout`` bounds the wait for callers that are only *reading* — a
    reading that never returns is worse than one that fails, because the
    caller has nothing to fall back on and nowhere to give up. A git that
    outstays it is killed and reported as a failure (returncode 1, the
    message on stderr), which is the same shape every caller here already
    handles for a git that simply said no. Left as ``None`` for the callers
    that change something: cutting a worktree or rebasing one is allowed to
    take as long as it takes, and killing it half-done would leave the
    checkout in a state nobody asked for.
    """
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            ["git", *args],
            1,
            "",
            f"git {' '.join(args)} did not finish within {timeout}s",
        )
    except FileNotFoundError as exc:
        raise WorktreeError(
            "could not find 'git' on PATH, and a worktree needs it"
        ) from exc
    except OSError as exc:
        raise WorktreeError(f"could not run git: {exc}") from exc


def repo_root(cwd: str) -> Optional[Path]:
    """Root of the repository containing ``cwd``, or ``None`` if there is none.

    Resolved through the *common* git dir, so launching from inside an
    existing worktree puts the new one beside its siblings rather than nesting
    it inside the checkout an agent is already editing.
    """
    if not cwd or not os.path.isdir(cwd):
        return None
    done = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd)
    if done.returncode != 0:
        return None
    common = (done.stdout or "").strip()
    if not common:
        return None
    git_dir = Path(common)
    if git_dir.name != ".git":
        # A bare repository has no checkout to branch from.
        return None
    return git_dir.parent


#: cwd -> its :func:`repo_root`, for the read-only display question
#: :func:`cuts_new_branch` answers. The spawn-requests list asks it for every
#: card on every poll, and each answer was a git process (claunch-0ephi.26).
#: A hit is trusted while ``cwd`` is a directory and the root still has its
#: ``.git``; a ``None`` is never kept, so a directory that becomes a
#: repository is read again.
_KNOWN_ROOTS: dict = {}
_KNOWN_ROOTS_MAX = 256


def _known_repo_root(cwd: str) -> Optional[Path]:
    if not cwd or not os.path.isdir(cwd):
        return None
    hit = _KNOWN_ROOTS.get(cwd)
    if hit is not None and (hit / ".git").is_dir():
        return hit
    root = repo_root(cwd)
    if root is not None:
        if len(_KNOWN_ROOTS) >= _KNOWN_ROOTS_MAX:
            _KNOWN_ROOTS.clear()
        _KNOWN_ROOTS[cwd] = root
    return root


def _branch_exists(root: Path, name: str) -> bool:
    return _git(
        ["show-ref", "--verify", "--quiet", f"refs/heads/{name}"], cwd=str(root)
    ).returncode == 0


def _same_path(a: Path, b: Path) -> bool:
    def key(p: Path) -> str:
        try:
            p = p.resolve()
        except OSError:
            p = Path(os.path.abspath(str(p)))
        return os.path.normcase(str(p))

    return key(a) == key(b)


def _registered(root: Path, path: Path) -> bool:
    """Whether ``path`` is already a worktree of this repository."""
    done = _git(["worktree", "list", "--porcelain"], cwd=str(root))
    if done.returncode != 0:
        return False
    for line in (done.stdout or "").splitlines():
        if line.startswith("worktree ") and _same_path(
            Path(line[len("worktree "):].strip()), path
        ):
            return True
    return False


def pane_label(identity: str, cwd: str, role: str = "") -> str:
    """What a launch is called on a pane: who (as which role), on which
    branch, in which directory.

    Read from the directory the launch actually lands in rather than from a
    worktree that was just made, so the three facts are the same three
    whether the checkout was cut a moment ago, entered from an earlier run,
    or never a worktree at all. The path is what separates two checkouts of
    one branch, which is the case a fleet runs into first. The role is the
    session's own (``SessionDef.role``); a launch without one labels exactly
    as before.
    """
    branch = current_branch(Path(cwd)) if cwd and os.path.isdir(cwd) else ""
    return herdr.launch_label(identity, branch, cwd, role)


#: How far up from a directory to look for the checkout it stands in. A
#: session's directory is normally at most a few levels inside its checkout;
#: the cap only stops a walk that leaves the filesystem (``/`` is its own
#: parent, which ends the loop anyway) from being unbounded in a symlink farm.
_GIT_DIR_DEPTH = 64


def _head_path(cwd: Path) -> Optional[Path]:
    """The ``HEAD`` file of the checkout ``cwd`` stands in, or None.

    A checkout's ``.git`` is a directory that holds ``HEAD``; a linked
    worktree's ``.git`` is a file whose one line says ``gitdir: <path>``, and
    the HEAD lives in that directory (``.git/worktrees/<name>/HEAD``). The
    search walks up from ``cwd`` because a session's directory can be any
    depth inside its checkout. A bare repository is its own git directory and
    keeps ``HEAD`` beside ``objects``.
    """
    try:
        # ``realpath``, not ``abspath``: git resolves the physical path before
        # it looks for a repository, so a session standing in a symlink to a
        # subdirectory answers with the target's branch. Reading the link's
        # own parent instead would answer with whatever repository that is,
        # or with none -- a different repository's branch is the worse half.
        here = Path(os.path.realpath(str(cwd)))
    except (OSError, ValueError):
        return None
    for _ in range(_GIT_DIR_DEPTH):
        dot = here / ".git"
        try:
            if dot.is_dir():
                return dot / "HEAD"
            if dot.is_file():
                text = dot.read_text(encoding="utf-8", errors="replace")
                line = text.strip()
                if not line.startswith("gitdir:"):
                    return None
                target = line[len("gitdir:"):].strip()
                if not target:
                    return None
                gitdir = Path(target)
                if not gitdir.is_absolute():
                    gitdir = here / gitdir
                return gitdir / "HEAD"
        except OSError:
            return None
        try:
            # git's own test for a git directory (``is_git_directory``): HEAD
            # that names something, ``objects`` and ``refs``. Without the
            # ``refs`` leg a fixtures or vendor directory that happens to hold
            # the other two would end the walk and answer "no branch" for a
            # checkout whose root is above it.
            if ((here / "HEAD").is_file() and (here / "objects").is_dir()
                    and (here / "refs").is_dir()):
                return here / "HEAD"
        except OSError:
            return None
        parent = here.parent
        if parent == here:
            return None
        here = parent
    return None


def current_branch(cwd: Path) -> str:
    """Branch checked out in ``cwd``; empty on a detached HEAD or on error.

    Read from the checkout's own ``HEAD`` file rather than by asking git:
    this runs once per session per poll with a TTL, and a ``git rev-parse``
    per reading is a child process per directory per TTL -- on this machine
    that was 128 spawns a minute for a fact that is four lines of text on
    disk (subject of a daemon spawn-count measurement, 2026-11-30).

    ``HEAD`` says either ``ref: refs/heads/<name>`` -- the branch -- or a raw
    object id, which is a detached HEAD and answers ``''`` as before. Every
    failure (no checkout, an unreadable file, a gitdir this build cannot
    follow) answers ``''`` too: the callers treat that as "no branch", which
    is what they did when git itself said no.

    No timeout bounds this reading, and none is needed where the old one was:
    a ``git`` child could sit on a lock another process held, while this is a
    few hundred bytes read from the same filesystem the caller already
    stat'ed. The daemon still calls it off the event loop (the poll path
    hands it to a worker thread), so a filesystem that stops answering costs
    that thread the same way any other read there would.
    """
    path = _head_path(cwd)
    if path is None:
        return ""
    ref = head_ref(path)
    if ref is None:
        return ""
    prefix = "refs/heads/"
    if not ref.startswith(prefix):
        return ""
    # A ``HEAD`` that names a branch nothing has committed to yet is unborn,
    # and git answers "no branch" for it (``rev-parse --abbrev-ref HEAD``
    # fails on the unknown revision). Answering the name here would put a
    # branch on a checkout that has none, so the ref is looked for the way
    # git would: in this git directory, in the common one a linked worktree
    # shares, or in ``packed-refs``.
    if not _ref_exists(path.parent, ref):
        return ""
    return ref[len(prefix):]


def head_ref(path: Path) -> Optional[str]:
    """The ref a ``HEAD`` file at ``path`` points at (``refs/heads/<name>``),
    or None for a detached ``HEAD`` (a raw object id) or an unreadable file.

    The one reading of a ``HEAD`` file's text: :func:`current_branch` takes
    it for a checkout it found by walking up, and the daemon's worktree list
    (``work_checkout._listed``) for every ``worktrees/<x>/HEAD`` it reads in
    place of ``git worktree list`` (claunch-lrt95.21). What each makes of an
    unborn branch differs on purpose: ``git worktree list`` prints it, a
    ``rev-parse`` does not.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text.startswith("ref:"):
        return None
    return text[len("ref:"):].strip() or None


def _common_gitdir(gitdir: Path) -> Path:
    """The directory holding ``refs`` for ``gitdir``.

    A linked worktree's git directory (``.git/worktrees/<name>``) keeps its
    own ``HEAD`` but shares ``refs`` with the main one; ``commondir`` says
    where, relative to the git directory.
    """
    try:
        text = (gitdir / "commondir").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return gitdir
    target = text.strip()
    if not target:
        return gitdir
    where = Path(target)
    return where if where.is_absolute() else gitdir / where


def is_linked_worktree(cwd: str) -> bool:
    """Whether ``cwd`` stands in a linked worktree, not in the main checkout.

    The same reading the daemon's tree record uses
    (:func:`claude_launcher.daemon.tree_access.is_linked_worktree`), done
    from the files on disk so a caller that already reads ``HEAD`` here pays
    no extra git process: the checkout ``cwd`` stands in is linked exactly
    when its git directory is not the one its ``refs`` live in.

    ``False`` covers every case the callers must treat as "no working branch
    of its own": the main checkout, a bare repository, and everything
    outside git.
    """
    if not cwd:
        return False
    path = _head_path(Path(cwd))
    if path is None:
        return False
    gitdir = path.parent
    return _common_gitdir(gitdir) != gitdir


def _ref_exists(gitdir: Path, ref: str) -> bool:
    """Whether ``ref`` resolves in the repository ``gitdir`` belongs to.

    Loose first, then ``packed-refs``: both are files, so this stays a
    reading. A ref that is in neither does not exist, which is the same
    answer git gives.

    This is the files backend. A repository using git's newer ``reftable``
    backend keeps its refs in a database and would answer "" for every
    branch here; the checkouts on this machine are all files-backed, and a
    reftable one would need its own reading rather than a silent "".
    """
    common = _common_gitdir(gitdir)
    for base in {gitdir, common}:
        try:
            if (base / ref).is_file():
                return True
        except OSError:
            continue
    try:
        text = (common / "packed-refs").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(line.strip().endswith(" " + ref) for line in text.splitlines())


# --------------------------------------------------------------------------- #
# naming
# --------------------------------------------------------------------------- #
def pane_token() -> str:
    """The identity half of a generated name: which pane asked for this.

    Herdr injects ``HERDR_PANE_ID`` (``w4:p4``) into every pane it manages,
    which is the pane's name as the rest of the toolchain spells it. Outside
    Herdr the managed session's own name is the next best answer, and outside
    both there is only a constant.
    """
    pane = herdr.pane_id()
    if pane:
        token = herdr.sanitize_fragment(pane)
        if token:
            return token
    session = herdr.sanitize_fragment(request_context.getenv(SESSION_ENV, ""))
    return session or "wt"


def default_name(now: Optional[datetime] = None, *, token: Optional[str] = None) -> str:
    """The name used when a human wants a worktree but not to name one.

    Pane plus timestamp: unique per pane per second, and legible afterwards --
    ``git worktree list`` then says which pane made each checkout, and when.

    ``token`` replaces the pane: the daemon passes the session the checkout
    is for, because its own environment names no pane of the asker's -- it
    named whichever pane had started the daemon (claunch-2yiij.3).
    """
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    head = herdr.sanitize_fragment(token or "") if token is not None else ""
    return f"{head or pane_token()}-{stamp}"


def child_name(parent: str, child: str, now: Optional[datetime] = None) -> str:
    """The name of a worktree cut FOR a spawned child, when nobody names one.

    ``<parent>-<child>-<stamp>``: the session that asked for the checkout, the
    session that gets it, and the second it was cut.
    :func:`default_name` answers the same question for a human at a Herdr
    pane and can only name the pane; a child has no pane, and the browser
    that opens the spawn form does not yet know the child's name either --
    so what a fleet used to leave behind was a repository full of
    ``s45-<stamp>`` checkouts, every one of them named after the *parent*
    that dispatched them and none of them saying which worker's it was.

    The stamp is kept as a second guarantee. Session numbers no longer rewind
    (``daemon/session_seq.py``: the counter only moves forward, so
    ``clear-sessions --logs`` deletes a directory without freeing its number),
    and that alone would make ``<parent>-<child>`` unique. But a session name
    is also anybody's to type — a person may hand a session a name a previous
    one had, and a checkout cut under that name would be RESOLVED to the
    previous one (see :func:`resolve`). The stamp keeps the two apart whatever
    the naming did.
    """
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    parts = [_fragment(parent), _fragment(child), stamp]
    return "-".join(p for p in parts if p)


def _fragment(text: str) -> str:
    """``text`` reduced to what :func:`validate_name` accepts, or ``""``."""
    return re.sub(r"[^A-Za-z0-9._]+", "-", str(text or "")).strip("-.")


def validate_name(name: str) -> str:
    """``name`` if it works as both a directory and a branch, else raise."""
    name = (name or "").strip().strip("/")
    if not name:
        raise WorktreeError("worktree name is empty")
    if not _NAME_RE.match(name) or ".." in name or "//" in name:
        raise WorktreeError(
            f"invalid worktree name {name!r}: letters, digits, '.', '_', '-' "
            "and '/' only, starting with a letter or digit"
        )
    if name.lower() in RESERVED_NAMES:
        # No spawn hint here: a spawn's `auto`/`none` never reach this check
        # (spawn_choice answers them first), so the callers that do are the
        # top-level ones -- `claunch new --worktree`, POST /api/sessions, the
        # wizard -- where "use 'auto'" would name the value just refused.
        raise WorktreeError(
            f"{name!r} is a reserved word and cannot name a worktree "
            f"({', '.join(sorted(RESERVED_NAMES))}, in any case)"
        )
    return name


def spawn_choice(value: object) -> str:
    """A spawn request's ``worktree`` value as ``auto``, ``none`` or a name.

    The one reading every spawn entry point shares (MCP spawn, ``claunch
    spawn --worktree``, the dashboard's forms, a spawn-request body, a work
    spec, the ``quick_job`` block): ``auto`` and ``none`` are the reserved
    words, compared case-insensitively and returned lower-case; any other
    string must pass :func:`validate_name`. Refused with a
    :class:`WorktreeError` that names the right values: the empty string
    (no answer at all), a boolean, and ``true``/``false`` spelled as a
    string -- the last used to be read as a NAME, which cut one checkout
    called ``true`` that every later child re-entered (claunch-ouvjx).
    """
    if isinstance(value, bool):
        raise WorktreeError(
            f"worktree must be a string, not the boolean {str(value).lower()} "
            f"-- {SPAWN_HINT}"
        )
    if not isinstance(value, str):
        raise WorktreeError(
            f"worktree must be a string, not {type(value).__name__} -- "
            f"{SPAWN_HINT}"
        )
    text = value.strip()
    if not text:
        raise WorktreeError(f"worktree is empty -- {SPAWN_HINT}")
    word = text.lower()
    if word in (SPAWN_AUTO, SPAWN_NONE):
        return word
    if word in ("true", "false"):
        raise WorktreeError(
            f"worktree {text!r} is not a value -- {SPAWN_HINT}"
        )
    return validate_name(text)


# --------------------------------------------------------------------------- #
# creating
# --------------------------------------------------------------------------- #
def worktrees_dir(root: Path) -> Path:
    """Directory holding this repository's launcher worktrees (I15): the one
    root every checkout -- session, scope, integration, temp -- is made under.
    See :func:`worktree_root` for how it is decided and what it warns about."""
    return worktree_root(root)[0]


def _override_root() -> Optional[Path]:
    override = os.environ.get(WORKTREE_DIR_ENV)  # mcp-env: process-global worktree root override, one value per process
    return Path(override).expanduser() if override else None


def _repo_identity(root: Path) -> str:
    return os.path.normcase(os.path.abspath(str(root)))


def _read_mark(directory: Path) -> Optional[str]:
    try:
        return (directory / REPO_MARK).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _has_entries(directory: Path) -> bool:
    try:
        with os.scandir(directory) as it:
            return any(True for _ in it)
    except OSError:
        return False


def _repo_dir_why(base: Path, root: Path) -> Tuple[Path, str]:
    """``<base>/<repo name>``, or ``<base>/<repo name>-<hash>`` -- with the
    reason -- when the first is not this repository's to take: its
    :data:`REPO_MARK` names another root, or it has no mark but already holds
    something (nobody can say whose it is). Read-only:
    :func:`_claim_repo_dir` writes the mark."""
    plain = base / root.name
    mark = _read_mark(plain)
    if mark == _repo_identity(root):
        return plain, ""
    if mark is None and not _has_entries(plain):
        return plain, ""
    digest = hashlib.sha1(_repo_identity(root).encode("utf-8")).hexdigest()[:6]
    why = (f"{plain} belongs to another repository ({mark})" if mark is not None else
           f"{plain} already exists with content and no {REPO_MARK}")
    return base / f"{root.name}-{digest}", why


def _repo_dir(base: Path, root: Path) -> Path:
    return _repo_dir_why(base, root)[0]


def _claim_repo_dir(directory: Path, root: Path) -> Path:
    """Write the owner mark of ``directory`` if nobody has (``O_EXCL``, so two
    repositories creating their first checkout at once cannot both win), and
    return the directory this repository ends up with."""
    ident = _repo_identity(root)
    if _read_mark(directory) is None and _has_entries(directory):
        # someone's directory without a mark: never claim it (s469)
        other = _repo_dir(directory.parent, root)
        if other == directory:
            raise WorktreeError(f"{directory} already holds files and has no {REPO_MARK}")
        return _claim_repo_dir(other, root)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(directory / REPO_MARK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        if _read_mark(directory) == ident:
            return directory
        other = _repo_dir(directory.parent, root)
        if other == directory:  # the mark is unreadable: do not share it
            raise WorktreeError(f"{directory / REPO_MARK} exists but cannot be read")
        return _claim_repo_dir(other, root)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(ident + "\n")
    return directory


def _block_clone_target(root: Path) -> bool:
    """Whether new checkouts of ``root`` are meant to be block clones: it
    declares ``clone:`` (or a ``cow: true`` hook) and sits on a volume that
    can block-clone."""
    cfg = load_config(root)
    wants = cfg.kind == "clone" or (cfg.hook is not None and cfg.hook.cow)
    return wants and volume_filesystem(root) in BLOCK_CLONE_FILESYSTEMS


def worktree_root(root: Path) -> Tuple[Path, List[str]]:
    """The worktrees root of ``root`` and the warnings deciding it raised.

    * ``CLAUNCH_WORKTREE_DIR`` unset: ``<repo>/.claude/worktrees``.
    * relative: under the repository root, as before.
    * absolute: ``<value>/<repo name>/`` (a name another repository already
      owns gets a hash suffix, :func:`_repo_dir`). When that is on another
      volume and the repository is a block-clone target, the default is used
      instead and a warning says so -- a clone cannot cross volumes.
    """
    default = root / WORKTREES_SUBDIR
    override = _override_root()
    if override is None:
        return default, []
    if not override.is_absolute():
        return root / override, []
    base, why = _repo_dir_why(override, root)
    if _same_volume(root, base) is False and _block_clone_target(root):
        return default, [
            f"{WORKTREE_DIR_ENV}={override} is on another volume than {root}, "
            f"which block-clones: using {default} so the checkout can share blocks"
        ]
    return base, [f"using {base}: {why}"] if why else []


def legacy_bases(root: Path) -> List[Path]:
    """Roots a launcher worktree of ``root`` may still sit in from before
    I15: an absolute ``CLAUNCH_WORKTREE_DIR`` used to be taken as is."""
    override = _override_root()
    if override is None or not override.is_absolute():
        return []
    current = worktrees_dir(root)
    return [] if _same_path(override, current) else [override]


def checkout_path(root: Path, name: str, purpose: str = PURPOSE_SESSION) -> Path:
    """Where :func:`create` puts the checkout ``name`` for ``purpose`` when
    the caller names no path: ``<root>/<name>`` for a session,
    ``<root>/<sc|in|t>/<name>`` for the rest."""
    base = worktrees_dir(root)
    sub = PURPOSE_DIRS.get(purpose)
    return base / sub / name if sub else base / name


def exclude_pattern(root: Path, directory: Path) -> Optional[str]:
    """The ``info/exclude`` line that hides ``directory``, or ``None``.

    Anchored to the repository root (leading ``/``) and written with forward
    slashes on every platform, since git patterns never use backslashes.
    ``None`` when the directory is not inside ``root``: there is no
    root-relative pattern for it, and it cannot show up as untracked anyway.
    """
    for base, target in ((root, directory), (root.resolve(), directory.resolve())):
        try:
            rel = Path(os.path.abspath(target)).relative_to(os.path.abspath(base))
        except ValueError:
            continue
        text = rel.as_posix().strip("/")
        return f"/{text}/" if text and text != "." else None
    return None


def hide_worktrees(root: Path) -> bool:
    """Add the worktrees directory to the repository's ``info/exclude``.

    A launcher worktree is an untracked directory of the main checkout, so
    ``git ls-files --others --exclude-standard`` lists it and
    ``daemon.runtime_state._dirty_paths`` counts it as code in no commit
    (claunch-6pcyo). ``info/exclude`` is repository-local and untracked: the
    user's ``.gitignore`` and tracked files stay as they are. Appending is
    idempotent, and a directory that already holds worktrees is covered too
    because this runs on every :func:`create`, including the reuse path.

    Best effort: returns whether the line is present afterwards, and never
    raises, because failing to hide a directory must not stop a launch.
    """
    pattern = exclude_pattern(root, worktrees_dir(root))
    if pattern is None:
        return False
    try:
        done = _git(
            ["rev-parse", "--git-path", "info/exclude"],
            cwd=str(root),
            timeout=_READ_TIMEOUT,
        )
        out = (done.stdout or "").strip()
        if done.returncode != 0 or not out:
            return False
        target = Path(out)
        if not target.is_absolute():
            target = root / target
        try:
            text = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        if pattern in (line.strip() for line in text.splitlines()):
            return True
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(("\n" if text and not text.endswith("\n") else "") + pattern + "\n")
        return True
    except (OSError, WorktreeError):
        return False


@dataclass
class WorktreeConfig:
    """A repository's worktree settings, read by :func:`load_config`.

    ``kind`` is ``"clone"`` (a ``clone:`` block, or the legacy spec file),
    ``"create"`` (a ``create:`` hook) or ``""`` (neither: ``git worktree
    add``). ``error`` set means creating must refuse (I4: both declared, or a
    block that does not parse)."""

    kind: str = ""
    hook: Optional[CreateHook] = None
    spec: Optional[worktree_clone.CloneSpec] = None
    #: Characters added to the longest tracked path in the I16 length check.
    #: The check sees tracked paths only; build products sit deeper
    #: (shelter-zero-2: 153 vs 128), and this key is how a repository covers
    #: that difference. No default but 0 in code (I5).
    path_margin: int = 0
    error: str = ""
    warnings: List[str] = field(default_factory=list)
    #: The file the clone spec came from (``.claunch/worktree.yaml`` or the
    #: legacy spec), for messages.
    source: str = ""


def _read_yaml(path: Path) -> Tuple[Optional[dict], str]:
    """``(mapping, "")``, ``(None, "")`` when absent, ``(None, reason)``."""
    rel = path.name if path.name == LEGACY_SPEC.name else CREATE_CONFIG.as_posix()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, ""
    except OSError as exc:
        return None, f"cannot read {rel}: {exc}"
    import yaml

    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        return None, f"{rel} is not valid YAML: {exc}"
    if not isinstance(data, dict):
        return None, f"{rel} must be a mapping"
    return data, ""


def _parse_hook(spec: object) -> Tuple[Optional[CreateHook], str]:
    where = f"{CREATE_CONFIG.as_posix()}: create"
    if not isinstance(spec, dict):
        return None, f"{where} must be a mapping"
    command = spec.get("command")
    if (not isinstance(command, list) or not command
            or not all(isinstance(a, str) and a for a in command)):
        return None, f"{where}.command must be a non-empty list of strings"
    timeout = spec.get("timeout", DEFAULT_CREATE_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
            or timeout <= 0:
        return None, f"{where}.timeout must be a positive number of seconds"
    cow = spec.get("cow", False)
    if not isinstance(cow, bool):
        return None, f"{where}.cow must be true or false"
    return CreateHook(command=list(command), timeout=float(timeout), cow=cow), ""


def _parse_clone(data: object, where: str) -> Tuple[Optional[worktree_clone.CloneSpec], str]:
    try:
        spec = worktree_clone.CloneSpec.from_mapping(data)  # type: ignore[arg-type]
    except worktree_clone.SpecError as exc:
        return None, f"{where}: {exc}"
    for i, step in enumerate(spec.post_steps):
        purposes = step.get("purposes")
        if purposes is None:
            continue
        if (not isinstance(purposes, list) or not purposes
                or not all(isinstance(p, str) and p in PURPOSES for p in purposes)):
            return None, (f"{where}: post_steps[{i}].purposes must be a non-empty list of "
                          f"{', '.join(PURPOSES)}")
    return spec, ""


def load_config(root: Path) -> WorktreeConfig:
    """The repository's worktree settings (``.claunch/worktree.yaml``).

    ::

        clone:                 # claunch makes the checkout itself (worktree_clone)
          exclude: [.vs]
          post_steps:
            - type: shell
              command: npx tsc
              purposes: [session, scope]   # default: session, scope, integration
        path_margin: 25        # optional, see WorktreeConfig.path_margin

    or a ``create:`` hook (:func:`load_create_hook`) -- never both (I4). When
    the file declares neither and ue-setup's ``.cow-worktree-spec.yaml`` is
    there, that file is read as the ``clone:`` block (its ``version`` key
    dropped) with a warning to move it.
    """
    cfg = WorktreeConfig()
    data, error = _read_yaml(root / CREATE_CONFIG)
    if error:
        cfg.error = error
        return cfg
    data = data or {}
    margin = data.get("path_margin", 0)
    if isinstance(margin, bool) or not isinstance(margin, int) or margin < 0:
        cfg.error = f"{CREATE_CONFIG.as_posix()}: path_margin must be a whole number >= 0"
        return cfg
    cfg.path_margin = margin
    has_clone, has_create = "clone" in data, data.get("create") is not None
    if has_clone and has_create:
        cfg.error = (f"{CREATE_CONFIG.as_posix()} declares both clone: and create: -- "
                     "a repository makes its checkouts one way; keep one of them")
        return cfg
    if has_create:
        cfg.kind = "create"
        cfg.hook, cfg.error = _parse_hook(data["create"])
        return cfg
    if has_clone:
        cfg.kind, cfg.source = "clone", CREATE_CONFIG.as_posix()
        cfg.spec, cfg.error = _parse_clone(data["clone"], f"{cfg.source}: clone")
        return cfg
    legacy, error = _read_yaml(root / LEGACY_SPEC)
    if error:
        cfg.error = error
        return cfg
    if legacy is None:
        return cfg
    legacy.pop("version", None)
    cfg.kind, cfg.source = "clone", LEGACY_SPEC.as_posix()
    cfg.spec, cfg.error = _parse_clone(legacy, cfg.source)
    cfg.warnings.append(
        f"{LEGACY_SPEC.as_posix()} is deprecated: move its rules under clone: in "
        f"{CREATE_CONFIG.as_posix()}"
    )
    return cfg


def load_create_hook(root: Path) -> Tuple[Optional[CreateHook], str]:
    """The repository's create hook, and why it could not be read.

    ``(None, "")`` when ``.claunch/worktree.yaml`` is absent or has no
    ``create:`` -- the ordinary case. ``(None, reason)`` when the file is
    there but unusable (including ``clone:`` and ``create:`` both declared,
    I4): a repository that asked for its own command must not silently get a
    bare checkout instead, so :func:`create` refuses on it and the pickers say so.

    The file::

        create:
          command: [pwsh, -NoProfile, -File, tools/cow-worktree.ps1]
          timeout: 1800   # seconds, optional
          cow: true       # the command block-clones; optional

    ``command`` is an argv list, run from the repository root. It must leave a
    worktree of this repository registered at ``$CLAUNCH_WT_PATH`` on the
    branch ``$CLAUNCH_WT_BRANCH`` (see :func:`_run_create_hook`).
    """
    cfg = load_config(root)
    if cfg.error:
        return None, cfg.error
    return cfg.hook, ""


def _existing_ancestor(path: Path) -> Path:
    """``path`` or its nearest ancestor that exists (the worktrees directory
    is created on the first checkout, and the volume is asked before that)."""
    current = Path(os.path.abspath(path))
    while not current.exists() and current.parent != current:
        current = current.parent
    return current


def _volume_root(path: Path) -> str:
    """The mount point ``path`` lives on (``F:\\``, or a mounted folder);
    ``""`` off Windows or when Windows will not say."""
    if os.name != "nt":
        return ""
    import ctypes

    buf = ctypes.create_unicode_buffer(1024)
    ok = ctypes.windll.kernel32.GetVolumePathNameW(
        str(_existing_ancestor(path)), buf, len(buf)
    )
    return buf.value if ok else ""


def volume_filesystem(path: Path) -> str:
    """The filesystem name of the volume ``path`` is on (``ReFS``, ``NTFS``).

    ``""`` when it cannot be read -- including on every platform but Windows,
    where block cloning means something else and no hook claims it today.
    """
    volume = _volume_root(path)
    if not volume:
        return ""
    import ctypes

    name = ctypes.create_unicode_buffer(261)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        volume, None, 0, None, None, None, name, len(name)
    )
    return name.value if ok else ""


def _same_volume(a: Path, b: Path) -> Optional[bool]:
    """Whether ``a`` and ``b`` are on one volume; ``None`` when unknown.
    A block clone cannot cross volumes, whatever both of them are."""
    va, vb = _volume_root(a), _volume_root(b)
    if not va or not vb:
        return None
    return os.path.normcase(va) == os.path.normcase(vb)


def creation_mode(root: Path) -> dict:
    """How a *new* worktree of ``root`` would be made, decided before it is.

    The answer every picker shows next to "new worktree", so the person
    creating one knows whether they are about to get a block-cloned copy of
    the whole tree (build caches and all), a bare ``git worktree add``, or --
    the case worth a warning -- a hook that claims copy-on-write on a volume
    that cannot do it and will therefore copy every byte.

    ``mode`` is one of the ``MODE_*`` values; ``summary`` is one line for a
    person, written to follow the mode's name in :data:`MODE_WORDS`
    ("copy-on-write: block-cloned on ReFS by ..."); the rest are the facts it
    was decided from.
    """
    cfg = load_config(root)
    hook, error = cfg.hook, cfg.error
    target = worktrees_dir(root)
    filesystem = volume_filesystem(target)
    same = _same_volume(root, target)
    block_clone = filesystem in BLOCK_CLONE_FILESYSTEMS and same is not False
    command = " ".join(hook.command) if hook else ""
    if error:
        mode = MODE_INVALID
        summary = f"{error} -- creating a worktree will fail until it is fixed"
    elif cfg.kind == "clone" and cfg.spec is not None:
        choice = worktree_clone.choose(root, target, cfg.spec)
        mode = choice.method
        if not choice.ok:
            mode = MODE_INVALID
            summary = f"{choice.refused} -- creating a worktree will fail here"
        elif choice.method == worktree_clone.COW:
            summary = f"block-cloned on {filesystem or 'ReFS'} by claunch ({cfg.source})"
        elif choice.method == worktree_clone.FULL_COPY:
            summary = f"every file copied by claunch, no block cloning: {choice.why}"
        else:
            summary = f"git worktree add, then untracked and ignored files copied: {choice.why}"
    elif hook is None:
        mode = MODE_GIT
        summary = ("tracked files only (no create hook in "
                   f"{CREATE_CONFIG.as_posix()})")
    elif not hook.cow:
        mode = MODE_HOOK
        summary = f"made by {command}"
    elif block_clone:
        mode = MODE_COW
        summary = f"block-cloned on {filesystem} by {command}"
    else:
        mode = MODE_COW_UNAVAILABLE
        if same is False:
            why = "the worktrees directory is on a different volume from the repository"
        else:
            why = f"{target.anchor or 'the volume'} is {filesystem or 'not a known filesystem'}"
        summary = (f"the create hook is declared copy-on-write, but {why}: "
                   "block cloning is unavailable, so every file will be copied")
    return {
        "mode": mode,
        "summary": summary,
        "cow": mode == MODE_COW,
        "command": list(hook.command) if hook else [],
        "config": ((root / (cfg.source or CREATE_CONFIG)).as_posix()
                   if (hook or error or cfg.kind) else ""),
        "filesystem": filesystem,
        "same_volume": same,
        "block_clone": block_clone,
        "error": error,
    }


def _admin_dir(path: Path) -> Optional[Path]:
    """A linked checkout's git admin directory, read from its ``.git`` file.

    Read rather than asked of git, because the Worktrees page reads it for
    every row of every repository and a git process per row is what that
    page is careful not to spend.
    """
    try:
        text = (Path(path) / ".git").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    admin = Path(text[len("gitdir:"):].strip())
    return admin if admin.is_absolute() else Path(path) / admin


def _write_record(path: Path, record: dict) -> None:
    """Write ``record`` as the checkout's creation record. Best effort: a
    record that cannot be written costs a badge, never a launch."""
    admin = _admin_dir(path)
    if admin is None:
        return
    try:
        (admin / CREATE_RECORD).write_text(json.dumps(record), encoding="utf-8")
    except OSError:
        pass


def _read_record(path: Path) -> dict:
    """The creation record of the checkout at ``path``; ``{}`` when it has
    none or it cannot be read."""
    admin = _admin_dir(path)
    if admin is None:
        return {}
    try:
        data = json.loads((admin / CREATE_RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


#: The creation record fields :func:`creation_summary` hands on.
SUMMARY_FIELDS = ("mode", "purpose", "owner", "scope", "created_at", "why", "total", "cow",
                  "fallback", "errors", "restored", "read_tree", "untracked", "warnings",
                  "post_steps", "error")


def creation_summary(path: Path) -> dict:
    """The checkout's creation record, reduced to :data:`SUMMARY_FIELDS`
    (what the Worktrees list and ``claunch worktree info`` show); ``{}``
    for a checkout without one."""
    record = _read_record(path)
    return {k: record[k] for k in SUMMARY_FIELDS if k in record}


def created_mode(path: Path) -> str:
    """How the checkout at ``path`` was made, from its creation record.

    ``""`` for a checkout claunch did not make, or made before the record
    existed -- unknown, which is not the same as ``git``. A record written by
    a create hook run that no :func:`create` followed (milestone.py makes its
    workers' checkouts that way) holds warnings and no mode, and reads ``""``
    too.
    """
    mode = _read_record(path).get("mode")
    return mode if isinstance(mode, str) else ""


def hook_warnings(stdout: str) -> List[str]:
    """The warnings a create hook reported on its standard output.

    The contract (claunch-alovc, agreed with ue-setup): in hook mode the hook
    prints, as the last line of stdout, one compact JSON object whose
    ``warnings`` is an array of strings. Anything else -- no output, a last
    line that is not a JSON object, no ``warnings``, a ``warnings`` that is
    not a list of strings -- is a hook that reports no warnings, so hooks
    written before the contract keep working. Empty strings are dropped.
    """
    lines = [line for line in (stdout or "").splitlines() if line.strip()]
    if not lines:
        return []
    try:
        data = json.loads(lines[-1])
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    warnings = data.get("warnings")
    if not isinstance(warnings, list) or not all(isinstance(w, str) for w in warnings):
        return []
    return [w for w in warnings if w.strip()]


def created_warnings(path: Path) -> dict:
    """What the create hook of the checkout holding ``path`` warned about.

    ``path`` may be the checkout or a directory inside it. The answer is
    ``{"warnings": [...], "command": [...], "created_at": "..."}`` from its
    creation record, or ``{}`` when the checkout has no record or the record
    carries no warnings.
    """
    for candidate in (Path(path), *Path(path).parents):
        if (candidate / ".git").exists():
            record = _read_record(candidate)
            warnings = record.get("warnings")
            if not isinstance(warnings, list):
                return {}
            warnings = [w for w in warnings if isinstance(w, str) and w.strip()]
            if not warnings:
                return {}
            command = record.get("command")
            created_at = record.get("created_at")
            return {
                "warnings": warnings,
                "command": command if isinstance(command, list) else [],
                "created_at": created_at if isinstance(created_at, str) else "",
            }
    return {}


def compose_warnings_note(found: dict) -> str:
    """The session-opening block for a checkout's create-hook warnings
    (:func:`created_warnings`); ``""`` when there are none.

    At most :data:`HOOK_WARNINGS_SHOWN` lines of :data:`HOOK_WARNING_CHARS`
    characters each; what is left over is counted, not shown.
    """
    warnings = list((found or {}).get("warnings") or [])
    if not warnings:
        return ""
    command = " ".join(str(c) for c in (found.get("command") or []))
    when = found.get("created_at") or "unknown time"
    lines = [
        f"[worktree] This checkout's create hook ({command or 'unknown command'}) "
        f"succeeded at {when} but reported {len(warnings)} warning(s).",
        "These are the warnings from when the checkout was made; they may "
        "already be resolved. Check before relying on what they describe.",
    ]
    for warning in warnings[:HOOK_WARNINGS_SHOWN]:
        text = " ".join(warning.split())
        if len(text) > HOOK_WARNING_CHARS:
            text = text[:HOOK_WARNING_CHARS - 3] + "..."
        lines.append(f"- {text}")
    rest = len(warnings) - HOOK_WARNINGS_SHOWN
    if rest > 0:
        lines.append(f"- ... and {rest} more")
    return "\n".join(lines)


def _run_create_hook(
    root: Path, hook: CreateHook, path: Path, name: str, *,
    new_branch: bool, start: str,
) -> List[str]:
    """Run the repository's create command and hold it to the contract.

    Returns the warnings the command reported on success (:func:`hook_warnings`)
    and, when there are any, writes them into the checkout's creation record
    here; :func:`create` writes the full record afterwards.

    The command gets the request in its environment -- ``CLAUNCH_WT_ROOT``
    (the main checkout), ``CLAUNCH_WT_PATH`` (where the checkout must be),
    ``CLAUNCH_WT_BRANCH``, ``CLAUNCH_WT_NEW_BRANCH`` (``1`` to cut that branch,
    ``0`` to check out the existing one) and ``CLAUNCH_WT_START`` (where a new
    branch starts; empty for HEAD). Exiting zero is not enough: the checkout
    must then be a registered worktree of this repository, or the launch would
    land in a directory git does not know.
    """
    env = request_context.environ()
    env.update({
        "CLAUNCH_WT_ROOT": str(root),
        "CLAUNCH_WT_PATH": str(path),
        "CLAUNCH_WT_BRANCH": name,
        "CLAUNCH_WT_NEW_BRANCH": "1" if new_branch else "0",
        "CLAUNCH_WT_START": start,
    })
    shown = " ".join(hook.command)
    try:
        done = subprocess.run(
            hook.command, cwd=str(root), env=env, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, timeout=hook.timeout,
        )
    except FileNotFoundError as exc:
        raise WorktreeError(f"create hook {shown!r} could not start: {exc}")
    except subprocess.TimeoutExpired:
        raise WorktreeError(
            f"create hook {shown!r} did not finish in {hook.timeout:g}s"
        )
    if done.returncode != 0:
        tail = "\n".join((done.stderr or done.stdout or "").strip().splitlines()[-15:])
        raise WorktreeError(
            f"create hook {shown!r} exited {done.returncode}" +
            (f":\n{tail}" if tail else "")
        )
    if not path.exists() or not _registered(root, path):
        raise WorktreeError(
            f"create hook {shown!r} exited 0 but {path} is not a registered "
            "worktree of this repository"
        )
    warnings = hook_warnings(done.stdout)
    if warnings:
        _write_record(path, {
            "command": list(hook.command),
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "warnings": warnings,
        })
    return warnings


def _git_admin(cwd: Path) -> Optional[Path]:
    """``git rev-parse --git-dir`` of ``cwd``, absolute."""
    done = _git(["rev-parse", "--path-format=absolute", "--git-dir"], cwd=str(cwd),
                timeout=_READ_TIMEOUT)
    out = (done.stdout or "").strip()
    return Path(out) if done.returncode == 0 and out else None


def _head_commit(cwd: Path) -> str:
    done = _git(["rev-parse", "--verify", "-q", "HEAD"], cwd=str(cwd), timeout=_READ_TIMEOUT)
    return (done.stdout or "").strip() if done.returncode == 0 else ""


def _longest_tracked(root: Path, ref: str = "HEAD") -> int:
    """The longest path in the tree of ``ref`` -- what the new checkout will
    hold, which the source's index need not be (s469)."""
    done = _git(["ls-tree", "-r", "-z", "--name-only", ref or "HEAD"], cwd=str(root))
    if done.returncode != 0:
        return 0
    return max((len(p) for p in (done.stdout or "").split("\0") if p), default=0)


def check_path_length(root: Path, dest: Path, margin: int = 0, ref: str = "HEAD") -> List[str]:
    """I16: refuse, before anything is made, a checkout whose files would not
    fit :data:`PATH_LIMIT`; warn when they fit only without ``margin``.

    The length is ``len(dest) + 1 +`` the longest path in the tree of ``ref``
    (what the checkout is made at: the start, the reused branch, or HEAD --
    the source's index may hold other files). Build products
    are not tracked and sit deeper (shelter-zero-2: 153 characters against
    128 tracked), so the check alone does not see them: ``path_margin`` in
    ``.claunch/worktree.yaml`` is the key that covers that difference.
    Returns the warnings; raises :class:`WorktreeError` over the limit.
    """
    limit = PATH_LIMIT
    if limit is None:
        return []
    prefix = len(os.path.abspath(str(dest))) + 1
    total = prefix + _longest_tracked(root, ref)
    if total > limit:
        raise WorktreeError(
            f"{dest} is too deep: its longest tracked file would be {total} characters, "
            f"over the {limit}-character path limit -- set a shorter "
            f"{WORKTREE_DIR_ENV} or a shorter name"
        )
    if margin and total + margin > limit:
        return [
            f"path length: the longest tracked file in {dest} is {total} characters; "
            f"with path_margin {margin} (room for untracked build products, which this "
            f"check does not see) it is over the {limit}-character limit"
        ]
    return []


def _worktree_add(root: Path, dest: Path, name: str, *, start: str, detach: bool,
                  reused_branch: bool, no_checkout: bool) -> None:
    args = ["worktree", "add"] + (["--no-checkout"] if no_checkout else [])
    if detach:
        args += ["--detach", str(dest), start or "HEAD"]
    elif reused_branch:
        args += [str(dest), name]
    else:
        args += ["-b", name, str(dest), *([start] if start else [])]
    done = _git(args, cwd=str(root))
    if done.returncode != 0:
        # git writes its progress line ("Preparing worktree ...") to
        # stderr ahead of the refusal, and some failures leave stdout as
        # the only place with a reason, so keep both and the exit status.
        parts = [(done.stderr or "").strip(), (done.stdout or "").strip()]
        detail = "\n".join(p for p in parts if p)
        raise WorktreeError(f"git worktree add failed (exit {done.returncode}): {detail}")


def _tracked_changes(dest: Path) -> List[str]:
    """Tracked paths of ``dest`` whose index (column 1) or working tree
    (column 2) differs from HEAD, conflict stages included."""
    done = _git(["status", "--porcelain=v1", "-z", "--untracked-files=no", "--no-renames"],
                cwd=str(dest))
    if done.returncode != 0:
        raise WorktreeError(f"git status failed in {dest}: {(done.stderr or '').strip()}")
    return [e[3:] for e in (done.stdout or "").split("\0")
            if len(e) > 3 and e[:2] not in ("??", "!!") and e[:2] != "  "]


def _restore(dest: Path, paths: List[str]) -> str:
    """Put ``paths`` back to HEAD in index and working tree; ``""`` or why not."""
    done = subprocess.run(
        ["git", "restore", "--source=HEAD", "--staged", "--worktree",
         "--pathspec-from-file=-", "--pathspec-file-nul"],
        cwd=str(dest), input="\0".join(paths), capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    return "" if done.returncode == 0 else (done.stderr or done.stdout or "").strip()


def _post_check(dest: Path, *, revert: bool) -> Tuple[int, List[str]]:
    """The checkout must stand on its start commit: a clone copies the
    source's working tree (and its index), so the source's staged changes,
    uncommitted edits and conflict stages come along. With ``revert`` they
    are put back to HEAD; a create hook's checkout is only checked (the hook
    may change tracked files on purpose). Returns ``(reverted, warnings)``."""
    changed = _tracked_changes(dest)
    if not changed:
        return 0, []
    if not revert:
        return 0, [f"{len(changed)} tracked file(s) differ from HEAD after the create hook "
                   f"(first: {changed[0]}); left as the hook made them"]
    warnings: List[str] = []
    error = _restore(dest, changed)
    if error:
        warnings.append(f"restoring {len(changed)} tracked file(s) to HEAD failed: {error}")
    left = _tracked_changes(dest)
    reverted = len(changed) - len(left)
    if reverted:
        warnings.append(f"{reverted} tracked file(s) came from the source differing from HEAD "
                        "and were restored to HEAD (they no longer share blocks)")
    if left:
        warnings.append(f"{len(left)} tracked file(s) still differ from HEAD (first: {left[0]})")
    return reverted, warnings


def _snapshot(dest: Path) -> Tuple[List[dict], List[str]]:
    """The ``??`` files of ``dest`` with what to compare them by, read in
    ``dest``: size, mtime_ns and -- up to :data:`SNAPSHOT_HASH_LIMIT` -- sha1.
    A path under a link is recorded without being read."""
    started = time.monotonic()
    done = _git(["status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd=str(dest))
    if done.returncode != 0:
        return [], [f"snapshot: git status failed: {(done.stderr or '').strip()}"]
    entries: List[dict] = []
    for e in (done.stdout or "").split("\0"):
        if not e.startswith("?? "):
            continue
        rel = e[3:]
        item: dict = {"path": rel}
        parent = str(Path(rel).parent)
        if parent not in ("", ".") and worktree_clone.links.link_on_path(dest, parent) is not None:
            item["via_link"] = True
            entries.append(item)
            continue
        full = dest / rel
        try:
            st = os.lstat(full)
        except OSError:
            continue
        item["size"], item["mtime_ns"] = st.st_size, st.st_mtime_ns
        if worktree_clone.links.classify(full, st) in (worktree_clone.links.DIR_LINK,
                                                        worktree_clone.links.FILE_LINK):
            item["link"] = True
        elif st.st_size <= SNAPSHOT_HASH_LIMIT:
            h = hashlib.sha1()
            try:
                with open(full, "rb") as fh:
                    for block in iter(lambda: fh.read(1 << 20), b""):
                        h.update(block)
                item["sha1"] = h.hexdigest()
            except OSError:
                pass
        entries.append(item)
    warnings = []
    spent = time.monotonic() - started
    if spent > SNAPSHOT_SLOW_SECONDS:
        warnings.append(f"snapshot of {len(entries)} untracked file(s) took {spent:.0f}s")
    return entries, warnings


def _write_snapshot(path: Path, entries: List[dict]) -> None:
    admin = _admin_dir(path)
    if admin is None:
        return
    try:
        (admin / CREATE_SNAPSHOT).write_text(json.dumps({
            "taken_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "entries": entries,
        }), encoding="utf-8")
    except OSError:
        pass


def read_snapshot(path: Path) -> dict:
    """The ``??`` snapshot :func:`create` took of the checkout at ``path``;
    ``{}`` when there is none."""
    admin = _admin_dir(path)
    if admin is None:
        return {}
    try:
        data = json.loads((admin / CREATE_SNAPSHOT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clean_temp_untracked(dest: Path, spec: "Optional[worktree_clone.CloneSpec]") -> List[str]:
    """Delete the ``??`` files a ``temp`` checkout's copy brought from the
    source (th-a0dbf0 m-29807427): a test run there must see the commit, not
    the source's work in progress. Run for a ``clone:`` block only -- a
    ``create:`` hook decides what it brings (claunch-7rmck: the gitignored
    build sources), and ``git worktree add`` brings no ``??`` file. Listed by ``git ls-files --others
    --exclude-standard`` (ignored files stay: build caches); the paths the
    clone spec declares as ``junctions`` or ``plain_copy`` and everything
    below a link are kept, and the deletion is
    :func:`worktree_remove.delete_entries` -- a link removed as itself, never
    followed; no ``git clean``. Answers the warning that counts them."""
    from . import worktree_remove

    done = _git(["ls-files", "--others", "--exclude-standard", "-z"], cwd=str(dest))
    if done.returncode != 0:
        return [f"temp: could not list untracked files: {(done.stderr or '').strip()}"]
    rels = [r for r in (done.stdout or "").split("\0") if r]
    if not rels:
        return []
    declared = []
    if spec is not None:
        for entry in list(spec.junctions) + list(spec.plain_copy):
            if isinstance(entry, dict) and entry.get("path"):
                declared.append(Path(str(entry["path"])).as_posix().strip("/"))
    kept = [r for r in rels if any(r == d or r.startswith(d + "/") for d in declared)]
    out = worktree_remove.delete_entries(dest, [r for r in rels if r not in kept])
    skipped = len(kept) + len(out["skipped"])
    note = (f"temp: deleted {len(out['removed'])} untracked file(s) the copy brought"
            + (f"; kept {skipped} (declared junction/plain_copy, or below a link)"
               if skipped else "")
            + (f"; {len(out['left'])} could not be deleted (first: {out['left'][0]})"
               if out["left"] else ""))
    return [note]


def _steps_for(spec: "worktree_clone.CloneSpec", purpose: str) -> List[dict]:
    return [s for s in spec.post_steps
            if purpose in (s.get("purposes") or DEFAULT_STEP_PURPOSES)]


def _make_cloned(root: Path, dest: Path, name: str, cfg: WorktreeConfig,
                 choice: "worktree_clone.Choice", record: dict, *, start: str,
                 detach: bool, reused_branch: bool) -> None:
    """``clone:`` order (I14): ``worktree add [--no-checkout]`` -> clone() ->
    (cow/full_copy) the source index copied over the new one -> ``read-tree
    -mu HEAD`` when the new HEAD is another commit than the source's
    (ue-setup compared branch names; at one commit the only difference is
    the source's staged changes, which :func:`_post_check` puts back to
    HEAD) -> ``checkout -f`` when that fails. Fills ``record``; a failed copy
    leaves the checkout in place and raises with its path."""
    spec = cfg.spec
    assert spec is not None
    _worktree_add(root, dest, name, start=start, detach=detach,
                  reused_branch=reused_branch, no_checkout=not choice.checkout)
    try:
        res = worktree_clone.clone(root, dest, spec, choice=choice)
    except worktree_clone.CloneError as exc:
        res = worktree_clone.CloneResult(choice.method, choice.why, error=str(exc))
    record.update({"why": res.why, "total": res.total, "cow": res.cow,
                   "fallback": res.fallback, "errors": res.errors})
    record["warnings"].extend(res.warnings)
    if res.error:
        record["error"] = f"copy failed: {res.error}"
        raise WorktreeError(f"{record['error']} -- the checkout at {dest} is left in place "
                            "(registered, owner recorded) for removal")
    if choice.method == worktree_clone.GIT:
        return
    source_admin, new_admin = _git_admin(root), _admin_dir(dest)
    copied = False
    if source_admin is not None and new_admin is not None and (source_admin / "index").is_file():
        shutil.copy2(source_admin / "index", new_admin / "index")
        copied = True
    if copied and _head_commit(dest) == _head_commit(root):
        record["read_tree"] = "skipped (same commit as the source)"
        return
    # The copied index carries the source files' stat data; a copy has new
    # ctimes (git for Windows compares them), so read-tree would find every
    # entry "not uptodate" and refuse. A refresh re-reads only the files whose
    # stat differs and writes the index, never the working tree (I14).
    _git(["update-index", "-q", "--refresh"], cwd=str(dest))
    done = _git(["read-tree", "-mu", "HEAD"], cwd=str(dest))
    if done.returncode == 0:
        record["read_tree"] = "ran"
        return
    why = (done.stderr or done.stdout or "").strip()
    forced = _git(["checkout", "-f"], cwd=str(dest))
    record["read_tree"] = "failed; checkout -f"
    record["warnings"].append(
        f"read-tree -mu HEAD failed ({why}); checkout -f rewrote the tracked files, "
        "so they no longer share blocks with the source"
        + ("" if forced.returncode == 0 else
           f"; checkout -f failed too: {(forced.stderr or '').strip()}")
    )


def temp_path(root, kind: str) -> Tuple[str, dict]:
    """Where a temporary checkout of the repository at ``root`` goes, not yet
    created, and what to report of it (claunch-t9ska.3, made shared by
    claunch-t9ska.14): ``<worktrees_dir>/t/<kind>-<6 hex>``, the
    repository's own volume (a block-cloning hook works only there,
    claunch-f0rjn) and a short name (a deep path breaks MAX_PATH in a CMake
    try-compile, claunch-5psuz); ``CLAUNCH_WORKTREE_DIR`` moves it as it
    moves every checkout (I15). Temporary checkouts of ended processes are
    reaped first (:func:`worktree_remove.reap_temp`, ``cleaned``).
    ``path_len`` is for reference only: what is made below it is not known
    here.

    ``kind`` says who made it: ``c`` candidate, ``b`` base, ``l`` landing
    (milestone), ``cb`` changed_tests' base comparison, ``br`` browser_job,
    ``sr`` sync_local_master's replay, ``rs`` reposync's rebase, ``ds``
    delayed_sweep's checkout (claunch-t9ska.12)."""
    from . import worktree_remove

    root = Path(repo_root(str(root)) or root)
    cleaned = worktree_remove.reap_temp(root)
    base, _ = worktree_root(root)
    where = base / PURPOSE_DIRS[PURPOSE_TEMP]
    hide_worktrees(root)
    while True:
        path = str(where / f"{kind}-{os.urandom(3).hex()}")
        if not os.path.lexists(path):
            break
    info = {"root": str(where), "path": path, "path_len": len(path),
            **({"cleaned": cleaned} if cleaned else {})}
    return path, info


def create(root: Path, name: str, *, start: str = "", path: Optional[Path] = None,
           detach: bool = False, purpose: str = PURPOSE_SESSION,
           owner: Optional[str] = None, branch: Optional[str] = None,
           scope: Optional[str] = None, plain: bool = False,
           record: bool = True, named_path: bool = False) -> Worktree:
    """Create -- or reuse -- the worktree ``name`` of the repository at ``root``.

    Reuse is deliberate: ``--worktree=review`` a second time should return to
    that checkout with its branch and its uncommitted work intact, not fail
    because the directory is already there.

    ``start`` is where a *new* branch is cut from; empty means the
    repository's HEAD. ``root`` is the main checkout (see :func:`repo_root`),
    so HEAD is usually the trunk -- a caller that wants the branch to begin
    on its own branch, the way a stacked pull request begins on the one
    below it, names that branch here. Ignored when the branch already
    exists: a branch that has history is checked out as it stands.
    ``detach`` makes a checkout on ``start`` (or HEAD) without a branch.

    Where: ``path`` when the caller names one (never moved, I6), otherwise
    :func:`checkout_path` for ``purpose`` under :func:`worktrees_dir` (I15).
    Before anything is made the path length is checked (I16).

    How (:func:`load_config`): a ``create:`` hook runs the repository's
    command; a ``clone:`` block has claunch copy the source tree itself
    (:func:`_make_cloned`, then the ``post_steps`` for ``purpose``); neither
    is ``git worktree add``. Every new checkout is then held to its start
    commit (:func:`_post_check`, before the post steps, whose changes are
    meant), snapshotted (:func:`_snapshot`, after them) and stamped with a
    creation record (owner, purpose, method, counts, warnings, post steps,
    error) that :func:`created_mode` and ``claunch worktree info`` read.

    ``branch`` names the branch when it is not ``name`` (a scope checkout:
    directory ``scope-<id>``, branch ``scope/<id>``); ``scope`` is the scope
    id the record keeps (default ``name``). A ``temp`` checkout records the
    process that made it (pid, host, started) for :func:`worktree_remove.reap_temp`,
    which runs first and takes the temporary checkouts of processes that
    ended; the ``??`` files its copy brought are deleted
    (:func:`_clean_temp_untracked`).

    ``plain`` makes it with ``git worktree add`` whatever the repository
    declares: for a checkout that only git reads (a merge, a rebase, a test
    run that never had the hook's files), where a block clone and its post
    steps would cost minutes and give nothing. The record and the snapshot
    are written as for any other.

    ``record=False`` writes no creation record (the snapshot is still
    written): for a checkout outside ``worktrees_dir`` whose removal is judged
    by its git registration alone until it moves (claunch-t9ska.15:
    preview_land's scratch trees, test_exec's lease checkout). A ``temp``
    checkout always has one -- its reaper reads it.

    ``named_path`` says ``path`` is where a person or the milestone planner
    chose to put the checkout (I6), not a place claunch picked: the record
    keeps ``named_path`` and ``path_named`` -- the path as given, made
    absolute and normalised, no link resolved -- and
    :func:`worktree_remove.remove` takes a checkout outside
    :func:`worktrees_dir` only when it is that path (claunch-t9ska.12,
    decision m-c6758b1b). Passed by ``milestone.ensure_worktree`` (the integration
    checkout) and ``milestone.verify_checkout`` alone (a test pins the
    callers).
    """
    if purpose not in PURPOSES:
        raise WorktreeError(f"purpose must be one of {', '.join(PURPOSES)}, not {purpose!r}")
    if not record and purpose == PURPOSE_TEMP:
        raise WorktreeError("a temp checkout keeps its creation record (the temp reaper reads it)")
    keep_record = record
    if named_path and path is None:
        raise WorktreeError("named_path needs the path the caller named")
    if not name and purpose == PURPOSE_TEMP:
        name = secrets.token_hex(3)
    name = validate_name(name)
    explicit = path is not None
    location_warnings: List[str] = []
    if explicit:
        dest = base = Path(os.path.abspath(str(path)))
    else:
        base, location_warnings = worktree_root(root)
        sub = PURPOSE_DIRS.get(purpose)
        dest = base / sub / name if sub else base / name
        hide_worktrees(root)
    if dest.exists():
        if not _registered(root, dest):
            raise WorktreeError(
                f"{dest} already exists and is not a worktree of this repository"
            )
        return Worktree(
            path=dest, name=name, branch=current_branch(dest) or name, created=False,
            create_mode=created_mode(dest),
        )
    cfg = WorktreeConfig() if plain else load_config(root)
    if cfg.error:
        raise WorktreeError(cfg.error)
    warnings = list(cfg.warnings) + location_warnings
    if not explicit and base != root / WORKTREES_SUBDIR and _override_root() is not None \
            and _override_root().is_absolute():
        # <CLAUNCH_WORKTREE_DIR>/<repo name>: mark it as this repository's,
        # or move to the hashed name when another repository got there first.
        owned = _claim_repo_dir(base, root)
        if owned != base:
            dest = owned / dest.relative_to(base)
            if dest.exists():
                raise WorktreeError(f"{dest} already exists")
    # An existing branch is checked out as it stands (resuming named work); a
    # new one is cut from HEAD, or from `start` when the caller named one.
    # `git worktree add` refuses either if the branch is checked out somewhere
    # else, which is the refusal we want.
    branch_name = validate_name(branch) if branch else name
    reused_branch = not detach and _branch_exists(root, branch_name)
    warnings += check_path_length(root, dest, cfg.path_margin,
                                  ref=branch_name if reused_branch else (start or "HEAD"))
    if purpose == PURPOSE_TEMP:
        from . import worktree_remove

        for gone in worktree_remove.reap_temp(root):
            warnings.append(f"reaped the temporary checkout of an ended process: {gone}")
    choice = None
    if cfg.kind == "clone":
        assert cfg.spec is not None
        choice = worktree_clone.choose(root, dest, cfg.spec)
        if not choice.ok:
            raise WorktreeError(choice.refused)
    dest.parent.mkdir(parents=True, exist_ok=True)
    record: dict = {
        "mode": "",
        "command": [],
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "purpose": purpose,
        "owner": owner if owner is not None else request_context.getenv(SESSION_ENV, ""),
        "path_explicit": explicit,
        "warnings": warnings,
    }
    if named_path:
        record["named_path"] = True
        record["path_named"] = os.path.abspath(str(path))
    if purpose == PURPOSE_SCOPE:
        record["scope"] = scope or name
    if purpose == PURPOSE_TEMP:
        import socket

        record.update({"pid": os.getpid(), "host": socket.gethostname(), "started": time.time()})
    hook = cfg.hook
    try:
        if cfg.kind == "clone":
            assert choice is not None
            record["mode"] = choice.method
            _make_cloned(root, dest, branch_name, cfg, choice, record, start=start,
                         detach=detach, reused_branch=reused_branch)
        elif hook is not None:
            record["mode"] = creation_mode(root)["mode"]
            record["command"] = list(hook.command)
            if detach:
                # The hook contract has no detach option: it gets the commit
                # as an existing CLAUNCH_WT_BRANCH, which a hook running
                # ``git worktree add <path> <branch>`` checks out detached.
                at = _git(["rev-parse", "--verify", "--quiet", f"{start or 'HEAD'}^{{commit}}"],
                          cwd=str(root))
                if at.returncode != 0 or not (at.stdout or "").strip():
                    raise WorktreeError(f"{start or 'HEAD'} is not a commit of {root}")
                warnings.extend(_run_create_hook(root, hook, dest, at.stdout.strip(),
                                                 new_branch=False, start=""))
            else:
                warnings.extend(_run_create_hook(root, hook, dest, branch_name,
                                                 new_branch=not reused_branch, start=start))
        else:
            record["mode"] = MODE_GIT
            _worktree_add(root, dest, branch_name, start=start, detach=detach,
                          reused_branch=reused_branch, no_checkout=False)
        record["restored"], checked = _post_check(dest, revert=hook is None)
        warnings.extend(checked)
        if purpose == PURPOSE_TEMP and cfg.kind == "clone":
            # Only claunch's own copy: a create hook's untracked files are
            # what it brings in on purpose (the build's ignored sources).
            warnings.extend(_clean_temp_untracked(dest, cfg.spec))
        if cfg.kind == "clone" and cfg.spec is not None:
            outcomes = worktree_clone.run_post_steps(_steps_for(cfg.spec, purpose), root, dest)
            record["post_steps"] = [o.to_json() for o in outcomes]
            failed = [o for o in outcomes if o.status == "failed"]
            warnings.extend(f"{o.label}: {o.detail}" for o in failed)
            stopped = [o for o in failed if o.required]
            if stopped:
                record["error"] = f"required {stopped[0].label} failed: {stopped[0].detail}"
                raise WorktreeError(f"{record['error']} -- the checkout at {dest} is left "
                                    "in place (registered, owner recorded) for removal")
        entries, snap_warnings = _snapshot(dest)
        warnings.extend(snap_warnings)
        _write_snapshot(dest, entries)
        record["untracked"] = len(entries)
    except Exception as exc:
        record.setdefault("error", str(exc))
        raise
    finally:
        if not record["warnings"]:
            del record["warnings"]  # the record without warnings reads as before
        if keep_record and _admin_dir(dest) is not None:
            _write_record(dest, record)
    if not plain:  # no agent is launched in a checkout only git reads
        inherit_mcp_approval(root, dest)
    return Worktree(
        path=dest, name=name, branch=current_branch(dest) or ("" if detach else branch_name),
        created=True, create_mode=record["mode"],
        # Only a branch this call cut started at ``start``; a branch that
        # already existed was checked out as it stands (claunch-lf9ks.1.1).
        cut_from="" if reused_branch else start,
    )


def cuts_new_branch(cwd: str, name: str) -> bool:
    """Whether :func:`create` would cut a new branch of ``name`` here.

    True only when neither the checkout nor a branch of that name exists.
    Anything else is reused -- an existing checkout keeps the branch it has,
    and a branch that already exists is checked out as it stands -- so
    ``start`` is ignored, ``Worktree.cut_from`` stays empty, and no base is
    recorded for the tree (claunch-lf9ks.1.1).

    The approval card asks this before it shows a derived start, so the start
    it approves is the one the tree record will carry. It reads the
    repository from ``cwd`` and the launcher's worktree directory, the way
    :func:`create` does.
    """
    root = _known_repo_root(cwd)
    if root is None:
        return False
    try:
        name = validate_name(name)
    except WorktreeError:
        return False
    checkout = worktrees_dir(root) / name
    return not checkout.exists() and not _branch_exists(root, name)


def inherit_mcp_approval(root: Path, path: Path) -> None:
    """Carry ``root``'s approved ``.mcp.json`` servers into the new worktree.

    A project's MCP servers are declared in the repository's ``.mcp.json``,
    and Claude Code resolves that file from the repository -- so a worktree
    inherits the *declaration* without holding a copy. The *approval* does
    not travel with it: the answer to "New MCP server found in this project"
    is recorded per directory, in that directory's
    ``.claude/settings.local.json``. A fresh worktree is a fresh directory,
    so the question is asked again, every time.

    Asked of whom, is the problem. An agent launched into a worktree meets
    that modal on its first screen and cannot answer it -- the one question
    in the launch path with nobody able to reply. Carrying the answer over is
    not a new trust decision either; the person already made it in the
    checkout this worktree was cut from, for the very same ``.mcp.json``.

    So exactly the answer is copied, and only where there is one to copy:

    - the ``enabledMcpjsonServers`` list alone, never the rest of the file
      (permissions and env live there too, and inheriting those silently
      would leave nobody able to say what a worktree is running under);
    - never ``enableAllProjectMcpServers``, which answers for servers the
      person has not seen;
    - nothing at all when ``root`` has no approval recorded -- inventing one
      *would* be a new decision;
    - nothing when the worktree already has a settings file, which is where
      a reused checkout's own answers live.

    Failure here is not worth a failed launch: the worst case is the modal
    the person was already getting, so an unreadable or unwritable settings
    file leaves the worktree as ``git worktree add`` made it.
    """
    try:
        doc = json.loads((root / LOCAL_SETTINGS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    approved = doc.get(MCP_APPROVAL_KEY) if isinstance(doc, dict) else None
    if not isinstance(approved, list):
        return
    names = [server for server in approved if isinstance(server, str) and server]
    if not names:
        return
    target = path / LOCAL_SETTINGS
    if target.exists():
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps({MCP_APPROVAL_KEY: names}, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        return



# --------------------------------------------------------------------------- #
# reading a repository
# --------------------------------------------------------------------------- #
def branches(cwd: str) -> List[str]:
    """Local branch names of ``cwd``'s repository, most recently committed first.

    The order is the useful one for a picker: whatever the person has been
    working on is near the top, and ``master`` stays findable by typing 'm'.
    """
    root = repo_root(cwd)
    if root is None:
        return []
    done = _git(
        ["for-each-ref", "--format=%(refname:short)", "--sort=-committerdate",
         "refs/heads"],
        cwd=str(root),
    )
    if done.returncode != 0:
        return []
    return [line.strip() for line in (done.stdout or "").splitlines() if line.strip()]


def existing(cwd: str) -> List[str]:
    """Launcher worktrees of ``cwd``'s repository, by name.

    What the pickers offer beside "make a new one", because reuse is the
    common case a *name* exists for: naming the same worktree twice returns
    to that checkout with its branch and its work intact, and remembering
    which names are taken is exactly what a list is for.
    """
    root = repo_root(cwd)
    return [name for name, _ in _existing_paths(root)] if root else []


def _existing_paths(root: Path) -> List[tuple]:
    """``(name, absolute path)`` of every launcher worktree of ``root``.

    The path is what lets a picker say which *session* sits in a checkout:
    a session record carries its directory, not the worktree name, so the
    two are joined on the path.
    """
    base = worktrees_dir(root)
    done = _git(["worktree", "list", "--porcelain"], cwd=str(root))
    if done.returncode != 0:
        return []
    pairs: List[tuple] = []
    for line in (done.stdout or "").splitlines():
        if not line.startswith("worktree "):
            continue
        path = os.path.abspath(line[len("worktree "):].strip())
        try:
            rel = os.path.relpath(path, str(base))
        except ValueError:  # a different drive on Windows
            continue
        if rel.startswith("..") or rel == ".":
            continue
        pairs.append((rel.replace(os.sep, "/"), path))
    return pairs


def _existing_branches(root: Path) -> dict:
    """``name -> branch`` of every launcher worktree of ``root`` ("" when
    detached), read off the same porcelain listing as :func:`_existing_paths`
    -- one git process however many checkouts there are."""
    base = worktrees_dir(root)
    done = _git(["worktree", "list", "--porcelain"], cwd=str(root))
    if done.returncode != 0:
        return {}
    out: dict = {}
    name = None
    for line in (done.stdout or "").splitlines():
        if line.startswith("worktree "):
            path = os.path.abspath(line[len("worktree "):].strip())
            try:
                rel = os.path.relpath(path, str(base))
            except ValueError:  # a different drive on Windows
                rel = ".."
            name = (None if rel.startswith("..") or rel == "."
                    else rel.replace(os.sep, "/"))
            if name is not None:
                out[name] = ""
        elif line.startswith("branch refs/heads/") and name is not None:
            out[name] = line[len("branch refs/heads/"):].strip()
    return out


def info(cwd: str) -> dict:
    """Everything a worktree picker needs about ``cwd``, in one answer.

    One call because it is one round trip when the asker is not on this
    machine: the web UI and the ``spawn`` form are describing the *daemon's*
    filesystem, and three endpoints for "is it a repo, what is it on, what is
    beside it" would be three chances to answer from three different states.
    """
    root = repo_root(cwd)
    if root is None:
        return {"repo": False, "root": "", "branch": "", "branches": [],
                "worktrees": [], "paths": {}, "worktree_branches": {},
                "root_branch": "", "create": None}
    pairs = _existing_paths(root)
    return {
        "repo": True,
        "root": str(root),
        "branch": current_branch(Path(cwd)),
        # What the main checkout is on: where a new worktree starts when no
        # branch_from is given (create() cuts from the root's HEAD), which is
        # not always the trunk and not always ``branch`` above.
        "root_branch": current_branch(root),
        "branches": branches(cwd),
        "worktrees": [name for name, _ in pairs],
        # name -> absolute path, so a picker can join a session's cwd to the
        # checkout it sits in ("reuse s123's worktree").
        "paths": dict(pairs),
        # name -> the branch checked out there ("" when detached), so a
        # "branch from" picker can say what a new checkout would start on.
        "worktree_branches": _existing_branches(root),
        # How a new checkout would be made -- copy-on-write or a bare
        # `git worktree add` -- so the picker can say so before it is made.
        "create": creation_mode(root),
    }


def is_dirty(path: Path) -> bool:
    """Whether ``path`` has uncommitted changes to *tracked* files.

    Untracked files are not counted, because a rebase does not care about
    them -- and refusing a launch over a stray build artefact would be a
    refusal nobody could act on.
    """
    done = _git(["status", "--porcelain", "--untracked-files=no"], cwd=str(path))
    if done.returncode != 0:
        return False
    return bool((done.stdout or "").strip())


def rebase(wt: "Worktree", base: str) -> "Worktree":
    """Bring a reused checkout up to date with ``base``, or refuse the launch.

    Reuse is the whole point of naming a worktree, and a checkout you come
    back to a day later is a day behind whatever it was cut from. So the
    reused case gets the offer the fresh case does not need: rebase onto the
    branch this one is a branch *of* -- ``master`` for a launch from the main
    checkout, the parent's own branch for a child.

    **A failure here fails the launch, and leaves nothing behind.** An agent
    started in a half-rebased checkout is worse than one that never started:
    the conflict is not its work, the branch is not in a state it can commit
    from, and it would spend its first turn on a mess it did not make and
    cannot explain. Uncommitted work is refused *before* anything is run
    (there is no safe automatic answer to it), and a conflict aborts the
    rebase before it raises, so "nothing happened" is literally true and the
    checkout is exactly as it was found.

    Local by design: no fetch, no pull. The base is a branch of this
    repository as it stands on this machine, which is what "rebase onto
    master" means when you type it yourself.
    """
    if not base:
        return wt
    if is_dirty(wt.path):
        raise WorktreeError(
            f"worktree {wt.name!r} has uncommitted changes, so it cannot be "
            f"rebased onto {base!r} -- commit or stash them in {wt.path} and "
            "launch again (or launch without the update)"
        )
    if _git(["rev-parse", "--verify", "--quiet", base], cwd=str(wt.path)).returncode != 0:
        raise WorktreeError(
            f"no branch {base!r} in this repository to rebase {wt.name!r} onto"
        )
    done = _git(["rebase", base], cwd=str(wt.path))
    if done.returncode != 0:
        # Back out of the rebase git left half-applied, so the refusal really
        # does leave the checkout untouched.
        _git(["rebase", "--abort"], cwd=str(wt.path))
        detail = (done.stderr or done.stdout or "").strip().splitlines()
        raise WorktreeError(
            f"rebasing worktree {wt.name!r} onto {base!r} failed, so nothing "
            f"was started (the rebase was aborted and {wt.path} is as it was): "
            + (detail[-1] if detail else "git rebase reported no reason")
        )
    return Worktree(
        path=wt.path, name=wt.name, branch=current_branch(wt.path) or wt.branch,
        created=wt.created, rebased=base, create_mode=wt.create_mode,
        cut_from=wt.cut_from,
    )

# --------------------------------------------------------------------------- #
# deciding
# --------------------------------------------------------------------------- #
def interactive() -> bool:
    """Whether there is a *person* who can be asked a question right now.

    A tty is necessary and not sufficient. Every managed session runs on a
    PTY, so an agent's stdin is a terminal by every test Python can make --
    and a prompt printed into one is not answered, it hangs the launch until
    somebody notices. ``$CLAUNCH_SESSION`` is what distinguishes them, and the
    same check keeps the daemon, the web UI and any script out of the question
    too: none of them set it, but none of them have a tty either.
    """
    if request_context.getenv(SESSION_ENV):
        return False
    try:
        # ``sys.stdin is None`` is checked here rather than left to the
        # AttributeError below: that except exists for closed or replaced
        # streams, and a missing stdin is a different fact about the process.
        return bool(
            sys.stdin is not None
            and sys.stdin.isatty()
            and sys.stderr.isatty()
        )
    except (AttributeError, ValueError, OSError):
        # A closed or replaced stream (pytest's capture, a service manager)
        # is not a person either.
        return False


def _ask(root: Path) -> Optional[str]:
    """Ask whether to branch off, and under what name. ``None`` = stay put."""
    suggestion = default_name()
    how = creation_mode(root)
    print(f"new worktrees of {root.name}: "
          f"{MODE_WORDS.get(how['mode'], how['mode'])}: {how['summary']}",
          file=sys.stderr)
    try:
        answer = input(
            f"create a git worktree for this launch, so it does not share "
            f"{root.name} with other agents? [y/N]: "
        ).strip().lower()
    except EOFError:
        return None
    if answer not in ("y", "yes"):
        return None
    while True:
        try:
            raw = input(f"worktree name [{suggestion}]: ").strip()
        except EOFError:
            return suggestion
        if not raw:
            return suggestion
        try:
            return validate_name(raw)
        except WorktreeError as exc:
            print(f"  {exc}", file=sys.stderr)


def resolve(
    cwd: str,
    choice: Choice,
    *,
    resuming: bool = False,
    rebase_onto: str = "",
    branch_from: str = "",
    cut_from: str = "",
) -> Optional[Worktree]:
    """Turn a ``--worktree`` answer -- and maybe a question -- into a checkout.

    Returns the worktree to launch in, or ``None`` to stay in ``cwd``. Raises
    only when a worktree was *asked for* and could not be made: an unanswered
    question never fails a launch.

    ``rebase_onto`` puts the checkout ON that branch: a *reused* one is
    rebased onto it before the agent is let into it (see :func:`rebase`),
    and a *new* one is cut from it instead of from HEAD -- so a nested
    worker's branch can begin on its parent's branch rather than on the
    trunk, the way a stacked pull request begins on the one below it. A new
    branch has nothing to replay, so no rebase runs and ``rebased`` stays
    empty. A rebase that cannot be done cleanly fails the launch, which is
    the same rule a worktree that cannot be made already follows.

    ``branch_from`` is the one-meaning spelling of the second half: where a
    *new* checkout starts -- a branch, a commit, or the name of another
    worktree (which starts it on whatever that worktree has checked out; see
    :func:`start_point`). It refuses a name that already exists, because an
    existing checkout keeps the branch it has and would silently ignore the
    answer, and it refuses ``rebase_onto`` beside it: one launch either
    starts a new branch somewhere or brings a reused one up to date, and the
    two fields are those two questions (see :func:`_checkout`).

    ``cut_from`` is a default for the same question ``rebase_onto`` answers,
    for a caller that could only *derive* the start rather than being told it
    (a spawn that passes its parent's own branch, see
    :func:`claude_launcher.spawn.stack_base`). It applies only when a **new**
    branch is cut: a reused checkout keeps its branch and is not rebased, so
    a guess never moves work that already exists. An explicit
    ``rebase_onto`` or ``branch_from`` wins over it.

    ``resuming`` says the launch opens an existing conversation
    (``--resume``, ``--continue``, ``--session-id``). Claude Code keeps
    transcripts **per working directory**, so a conversation resumed in a
    checkout that has never been worked in resolves to nothing -- bare
    ``--resume`` opens an empty picker and ``--resume <uuid>`` finds no such
    conversation. A *new* worktree and a resume are therefore contradictory,
    and the question is not even worth asking: ``claunch run nc --resume``
    means "carry on where I was", which is this directory.

    An *existing* worktree is a different matter and stays allowed. It has a
    history of its own, so ``--worktree=review --resume`` is the useful thing
    it looks like: go back to that checkout and carry on the work done there.
    """
    if choice is NEVER or choice is False:
        return None
    explicit = choice is not ASK
    root = repo_root(cwd)
    if root is None:
        if explicit:
            raise WorktreeError(
                f"{cwd} is not inside a git repository, so there is nothing "
                "to make a worktree of"
            )
        return None
    if explicit:
        name = validate_name(str(choice)) if choice else default_name()
        if resuming and not (worktrees_dir(root) / name).exists():
            raise WorktreeError(
                f"worktree {name!r} does not exist yet, and a resumed "
                "conversation cannot be opened in a new one: claude keeps "
                "transcripts per working directory, so a fresh checkout has "
                "none to resume. Name a worktree that already exists, or drop "
                "the resume and start a conversation there"
            )
        return _checkout(root, name, rebase_onto=rebase_onto,
                         branch_from=branch_from, cut_from=cut_from)
    if resuming:
        # Nothing to ask: the answer that a resume implies is "here".
        return None
    if not interactive():
        return None
    chosen = _ask(root)
    return (
        _checkout(root, chosen, rebase_onto=rebase_onto,
                  branch_from=branch_from, cut_from=cut_from)
        if chosen
        else None
    )


def start_point(root: Path, ref: str) -> str:
    """What ``branch_from`` names, in the spelling ``git worktree add`` takes.

    A launcher worktree's name is read as that checkout: its branch, or its
    commit when it is on a detached HEAD. Anything else has to be a branch
    or commit of this repository. A worktree wins over a branch of the same
    name, because naming a checkout is what the picker offers -- and its
    branch is normally that same name anyway (:func:`create`).

    Only what is *committed* there is carried: uncommitted changes in the
    other checkout stay where they are.
    """
    ref = (ref or "").strip()
    try:
        path = worktrees_dir(root) / validate_name(ref)
    except WorktreeError:
        path = None
    if path is not None and path.exists() and _registered(root, path):
        branch = current_branch(path)
        if branch:
            return branch
        done = _git(["rev-parse", "HEAD"], cwd=str(path), timeout=_READ_TIMEOUT)
        if done.returncode == 0 and (done.stdout or "").strip():
            return (done.stdout or "").strip()
    if _git(
        ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=str(root)
    ).returncode != 0:
        raise WorktreeError(
            f"nothing named {ref!r} to branch from: it is no worktree, branch "
            "or commit of this repository"
        )
    return ref


def _checkout(
    root: Path, name: str, *, rebase_onto: str = "", branch_from: str = "",
    cut_from: str = "",
) -> Worktree:
    """Make or reuse the worktree ``name``, answering at most one of the two
    branch questions.

    | field         | new worktree                 | existing worktree        |
    |---------------|------------------------------|--------------------------|
    | ``branch_from`` | starts the branch there    | refused (it has a branch)|
    | ``rebase_onto`` | starts the branch there (*) | rebased onto it         |
    | ``cut_from``    | starts the branch there     | ignored                 |

    (*) kept for the callers that already spell a stacked child's start this
    way (``spawn`` with ``rebase_onto: <parent>-stack``). Both fields at once
    is refused rather than ranked: the pair asks two different things of one
    checkout, and whichever was dropped would be dropped without a word.

    ``cut_from`` is a derived default, so it asks for nothing from a checkout
    that already exists: ``create`` ignores ``start`` when it reuses a branch,
    and no rebase runs here. That is what keeps a spawn that only inferred a
    start from moving work someone else already has.
    """
    if not branch_from:
        return _updated(create(root, name, start=rebase_onto or cut_from), rebase_onto)
    if rebase_onto:
        raise WorktreeError(
            f"branch_from ({branch_from!r}) and rebase_onto ({rebase_onto!r}) "
            "were both given: branch_from is where a NEW worktree starts, "
            "rebase_onto brings an EXISTING one up to date -- send one"
        )
    name = validate_name(name)
    if (worktrees_dir(root) / name).exists() or _branch_exists(root, name):
        raise WorktreeError(
            f"worktree or branch {name!r} already exists, so it cannot be "
            f"branched from {branch_from!r}: an existing checkout keeps its "
            "own branch. Pick a new name, or reuse it and use rebase_onto to "
            "bring it up to date"
        )
    wt = create(root, name, start=start_point(root, branch_from))
    return Worktree(
        path=wt.path, name=wt.name, branch=wt.branch, created=wt.created,
        branched_from=branch_from, create_mode=wt.create_mode,
        cut_from=wt.cut_from,
    )


def _updated(wt: Worktree, base: str) -> Worktree:
    """Rebase a reused checkout onto ``base``; a fresh one was cut from it."""
    return wt if wt.created or not base else rebase(wt, base)


def announce(wt: Optional[Worktree], stream=None) -> None:
    """Report where the launch is going, once, on stderr."""
    if wt is None:
        return
    verb = "created" if wt.created else "reusing"
    if wt.rebased:
        verb = f"reusing (rebased onto {wt.rebased})"
    if wt.branched_from:
        verb = f"created (branched from {wt.branched_from})"
    how = MODE_WORDS.get(wt.create_mode, "")
    print(
        f"{verb} worktree {wt.name!r} on branch {wt.branch!r}"
        f"{f' [{how}]' if how else ''}: {wt.path}",
        file=stream or sys.stderr,
    )


#: How :func:`announce` and the wizard name a creation mode. The cow-unavailable case says
#: what it cost, since that is the one a person did not mean to get.
MODE_WORDS = {
    MODE_GIT: "git worktree add",
    MODE_HOOK: "create hook",
    MODE_COW: "copy-on-write",
    MODE_FULL_COPY: "full copy: no block cloning",
    MODE_COW_UNAVAILABLE: "full copy: copy-on-write unavailable",
    MODE_INVALID: "create config error",
}
