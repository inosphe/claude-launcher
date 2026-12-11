"""The tree-write guard: node entry and node exit (claunch-fnu6g D).

Two checks run on a node whose effects write the working tree
(:func:`~.ir.writes_tree`) or that makes its own tree
(:data:`~.ir.EFFECT_GIT_WORKTREE`).

**Entry** (:func:`entry_refusal`). A linked worktree is written by the
session recorded as its owner, or by a session holding a co-writer grant
(D). The main checkout has no owner, so the ownership check skips it (D9)
and only the session's ro/rw applies. A co-writer does not commit or change
branches (D6). Nothing is refused before *this* daemon instance has run its
deploy backfill: the answer comes from the same door the run-start check
reads (:func:`~.access_gate.lookup`), and its ``enforced`` decides.

**Exit** (:func:`compare`). HEAD, the checked-out branch and the index tree
are captured when the node starts and compared when it ends (D4). Only a
change the node's declared effects do not permit is a violation:
``git.commit`` permits a new HEAD and index, ``git.branch`` a new HEAD and
branch name plus an index that materialises the new HEAD's tree (a normal
checkout rewrites the index that way, claunch-ybc28), ``git.rebase`` and
``git.merge`` HEAD and index. Uncommitted
working-tree changes are never evidence (D4' -- where a co-writer exists,
nobody can tell whose they are). A ``git.worktree`` node is exempt at entry
and must leave the tree it started in as it found it (C).

The message text is the same in both places a violation shows up: the tool
error (:attr:`.runtime.Run.deferred_error`, raised after the report is
saved) and the dashboard card (:mod:`claude_launcher.daemon.cflow2_clock`).
"""

from __future__ import annotations

import subprocess
from typing import Any, Dict, Iterable, List, Optional

from . import ir

_GIT_TIMEOUT = 10

#: Effects that permit each fact the exit comparison looks at. A rebase and
#: a merge rewrite HEAD and the index; a branch node switches HEAD and the
#: checked-out branch name, and may also rewrite the index when the result is
#: the new HEAD's tree (:func:`_branch_materialised`).
HEAD_EFFECTS = frozenset({ir.EFFECT_GIT_COMMIT, ir.EFFECT_GIT_BRANCH,
                          ir.EFFECT_GIT_REBASE, ir.EFFECT_GIT_MERGE})
BRANCH_EFFECTS = frozenset({ir.EFFECT_GIT_BRANCH})
INDEX_EFFECTS = frozenset({ir.EFFECT_GIT_COMMIT, ir.EFFECT_GIT_REBASE,
                           ir.EFFECT_GIT_MERGE})

#: The effects whose names a co-writer may not declare (D6).
CO_WRITER_FORBIDDEN = frozenset({ir.EFFECT_GIT_COMMIT, ir.EFFECT_GIT_BRANCH})


def _git(path: str, *args: str) -> Optional[str]:
    """``stdout`` of a git command, or None when it cannot answer."""
    try:
        out = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True,
                             timeout=_GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def effects_of(node: Any) -> List[str]:
    return [str(e) for e in (node.get("effects") or [])]


def _names(effects: Iterable[str]) -> List[str]:
    return [ir.effect_parts(e)[0] for e in effects]


def watches(node: Any) -> bool:
    """Whether the entry and exit checks apply to this node."""
    effects = effects_of(node)
    return any(ir.writes_tree(e) for e in effects) or ir.EFFECT_GIT_WORKTREE in effects


def snapshot(path: str) -> Dict[str, str]:
    """``{path, head, head_tree, branch, index}`` of the checkout at ``path``;
    ``{}`` outside git. ``head_tree`` is the tree of the checked-out commit
    (``""`` when it cannot be read); ``index`` is ``""`` when the index cannot
    be written to a tree (an unresolved conflict). The index is compared only
    when both sides have one. An empty ``head_tree`` is not an exemption: it
    leaves ``_branch_materialised`` false, so an index change under a
    ``git.branch`` node still counts as a violation."""
    path = str(path)
    head = _git(path, "rev-parse", "--verify", "HEAD^{commit}")
    if not head:
        return {}
    return {
        "path": _git(path, "rev-parse", "--show-toplevel") or path,
        "head": head,
        "head_tree": _git(path, "rev-parse", "--verify", "HEAD^{tree}") or "",
        "branch": _git(path, "symbolic-ref", "--quiet", "--short", "HEAD") or "",
        "index": _git(path, "write-tree") or "",
    }


def _branch_materialised(names: set, after: Dict[str, str]) -> bool:
    """Whether an index change is just a checkout materialising the new HEAD's
    tree.

    ``git switch`` rewrites the index to the tree of the commit it switches
    to, so a ``git.branch`` node that opens a branch from a base whose tree
    differs from the current one changes the index on every normal checkout
    (claunch-ybc28). That change is the checkout's own, not staged content:
    it is permitted when ``after.index`` equals ``after.head_tree``. Staging
    with ``git add`` moves the index away from HEAD's tree, and that is what
    the guard must keep seeing (the following ``git.commit`` node would
    otherwise carry the staging in).
    """
    return bool(names & BRANCH_EFFECTS and not names & INDEX_EFFECTS
                and after.get("head_tree") and after.get("index") == after.get("head_tree"))


def _short(value: str) -> str:
    return value[:12] if value else "(none)"


