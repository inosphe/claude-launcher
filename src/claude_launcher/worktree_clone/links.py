"""Links and the git-mode copy of untracked and ignored files.

The link rule (one rule for spec ``junctions`` in every mode and for links
met while copying in git mode):

* A directory a worktree shares with the source is a **junction** on
  Windows (no admin right needed, like ``mklink /J``) and a **symlink**
  elsewhere, always to an absolute target. A junction cannot point at a
  file: on Windows a file target is reported and skipped.
* A link found in the source is re-created as a link with the same target,
  never followed or copied through -- even when it points back into the
  source (what ``robocopy /SJ /SL`` and the block-clone engine do). A
  Windows symlink needs the symlink right; without it the link is reported
  and skipped.
* The copy never overwrites a file the checkout already put there
  (``robocopy /XC /XN /XO``).
"""

from __future__ import annotations

import os
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .spec import Excludes

IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003  # a junction
IO_REPARSE_TAG_SYMLINK = 0xA000000C      # a symbolic link
FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
FILE_ATTRIBUTE_DIRECTORY = getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0x10)

# The link tests below are public: worktree removal (claunch-t9ska c) imports
# them so a delete never goes through a link into its target. They read only
# ``os.lstat`` -- the entry itself -- and never a call that follows a link
# (``os.path.isdir``, ``Path.is_dir()``, ``os.stat``).

DIR_LINK, FILE_LINK, DIR, FILE, MISSING = "dir_link", "file_link", "dir", "file", "missing"
KINDS = (DIR_LINK, FILE_LINK, DIR, FILE, MISSING)


def classify(p: Path | str, st: os.stat_result | None = None) -> str:
    """What ``p`` is, from ``os.lstat`` alone (``st``: an lstat result to
    judge instead of reading one):

    * ``"dir_link"`` -- a link removed with ``os.rmdir``: on Windows any
      reparse point that is a directory entry (a junction, a directory
      symlink, and every other tag -- OneDrive placeholders, deduplicated
      files, ... -- so an unknown tag is never walked into);
    * ``"file_link"`` -- a link removed with ``os.unlink``: on Windows a
      reparse point that is a file entry. On POSIX a symlink to a directory
      is a ``file_link`` too: there every symlink, whatever it points at, is
      removed with ``os.unlink`` (``rmdir`` would refuse it);
    * ``"dir"`` -- a real directory (safe to walk into);
    * ``"file"`` -- anything else that exists (regular file, fifo, ...);
    * ``"missing"`` -- nothing there (a dangling link is a link, not missing).
    """
    if st is None:
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            return MISSING
        except NotADirectoryError:
            return MISSING
    attrs = getattr(st, "st_file_attributes", None)
    if attrs is not None and attrs & FILE_ATTRIBUTE_REPARSE_POINT:
        return DIR_LINK if attrs & FILE_ATTRIBUTE_DIRECTORY else FILE_LINK
    if stat.S_ISLNK(st.st_mode):
        if attrs is not None:  # Windows without the attribute: judge by the entry kind
            return DIR_LINK if attrs & FILE_ATTRIBUTE_DIRECTORY else FILE_LINK
        return FILE_LINK
    if stat.S_ISDIR(st.st_mode):
        return DIR
    return FILE


def is_link(p: Path | str) -> bool:
    """Symlink, junction or any other reparse point, without following it."""
    return classify(p) in (DIR_LINK, FILE_LINK)


def is_junction(p: Path | str) -> bool:
    """A Windows junction (mount point reparse tag), without following it."""
    try:
        return getattr(os.lstat(p), "st_reparse_tag", 0) == IO_REPARSE_TAG_MOUNT_POINT
    except OSError:
        return False


def remove_link(p: Path | str) -> None:
    """Remove the link ``p`` itself; its target and the target's contents
    stay. A ``dir_link`` (junction, Windows directory symlink, other
    directory reparse point) goes with ``os.rmdir``, which removes only the
    entry; a ``file_link`` with ``os.unlink``. Raises ``ValueError`` and
    removes nothing when ``p`` is not a link; OSError when removal fails."""
    kind = classify(p)
    if kind == DIR_LINK:
        os.rmdir(p)
    elif kind == FILE_LINK:
        os.unlink(p)
    else:
        raise ValueError(f"not a link ({kind}), refusing to remove: {p}")


def link_target(p: Path) -> str | None:
    """Where a link points, as stored (``\\\\?\\`` dropped); ``None`` if unreadable."""
    try:
        t = os.readlink(p)
    except (OSError, ValueError):
        return None
    for prefix in ("\\\\?\\UNC\\", "\\\\?\\", "\\??\\"):
        if t.startswith(prefix):
            return ("\\\\" + t[len(prefix):]) if prefix.endswith("UNC\\") else t[len(prefix):]
    return t


