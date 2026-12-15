"""Which clone method a new checkout gets, and why.

* ``cow`` -- Windows, source and destination on one ReFS volume: the
  working tree is block-cloned by the engine (``cow-worktree.ps1``).
* ``full_copy`` -- the spec allows it (``allow_full_copy``) where block
  cloning is not possible: the same engine copies every file. Windows only.
* ``git`` -- everything else: the caller's ``git worktree add`` checks the
  tracked files out and :func:`..clone` copies the source's untracked and
  ignored files. Always announced with a warning.

``require_cow`` turns the two full-copy outcomes (``git``, ``full_copy``)
into a refusal (I7): :class:`Choice` then has ``refused`` set and the caller
must not create anything.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

COW, FULL_COPY, GIT = "cow", "full_copy", "git"
METHODS = (COW, FULL_COPY, GIT)


@dataclass(frozen=True)
class Volume:
    root: str  # e.g. "F:\\"; "" when unknown
    fs: str    # e.g. "ReFS", "NTFS"; "" when unknown


def _existing(path: Path) -> Path:
    """``path`` or its nearest existing parent (the destination does not exist yet)."""
    p = Path(os.path.abspath(path))
    while not p.exists() and p.parent != p:
        p = p.parent
    return p


def volume_of(path: Path) -> Volume:
    """Mount point and file system of the volume holding ``path`` (Windows;
    elsewhere unknown)."""
    if os.name != "nt":
        return Volume("", "")
    try:
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        vol = ctypes.create_unicode_buffer(261)
        if not k32.GetVolumePathNameW(str(_existing(path)), vol, len(vol)):
            return Volume("", "")
        fs = ctypes.create_unicode_buffer(261)
        if not k32.GetVolumeInformationW(vol.value, None, 0, None, None, None, fs, len(fs)):
            return Volume(vol.value, "")
        return Volume(vol.value, fs.value)
    except (OSError, AttributeError, ValueError):
        return Volume("", "")


@dataclass(frozen=True)
class Choice:
    method: str          # cow | full_copy | git; the method a refusal would have fallen back to
    why: str
    warning: str = ""    # set for git mode, and for a full copy that cannot happen
    refused: str = ""    # set when require_cow forbids the method: create nothing

    @property
    def ok(self) -> bool:
        return not self.refused

    @property
    def checkout(self) -> bool:
        """Whether the caller's ``git worktree add`` checks files out
        (git mode) or must pass ``--no-checkout`` (the engine fills the tree)."""
        return self.method == GIT


def choose(source: Path, dest: Path, *, allow_full_copy: bool = False, require_cow: bool = False,
           windows: bool | None = None,
           volume: Callable[[Path], Volume] = volume_of) -> Choice:
    windows = (os.name == "nt") if windows is None else windows
    if not windows:
        why = "not Windows (block cloning is a Windows ReFS feature)"
        warn = f"git mode: {why}"
        if allow_full_copy:
            warn += "; a full copy needs the Windows engine and is not done"
        return _refuse(Choice(GIT, why, warn), require_cow)
    src, dst = volume(source), volume(dest)
    if src.fs == "ReFS" and src.root and src.root.lower() == dst.root.lower():
        return Choice(COW, f"{src.root} is ReFS")
    if src.root.lower() != dst.root.lower():
        why = f"source ({src.root or '?'}) and destination ({dst.root or '?'}) are on different volumes"
    else:
        why = f"{src.root} is {src.fs or 'an unknown file system'}, not ReFS"
    if allow_full_copy:
        return _refuse(Choice(FULL_COPY, why), require_cow)
    return _refuse(Choice(GIT, why, f"git mode: no block cloning, {why}"), require_cow)


def _refuse(choice: Choice, require_cow: bool) -> Choice:
    if not require_cow:
        return choice
    return Choice(choice.method, choice.why, "",
                  f"require_cow: no block cloning ({choice.why}); a {choice.method} copy is not made")