def compare(before: Dict[str, str], after: Dict[str, str],
            effects: Iterable[str]) -> List[str]:
    """The changes ``after`` made that ``effects`` do not permit, each as one
    ``<fact> <from> -> <to>`` line. Empty when nothing changed or the effects
    cover it."""
    if not before or not after or before.get("path") != after.get("path"):
        return []
    names = set(_names(effects))
    changes: List[str] = []
    if before.get("head") != after.get("head") and not names & HEAD_EFFECTS:
        changes.append(f"HEAD {_short(before.get('head') or '')} -> "
                       f"{_short(after.get('head') or '')}")
    if before.get("branch") != after.get("branch") and not names & BRANCH_EFFECTS:
        changes.append(f"branch {before.get('branch') or '(none)'} -> "
                       f"{after.get('branch') or '(none)'}")
    if before.get("index") and after.get("index") and before["index"] != after["index"] \
            and not names & INDEX_EFFECTS and not _branch_materialised(names, after):
        changes.append(f"index {_short(before['index'])} -> {_short(after['index'])}")
    return changes


def violation_text(node: Any, effects: Iterable[str], changes: List[str]) -> str:
    label = node.label or node.id
    declared = ", ".join(effects) or "none"
    return (f'tree change outside the node\'s effects: node "{label}" (effects: {declared}) '
            f"changed {', '.join(changes)}. A tree-write node may change only what its "
            f"effects declare (claunch-fnu6g D4).")


#: Why an entry was refused (claunch-bxqxw). The dashboard reads the kind to
#: decide what a person can do about it: an ``ro`` session is the ro/rw
#: toggle's, the two ownership kinds are the tree record's -- and only those
#: two file a request a person can approve.
REFUSED_READ_ONLY = "read-only"
REFUSED_CO_WRITER = "co-writer"
REFUSED_NOT_OWNER = "not-owner"
OWNERSHIP_REFUSALS = frozenset({REFUSED_CO_WRITER, REFUSED_NOT_OWNER})


def entry_refusal(node: Any, driver: str, cwd: str) -> Optional[str]:
    """The refusal text when this node may not start here, else None.

    None also covers the cases where nothing can be enforced: not a tree
    node, a ``git.worktree`` node (entry-exempt), outside git, the main
    checkout (D9), no tree record, and a daemon that has not run its deploy
    backfill since it started.
    """
    found = entry_check(node, driver, cwd)
    return found["message"] if found else None


def entry_check(node: Any, driver: str, cwd: str) -> Optional[Dict[str, Any]]:
    """:func:`entry_refusal` with what it was about: ``{message, reason, tree,
    owner, effects}``. ``reason`` is one of the ``REFUSED_*`` kinds; ``tree``
    and ``owner`` are empty for a read-only refusal on a tree with no record.

    Each refusal names the door that actually changes the fact it refused on
    (claunch-bxqxw): the ro/rw toggle for a read-only session, the tree
    record (take over, grant co-writer) for an ownership refusal -- the toggle
    does not touch the tree record, and naming it there sent a person and the
    agent to a lever that could not help (claunch-v3on9, claunch-5w4fg)."""
    effects = effects_of(node)
    if not watches(node):
        return None
    if ir.EFFECT_GIT_WORKTREE in effects:
        return None
    driver = str(driver or "")
    from ..daemon import tree_access
    from . import access_gate

    root = tree_access.tree_root(str(cwd))
    if not root:
        return None
    info, _why = access_gate.lookup(driver)
    if not info or not info.get("enforced"):
        return None
    label = node.label or node.id
    if info.get("access") != ir.ACCESS_RW:
        how = info.get("change") or tree_access.CHANGE_HOW
        return {"reason": REFUSED_READ_ONLY, "tree": root, "owner": "",
                "effects": list(effects),
                "message": (f'refused: node "{label}" writes the working tree '
                            f'({", ".join(effects)}) and {driver or "its driver"} is '
                            f'read-only (ro: '
                            f'{info.get("reason") or info.get("source") or "default"}). '
                            f'{how}.')}
    if not tree_access.is_linked_worktree(root):
        return None  # the main checkout has no owner: D9 leaves it to the workflow
    rec = tree_access.tree_of(str(cwd))
    if not rec:
        return None  # nothing recorded for this tree: nothing to judge by
    owner = str(rec.get("owner") or "")
    if owner and driver == owner:
        return None
    how = tree_access.TREE_CHANGE_HOW
    writers = {str(w.get("session") or "") for w in rec.get("co_writers") or []}
    if driver in writers:
        forbidden = [e for e in effects if ir.effect_parts(e)[0] in CO_WRITER_FORBIDDEN]
        if not forbidden:
            return None
        return {"reason": REFUSED_CO_WRITER, "tree": root, "owner": owner,
                "effects": list(effects),
                "message": (f'refused: node "{label}" declares {", ".join(forbidden)} and '
                            f"{driver} is a co-writer of {root}, not its owner "
                            f"({owner or 'none'}); a co-writer does not commit or change "
                            f"branches (claunch-fnu6g D6). Only the owner commits there. "
                            f"A person makes {driver} the owner of this tree (take over): "
                            f"{how}. The session's ro/rw toggle does not change "
                            f"who owns a tree.")}
    return {"reason": REFUSED_NOT_OWNER, "tree": root, "owner": owner,
            "effects": list(effects),
            "message": (f'refused: node "{label}" writes the working tree '
                        f'({", ".join(effects)}) and {driver or "its driver"} is not the '
                        f"owner of {root} (owner: {owner or 'none'}); a linked worktree is "
                        f"written by its owner or a granted co-writer (claunch-fnu6g D). "
                        f"A person makes {driver or 'it'} the owner (take over) or grants "
                        f"it co-writer on this tree: {how}. The session's ro/rw toggle "
                        f"does not change who owns a tree.")}