def make_dir_link(target: Path | str, dst: Path, *, windows: bool | None = None) -> None:
    """``dst`` -> the directory ``target``: a junction on Windows, a symlink
    elsewhere. Raises OSError."""
    windows = (os.name == "nt") if windows is None else windows
    dst.parent.mkdir(parents=True, exist_ok=True)
    if windows:
        import _winapi

        _winapi.CreateJunction(str(Path(target).absolute()), str(dst))
    else:
        os.symlink(str(target), str(dst), target_is_directory=True)


def copy_link(src: Path, dst: Path) -> None:
    """Re-create the link ``src`` at ``dst`` with the same target. Raises OSError."""
    target = link_target(src)
    if target is None:
        raise OSError(f"cannot read the link {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt" and is_junction(src):
        import _winapi

        _winapi.CreateJunction(target, str(dst))
        return
    os.symlink(target, str(dst), target_is_directory=classify(src) == DIR_LINK)


@dataclass
class CopyStats:
    entries: int = 0
    copied: int = 0
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _copy_file(src: Path, dst: Path, stats: CopyStats, rel: str) -> None:
    if os.path.lexists(dst):
        return  # the checkout put it there
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    except OSError as e:
        stats.errors.append(f"{rel}: {e}")


def _copy_any_link(src: Path, dst: Path, stats: CopyStats, rel: str) -> None:
    if os.path.lexists(dst):
        return
    try:
        copy_link(src, dst)
        stats.copied += 1
    except OSError as e:
        stats.errors.append(f"{rel}: link not re-created ({e})")


def _copy_tree(src: Path, dst: Path, rel: str, ex: Excludes, stats: CopyStats) -> None:
    try:
        children = list(os.scandir(src))
    except OSError as e:
        stats.errors.append(f"{rel}: {e}")
        return
    dst.mkdir(parents=True, exist_ok=True)
    for c in children:
        crel = f"{rel}/{c.name}"
        cs, cd = Path(c.path), dst / c.name
        kind = classify(cs)
        if kind in (DIR_LINK, FILE_LINK):
            if ex.name_hit(c.name) or ex.path_hit(crel):
                continue
            _copy_any_link(cs, cd, stats, crel)
        elif kind == DIR:
            if ex.name_hit(c.name) or ex.path_hit(crel):
                continue
            _copy_tree(cs, cd, crel, ex, stats)
        elif kind == FILE and not ex.path_hit(crel):
            _copy_file(cs, cd, stats, crel)


def copy_untracked(src_root: Path, dst_root: Path, entries: list[str], ex: Excludes,
                   log: Callable[[str], None] = lambda s: None) -> CopyStats:
    """Copy ``entries`` (``git ls-files --others --directory`` output, posix,
    directories ending in ``/``) from ``src_root`` to ``dst_root``, skipping
    excluded names and paths at any depth, re-creating links as links, never
    overwriting."""
    stats = CopyStats(entries=len(entries))
    for entry in entries:
        rel = entry.rstrip("/")
        if not rel:
            continue
        if ex.skips(rel):
            stats.skipped.append(rel)
            continue
        src, dst = src_root / rel, dst_root / rel
        kind = classify(src)
        if kind in (DIR_LINK, FILE_LINK):
            _copy_any_link(src, dst, stats, rel)
        elif kind == DIR:
            before = len(stats.errors)
            _copy_tree(src, dst, rel, ex, stats)
            if len(stats.errors) == before:
                stats.copied += 1
        elif kind == FILE:
            before = len(stats.errors)
            _copy_file(src, dst, stats, rel)
            if len(stats.errors) == before:
                stats.copied += 1
    for s in stats.skipped:
        log(f"    [-] {s}")
    return stats


def link_on_path(root: Path, rel: str) -> Path | None:
    """The first link among ``root/rel`` and its ancestors below ``root``
    (``root`` itself is not checked), or None. Anything written at
    ``root/rel`` would go through that link into its target."""
    p = root
    for part in Path(rel).parts:
        p = p / part
        if is_link(p):
            return p
    return None


def copy_plain(src: Path, dst: Path, exclude: list[str]) -> None:
    """``plain_copy``: copy the tree ``src`` to ``dst``, leaving out directories
    named in ``exclude`` (``robocopy /E /XD names``) and overwriting files.
    Links are re-created as links, never walked into (``shutil.copytree``
    walks into junctions). Raises OSError."""
    names = {str(e) for e in exclude}
    if is_link(dst):
        # Writing here would land in the link's target (the source, or a tree
        # shared with it). The caller checks the ancestors (link_on_path).
        return
    kind = classify(src)
    if kind in (DIR_LINK, FILE_LINK):
        if not os.path.lexists(dst):
            copy_link(src, dst)
        return
    if kind != DIR:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return
    dst.mkdir(parents=True, exist_ok=True)
    for c in os.scandir(src):
        cs, cd = Path(c.path), dst / c.name
        ck = classify(cs)
        if ck == DIR and c.name in names:
            continue
        copy_plain(cs, cd, exclude)
