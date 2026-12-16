"""Deleting a daemon-owned tree without following a link (claunch-t9ska.13).

A session's directory, its scratch and the folders under it can hold a link
a person or an agent made -- ``scratch/scope-<id>`` as a junction to a
registered worktree on another drive was the case that started this
(th-a0dbf0). ``shutil.rmtree`` declines to enter a junction on Windows today,
but the epic's rule (m-150dcc52 item 3) is that no deletion rests on that.

:func:`remove_tree` judges ``path`` with :func:`worktree_clone.links.classify`
(lstat only): a link is removed as itself, a real directory goes through
:func:`worktree_remove.delete_directory` -- the walk ``claunch worktree
remove`` uses, which removes every link it meets as a link, enters only a real
directory, and stops at a directory that resolves outside ``path``.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from ..worktree_clone import links

log = logging.getLogger(__name__)


def remove_tree(path, *, what: str = "") -> dict:
    """Delete ``path`` and everything under it, links as themselves.

    Answers ``{"removed": bool, "left": [...], "links": [...], "reason"}``
    (``links``: the links removed). Never raises for what will not go: the
    leftovers are logged under ``what`` and reported, as ``rmtree(...,
    ignore_errors=True)`` callers expected."""
    from .. import worktree_remove

    path = os.fspath(path)
    kind = links.classify(path)
    if kind == links.MISSING:
        return {"removed": True, "left": [], "links": [], "reason": ""}
    try:
        if kind in (links.DIR_LINK, links.FILE_LINK):
            links.remove_link(path)
            done = {"removed": True, "left": [], "links": [path], "reason": ""}
        elif kind == links.FILE:
            os.unlink(path)
            done = {"removed": True, "left": [], "links": [], "reason": ""}
        else:
            done = worktree_remove.delete_directory(path)
    except OSError as exc:
        done = {"removed": False, "left": [path], "links": [], "reason": str(exc)}
    if done["links"]:
        log.info("%s: removed %d link(s) under %s as links, targets kept: %s",
                 what or "delete", len(done["links"]), path, done["links"][:5])
    if not done["removed"]:
        log.warning("%s: part of %s stayed in place (%s; first: %s)", what or "delete",
                    path, done["reason"] or "open file or permissions",
                    (done["left"] or ["?"])[0])
    return done


def exists(path) -> bool:
    """Whether anything is at ``path``, a dangling link included."""
    return links.classify(Path(path)) != links.MISSING
