"""Checkout slots of a pool worker (claunch-i5bqz.41).

A lease used to get a new detached worktree and a setup from nothing, and
both were removed when it ended. A slot is a checkout that stays: one
directory per workspace and number under ``<launcher home>/worker/slots``.
A lease takes a free slot, sets it to the lease's commit and runs setup only
when the stamp the last setup left no longer holds.

* Exclusion: a slot's ``lock`` file is held exclusively by the lease that uses
  it, with the file-lock functions ``tree_setup`` already has (``flock``,
  ``LockFileEx`` on Windows), so two leases -- or two worker processes --
  never share a slot. The lock is a file beside the checkout and not the
  checkout's git directory (``tree_setup.LOCK``) because that directory does
  not exist before the worktree does and goes with it.
* Reset: ``git checkout --detach -f <sha>`` and ``git clean -fdx`` keeping the
  environment directories (``tree_setup.ENV_DIRS``, at any depth). The tree
  hash is then compared with the lease's, as before.
* Stamp: ``tree_setup``'s (input file hashes, platform, environment
  directories) plus the plan's steps -- a workspace ``setup`` setting changes
  the plan without touching a file -- and ``env_paths``: every ``.venv`` and
  ``node_modules`` that existed after setup, at any depth, because
  ``tree_setup`` only looks at the top level and an npm workspace builds
  nested ones.
* A slot that cannot be reset or removed (Windows refuses to delete a file a
  process that has ended still maps) is marked discarded and left; the lease
  goes on in the next slot, and the next ``worker run`` tries to remove it.
* Last use (claunch-f4ucp): the file ``used`` beside ``lock`` holds the time
  (epoch seconds) a lease last took or gave back the slot. A free slot unused
  for ``slot_idle_days`` is removed (:func:`prune_idle`, at ``worker run``
  start and after a lease gives its slot back), and while the slots volume
  has less free disk than ``min_free_disk_mb`` free slots are removed oldest
  use first (:func:`prune_for_disk`) before the worker refuses a lease. A
  slot made before the stamp existed is dated by the newest mtime of its
  directory, ``lock`` and ``checkout``. Both go through :func:`_remove_free`:
  a slot whose lock is held is never removed. Inside one worker process the
  removal and :func:`acquire`'s lock probe share :data:`_GUARD`, so the
  moment :func:`_remove_free` lets its probe lock go no lease can take the
  slot it is about to remove; two worker processes on one slots root are
  not guarded against that, as before for :func:`remove_workspace`.
* A failure that repeats (claunch-efwmg): the same error, with the slot's own
  path and number taken out (:func:`error_key`), ``repeat`` times in one
  acquisition ends it with :class:`CheckoutFailed` -- a checkout that fails
  the same way in a second slot fails the same way in every slot (an LFS
  smudge that cannot fetch an object discarded 31 slots of one lease).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Callable, List, Optional, Tuple

from . import config, pool_setup, reposync, test_exec, tree_setup

#: ``job.origin.by`` of a baseline job (``daemon/pool_baseline.ORIGIN_BY``).
#: A baseline records the failures a platform has at the master tip and every
#: later verdict there excuses them, so it runs in a checkout nothing has
#: touched.
BASELINE_BY = "pool-baseline"
LOCK = "lock"
DISCARDED = "discarded"
#: Last use of the slot, epoch seconds (claunch-f4ucp).
USED = "used"
CHECKOUT = "checkout"
#: Slots a workspace may hold; far more than a worker's budget.
MAX_SLOTS = 64

Say = Callable[[str], None]

#: Held by :func:`acquire` around its lock probe and by the pruning functions
#: from a slot's probe to the end of its removal (claunch-f4ucp).
_GUARD = threading.RLock()


#: How many times one acquisition may fail with the same error before it
#: stops (claunch-efwmg); a lease's ``job.checkout_repeat`` overrides it.
CHECKOUT_REPEAT = 2


class SlotError(RuntimeError):
    """No slot could be made ready."""


class CheckoutFailed(SlotError):
    """The same error made ``attempts`` slots in a row fail (claunch-efwmg):
    another slot would fail the same way. ``error`` is its first line."""

    def __init__(self, error: str, attempts: int) -> None:
        super().__init__(f"checkout failed {attempts} time(s) with the same error: {error}")
        self.error = error
        self.attempts = attempts


def first_line(text: str) -> str:
    """The first line of ``text`` that is not blank, cut at 400 characters."""
    for line in str(text).splitlines():
        if line.strip():
            return line.strip()[:400]
    return ""


def error_key(text: str, slot_dir: Path) -> str:
    """``text``'s first line with the slot's own directory taken out, in any
    spelling git or Windows gives it (either slash, any case), so two slots
    failing the same way give the same key."""
    line = first_line(text)
    spellings = {str(slot_dir), slot_dir.as_posix(), str(slot_dir).replace("\\", "/")}
    for spelling in sorted(spellings, key=len, reverse=True):
        line = re.sub(re.escape(spelling), "<slot>", line, flags=re.IGNORECASE)
    return line


def slots_root() -> Path:
    return config.launcher_home() / "worker" / "slots"


def safe_name(workspace: str) -> str:
    """A directory name for a workspace name (the daemon's names are plain,
    the worker's own are whatever the person typed)."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", workspace) or "_"


def is_baseline(job: dict) -> bool:
    return str((job.get("origin") or {}).get("by") or "") == BASELINE_BY


@dataclass
class Slot:
    workspace: str
    number: int
    dir: Path
    handle: Optional[BinaryIO] = None
    created: bool = False
    #: Set by the lease when the environment in the slot may no longer be
    #: what setup built (the run was cut short).
    dirty: bool = False
    facts: dict = field(default_factory=dict)

    @property
    def checkout(self) -> Path:
        return self.dir / CHECKOUT


# ---- the slot's checkout ---------------------------------------------------- #

log = logging.getLogger(__name__)


def _common_dir(path: Path) -> Optional[Path]:
    try:
        out = reposync.git(str(path), "rev-parse", "--git-common-dir")
    except reposync.SyncError:
        return None
    p = Path(out)
    return (p if p.is_absolute() else path / p).resolve()


def _is_worktree_of(checkout: Path, repo: str) -> bool:
    if not (checkout / ".git").exists():
        return False
    mine, theirs = _common_dir(checkout), _common_dir(Path(repo))
    return mine is not None and mine == theirs


def _remove_tree(path: Path) -> bool:
    """Remove a directory; False when something stays (Windows keeps a file
    a process still maps). Retries briefly where that is common. The walk is
    :func:`worktree_remove.delete_directory` (claunch-t9ska.3): a link inside
    goes as itself, never followed; a directory that is itself a checkout
    (its own ``.git``) is refused and stays. The walk never enters a linked
    worktree (claunch-t9ska.12): the slot's own ``checkout`` goes first as
    a worktree (:func:`_remove_slot_checkout`); any other stays."""
    from . import worktree_remove
    from .worktree_clone import links

    for _ in range(25 if os.name == "nt" else 1):
        done = worktree_remove.delete_directory(path)
        if done.get("nested"):
            if not _remove_slot_checkout(path, done["nested"]):
                return False  # a worktree stays inside: refused, not held
            done = worktree_remove.delete_directory(path)
            if done.get("nested"):
                return False
        if not os.path.lexists(path):
            return True
        if links.classify(path) != links.DIR or links.classify(path / ".git") != links.MISSING:
            return False  # refused, not held: waiting changes nothing
        time.sleep(0.2)
    return not os.path.lexists(path)


def _remove_slot_checkout(slot_dir: Path, nested: List[str]) -> bool:
    """Take ``<slot_dir>/checkout`` as the worktree it is when the walk left
    it (``nested``): :func:`worktree_remove.remove` in its own repository,
    changes discarded (a slot's checkout is reset with ``clean -fdx`` too).
    True when it went. Only the slot's own checkout; nothing else nested."""
    from . import worktree_remove

    checkout = slot_dir / CHECKOUT
    want = os.path.normcase(os.path.abspath(str(checkout)))
    others = [p for p in nested if os.path.normcase(os.path.abspath(p)) != want]
    if others:
        log.warning("%s stays: it holds a worktree that is not the slot's checkout: %s",
                    slot_dir, ", ".join(others))
        return False
    common = _common_dir(checkout)
    if common is None or common.name != ".git":
        log.warning("%s stays: its checkout names no repository to remove it from", slot_dir)
        return False
    done = worktree_remove.remove(str(common.parent), checkout, explicit=True, force=True)
    if done["state"] != worktree_remove.REMOVED:
        log.warning("%s stays: its checkout was %s (%s): %s", slot_dir, done["state"],
                    done["code"], done["reason"])
        return False
    return True


def _remove_foreign(checkout: Path) -> bool:
    """Remove a slot checkout that is not of the slot's repository: a
    checkout of another clone through that clone's removal
    (:func:`worktree_remove.remove`, changes discarded, a link inside as
    itself), a leftover directory through the walk."""
    from . import worktree_remove
    from .worktree_clone import links

    if links.classify(checkout) == links.DIR and \
            links.classify(checkout / ".git") != links.MISSING:
        common = _common_dir(checkout)
        if common is not None and common.name == ".git":
            worktree_remove.remove(str(common.parent), checkout, explicit=True, force=True)
        if not os.path.lexists(checkout):
            return True
    return _remove_tree(checkout)


def _reset(checkout: Path, sha: str) -> None:
    git = reposync.git
    git(str(checkout), "checkout", "--detach", "-f", sha, timeout=test_exec.GIT_TIMEOUT)
    clean = ["clean", "-fdx"]
    for name in tree_setup.ENV_DIRS:
        clean += ["-e", name]
    git(str(checkout), *clean, timeout=test_exec.GIT_TIMEOUT)


def _discard(slot: Slot, why: str, say: Say) -> None:
    say(f"slot {slot.number} is discarded: {why}")
    try:
        (slot.dir / DISCARDED).write_text(why[-400:], encoding="utf-8")
    except OSError:
        pass
    release_lock(slot)
    _try_remove(slot.dir, say)


def _try_remove(slot_dir: Path, say: Say) -> bool:
    """Remove a slot directory, then the worktree registration it leaves in
    its repository (the repository is read from the checkout before it goes)."""
    common = _common_dir(slot_dir / CHECKOUT) if (slot_dir / CHECKOUT).exists() else None
    gone = _remove_tree(slot_dir)
    if common is not None:
        os_run(["git", "-C", str(common), "worktree", "prune"])
    if not gone:
        say(f"{slot_dir} could not be removed; the next worker start tries again")
    return gone


def os_run(argv: List[str]) -> None:
    try:
        subprocess.run(argv, capture_output=True, timeout=test_exec.GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        pass


# ---- acquire and release ---------------------------------------------------- #

def release_lock(slot: Slot) -> None:
    tree_setup.release(slot.handle)
    slot.handle = None


def _lock(slot_dir: Path) -> Optional[BinaryIO]:
    slot_dir.mkdir(parents=True, exist_ok=True)
    handle = tree_setup._open(slot_dir / LOCK)
    if tree_setup._lock(handle, True, block=False):
        return handle
    handle.close()
    return None


def acquire(workspace: str, repo: str, sha: str, say: Say, *,
            root: Optional[Path] = None, repeat: int = CHECKOUT_REPEAT) -> Slot:
    """The lowest-numbered free slot of ``workspace``, set to ``sha``.

    A slot that is in use is passed over. One that cannot be made ready is
    discarded and the next number tried; ``SlotError`` when no slot works,
    :class:`CheckoutFailed` as soon as ``repeat`` slots failed with the same
    error (claunch-efwmg)."""
    base = (root or slots_root()) / safe_name(workspace)
    repeat = max(1, int(repeat))
    seen: dict = {}
    for number in range(1, MAX_SLOTS + 1):
        slot_dir = base / str(number)
        with _GUARD:
            handle = _lock(slot_dir)
        if handle is None:
            continue
        slot = Slot(workspace, number, slot_dir, handle)
        if (slot_dir / DISCARDED).exists():
            release_lock(slot)
            with _GUARD:
                if not _try_remove(slot_dir, say):
                    continue
                handle = _lock(slot_dir)
            if handle is None:
                continue
            slot.handle = handle
        try:
            checkout = slot.checkout
            if checkout.exists() and not _is_worktree_of(checkout, repo):
                say(f"slot {number}: {checkout} is not a worktree of {repo}; recreating it")
                if not _remove_foreign(checkout):
                    raise OSError(f"{checkout} could not be removed")
            if not checkout.exists():
                os_run(["git", "-C", repo, "worktree", "prune"])
                say(f"worktree create (git worktree add) --detach {checkout} {sha[:12]}")
                test_exec.add_detached(repo, checkout, sha)
                slot.created = True
            else:
                say(f"$ git -C {checkout} checkout --detach -f {sha[:12]} && git clean -fdx "
                    + " ".join(f"-e {n}" for n in tree_setup.ENV_DIRS))
                _reset(checkout, sha)
        except (OSError, reposync.SyncError, RuntimeError) as exc:
            _discard(slot, str(exc), say)
            key = error_key(str(exc), slot_dir)
            seen[key] = seen.get(key, 0) + 1
            if seen[key] >= repeat:
                say(f"the same error in {seen[key]} slot(s); no more slots are tried")
                raise CheckoutFailed(first_line(str(exc)), seen[key]) from None
            continue
        mark_used(slot_dir)
        return slot
    raise SlotError(f"no checkout slot of workspace {workspace!r} could be made ready")


def release(slot: Slot, say: Say) -> None:
    """Give the slot back. One whose run was cut short is removed, so the
    next lease builds it from nothing."""
    if slot.dirty:
        release_lock(slot)
        with _GUARD:
            _try_remove(slot.dir, say)
        return
    mark_used(slot.dir)
    release_lock(slot)


def mark_used(slot_dir: Path, now: Optional[float] = None) -> None:
    """Record that a lease took or gave back the slot now."""
    try:
        (slot_dir / USED).write_text(f"{time.time() if now is None else now:.0f}\n",
                                     encoding="utf-8")
    except OSError as exc:
        log.debug("%s: last use not recorded: %s", slot_dir, exc)


def last_used(slot_dir: Path) -> float:
    """When a lease last took or gave back the slot (epoch seconds): the
    ``used`` stamp, else the newest mtime of the slot directory, its ``lock``
    and its ``checkout`` (a slot from before the stamp); 0 when none is
    readable."""
    try:
        return float((slot_dir / USED).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pass
    times = []
    for p in (slot_dir, slot_dir / LOCK, slot_dir / CHECKOUT):
        with contextlib.suppress(OSError):
            times.append(os.stat(p, follow_symlinks=False).st_mtime)
    return max(times, default=0.0)


# ---- the stamp --------------------------------------------------------------- #

def env_paths(tree: Path) -> List[str]:
    """Every environment directory under ``tree``, at any depth, relative."""
    found: List[str] = []
    for dirpath, dirnames, _ in os.walk(tree):
        keep = []
        for name in dirnames:
            if name in tree_setup.ENV_DIRS:
                found.append((Path(dirpath) / name).relative_to(tree).as_posix())
            elif name != ".git":
                keep.append(name)
        dirnames[:] = keep
    return sorted(found)


def plan_doc(plan: pool_setup.Plan) -> dict:
    return {"source": plan.source, "steps": [s.text for s in plan.steps]}


def stamp_path(checkout: Path) -> Optional[Path]:
    try:
        return Path(reposync.git(str(checkout), "rev-parse", "--absolute-git-dir")) \
            / tree_setup.STAMP
    except reposync.SyncError:
        return None


def why_setup(stamp: Optional[dict], fp: dict, plan: pool_setup.Plan, tree: Path) -> Optional[str]:
    """Why setup has to run, or None when the stamp still holds: ``no stamp``,
    ``platform changed``, ``input files changed``, ``plan changed``,
    ``environment directory missing``."""
    if stamp is None or stamp.get("version") != fp["version"]:
        return "no stamp"
    if stamp.get("os") != fp["os"]:
        return "platform changed"
    if stamp.get("files") != fp["files"]:
        return "input files changed"
    if stamp.get("plan") != plan_doc(plan):
        return "plan changed"
    for rel in stamp.get("env_paths") or []:
        if not (tree / rel).is_dir():
            return "environment directory missing"
    return None


# ---- clean-up ---------------------------------------------------------------- #

def _slot_dirs(base: Path) -> List[Path]:
    try:
        return sorted((p for p in base.iterdir() if p.is_dir()), key=lambda p: p.name)
    except OSError:
        return []


def _remove_free(slot_dir: Path, say: Say) -> bool:
    """Remove a slot nobody holds; False when it is in use or stays."""
    with _GUARD:
        handle = _lock(slot_dir)
        if handle is None:
            return False
        tree_setup.release(handle)
        return _try_remove(slot_dir, say)


def remove_workspace(workspace: str, say: Say, *, root: Optional[Path] = None) -> int:
    """Remove the slots of a workspace that is no longer configured; the
    number removed. A slot in use stays (its lease removes nothing, the next
    ``prune`` does)."""
    base = (root or slots_root()) / safe_name(workspace)
    removed = sum(1 for d in _slot_dirs(base) if _remove_free(d, say))
    with contextlib.suppress(OSError):
        base.rmdir()
    return removed


def prune(configured: List[str], say: Say, *, root: Optional[Path] = None) -> int:
    """At ``worker run`` start: remove the slots of workspaces the worker no
    longer has and every slot marked discarded; the number removed."""
    top = root or slots_root()
    keep = {safe_name(n) for n in configured}
    removed = 0
    for ws_dir in _slot_dirs(top):
        for slot_dir in _slot_dirs(ws_dir):
            if ws_dir.name not in keep or (slot_dir / DISCARDED).exists():
                removed += 1 if _remove_free(slot_dir, say) else 0
        with contextlib.suppress(OSError):
            ws_dir.rmdir()
    return removed



# ---- idle slots and free disk (claunch-f4ucp) -------------------------------- #

def disk_free(root: Optional[Path] = None) -> Tuple[Optional[float], str]:
    """Free disk in MiB on the volume holding the slots root, and that
    volume's drive (``C:\\``) or mount point; ``(None, "")`` when it cannot be
    measured. The root need not exist yet: its nearest existing parent is
    measured."""
    path = Path(os.path.abspath(str(root or slots_root())))
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        free = shutil.disk_usage(str(probe)).free / (1024 * 1024)
    except OSError:
        return None, ""
    return free, volume_of(probe)


def volume_of(path: Path) -> str:
    """The drive (``C:\\``) of a Windows path, else the mount point above it."""
    drive = os.path.splitdrive(str(path))[0]
    if drive:
        return drive + "\\"
    probe = path
    while not os.path.ismount(str(probe)) and probe.parent != probe:
        probe = probe.parent
    return str(probe)


def _all_slots(top: Path) -> List[Path]:
    return [slot_dir for ws_dir in _slot_dirs(top) for slot_dir in _slot_dirs(ws_dir)]


def _when(at: float) -> str:
    if at <= 0:
        return "unknown"
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def prune_idle(days: float, say: Say, *, root: Optional[Path] = None,
               now: Optional[float] = None) -> List[Path]:
    """Remove the free slots no lease has taken or given back for ``days``
    days; the slots removed. ``days`` 0 removes nothing. A slot in use stays."""
    if not days or days <= 0:
        return []
    top = root or slots_root()
    cutoff = (time.time() if now is None else now) - days * 86400
    removed: List[Path] = []
    for slot_dir in _all_slots(top):
        used = last_used(slot_dir)
        if used >= cutoff:
            continue
        if _remove_free(slot_dir, say):
            say(f"removed idle slot {slot_dir} (last used {_when(used)}, "
                f"unused for more than {days:g} days)")
            removed.append(slot_dir)
    for ws_dir in _slot_dirs(top):
        with contextlib.suppress(OSError):
            ws_dir.rmdir()
    return removed


def prune_for_disk(need_mb: float, say: Say, *, root: Optional[Path] = None,
                   free: Optional[Callable[[], Optional[float]]] = None) -> List[Path]:
    """Remove free slots, oldest use first, until the slots volume has
    ``need_mb`` free; the slots removed. Stops early when nothing free is
    left. A slot in use stays. ``free`` measures the volume in MiB (default
    :func:`disk_free`)."""
    top = root or slots_root()
    measure = free or (lambda: disk_free(top)[0])
    removed: List[Path] = []
    before = measure()
    if before is None or need_mb <= 0 or before >= need_mb:
        return removed
    for slot_dir in sorted(_all_slots(top), key=last_used):
        used = last_used(slot_dir)
        if not _remove_free(slot_dir, say):
            continue
        after = measure()
        freed = "" if after is None or before is None else f", {after - before:.0f} MB freed"
        say(f"removed slot {slot_dir} for free disk (last used {_when(used)}{freed}; "
            f"{'?' if after is None else f'{after:.0f}'} MB free, needs {need_mb:.0f} MB)")
        removed.append(slot_dir)
        before = after
        if after is None or after >= need_mb:
            break
    for ws_dir in _slot_dirs(top):
        with contextlib.suppress(OSError):
            ws_dir.rmdir()
    return removed
