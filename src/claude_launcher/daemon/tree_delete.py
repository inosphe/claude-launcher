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

    Answers ``{"removed": bool, "left": [...], "links": [...], "kept_clones":
    [...], "reason"}`` (``links``: the links removed; ``kept_clones``:
    nested git clones left whole with their work, claunch-t9ska.19). Never
    raises for what will not go: the
    leftovers are logged under ``what`` and reported, as ``rmtree(...,
    ignore_errors=True)`` callers expected."""
    from .. import worktree_remove

    path = os.fspath(path)
    kind = links.classify(path)
    if kind == links.MISSING:
        return {"removed": True, "left": [], "links": [], "kept_clones": [], "reason": ""}
    try:
        if kind in (links.DIR_LINK, links.FILE_LINK):
            links.remove_link(path)
            done = {"removed": True, "left": [], "links": [path], "kept_clones": [],
                    "reason": ""}
        elif kind == links.FILE:
            os.unlink(path)
            done = {"removed": True, "left": [], "links": [], "kept_clones": [], "reason": ""}
        else:
            done = worktree_remove.delete_directory(path)
            done.setdefault("kept_clones", [])
    except OSError as exc:
        done = {"removed": False, "left": [path], "links": [], "kept_clones": [],
                "reason": str(exc)}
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


# -- registered worktrees inside a session tree (claunch-t9ska.17) -----------

#: How deep :func:`may_hold_worktree` looks below the top, and how many
#: entries it reads before it answers "maybe": the archive asks it on the
#: event loop, where a full walk of a session tree once held the daemon for
#: 6.768s (claunch-4p0st.1.1.1). A worktree sits at ``scratch/scope-<id>``
#: (depth 2) or ``scratch/delayed-sweep-<id>/<n>/checkout`` (depth 4).
SHALLOW_DEPTH = 4
SHALLOW_ENTRIES = 1000

#: Why a worktree found in a session tree stayed (the ``code`` of a kept
#: row): its own :func:`worktree_remove.remove` answer code, or one of these.
UNPUSHED, NO_REPO, BACKREF = "unpushed", "no_repo", "backref"


def _linked_worktree(directory: str) -> bool:
    """``directory`` is a linked worktree: :func:`worktree_remove.linked_checkout`,
    the same test the deletion walk stops at (claunch-t9ska.12)."""
    from .. import worktree_remove

    return worktree_remove.linked_checkout(directory)


def may_hold_worktree(top) -> bool:
    """Whether ``top`` may hold a linked worktree: a bounded look (at most
    :data:`SHALLOW_DEPTH` levels, :data:`SHALLOW_ENTRIES` entries) for one
    (:func:`_linked_worktree`), links not followed. ``True`` also when either
    bound is hit with directories left unread (deeper than the depth, or past
    the entry count) -- the caller then takes the careful path."""
    seen = 0
    level = [os.fspath(top)]
    for _depth in range(SHALLOW_DEPTH + 1):
        nxt = []
        for directory in level:
            if _linked_worktree(directory):
                return True
            try:
                names = os.listdir(directory)
            except OSError:
                continue
            for name in names:
                seen += 1
                if seen > SHALLOW_ENTRIES:
                    return True
                path = os.path.join(directory, name)
                if name != ".git" and links.classify(path) == links.DIR:
                    nxt.append(path)
        level = nxt
        if not level:
            return False
    # Directories below the bound were not looked into: unknown, which is
    # "may hold one" -- the careful path keeps what a wrong "no" would move
    # (s1433-bl @6493a5686).
    return True


def may_hold_clone(top) -> bool:
    """Whether ``top`` may hold a nested git clone -- a directory below it
    whose ``.git`` is a directory: a bounded look like
    :func:`may_hold_worktree` (at most :data:`SHALLOW_DEPTH` levels,
    :data:`SHALLOW_ENTRIES` entries), links not followed. ``True`` also at
    either bound, with directories left unread: the caller then takes the
    careful path (claunch-t9ska.19)."""
    seen = 0
    level = [os.fspath(top)]
    for _depth in range(SHALLOW_DEPTH + 1):
        nxt = []
        for directory in level:
            try:
                names = os.listdir(directory)
            except OSError:
                continue
            for name in names:
                seen += 1
                if seen > SHALLOW_ENTRIES:
                    return True
                path = os.path.join(directory, name)
                if links.classify(path) != links.DIR:
                    continue
                if name == ".git":
                    return True
                nxt.append(path)
        level = nxt
        if not level:
            return False
    return True


def kept_clones(top) -> list:
    """Nested git clones under ``top`` the deletion walk would keep
    (``worktree_remove.clone_verdict``): a read-only look, links not
    followed, not descending into a linked worktree or a kept clone. Rows
    ``{"path", "state": "kept", "code", "reason", "kind": "clone"}``,
    sorted by path. :func:`remove_tree` answers the same rows in
    ``kept_clones`` when it deletes."""
    from .. import worktree_remove

    found = []
    stack = [os.fspath(top)]
    while stack:
        directory = stack.pop()
        if links.classify(os.path.join(directory, ".git")) == links.DIR:
            code, why = worktree_remove.clone_verdict(directory, top)
            if code:
                found.append({"path": directory, "state": "kept", "code": code,
                              "reason": why, "kind": "clone"})
                continue
        if worktree_remove.linked_checkout(directory):
            continue
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            path = os.path.join(directory, name)
            if name != ".git" and links.classify(path) == links.DIR:
                stack.append(path)
    return sorted(found, key=lambda row: row["path"])


def find_worktrees(top) -> list:
    """Every linked worktree under ``top`` (``top`` included; see
    :func:`_linked_worktree`), found without following a link and without
    descending into one it found."""
    found = []
    stack = [os.fspath(top)]
    while stack:
        directory = stack.pop()
        if _linked_worktree(directory):
            found.append(directory)
            continue
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            path = os.path.join(directory, name)
            if links.classify(path) == links.DIR:
                stack.append(path)
    return sorted(found)


def _key(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def back_reference(directory: str) -> str:
    """Why the admin of the worktree candidate ``directory`` does not name
    it back, ``""`` when it does: its ``gitdir`` file read (a relative one
    taken from the admin directory, ``--relative-paths``) and compared with
    ``directory/.git`` as written -- normalised, no link resolved. git
    writes the resolved path, so a checkout reached through a junction does
    not match: it is kept and reported, never deleted (s1433 msg-6d3f77a9)."""
    dotgit = os.path.join(directory, ".git")
    try:
        with open(dotgit, "r", encoding="utf-8", errors="replace") as fh:
            admin = fh.read(4096).strip()[len("gitdir:"):].strip()
        if not os.path.isabs(admin):
            admin = os.path.join(directory, admin)
        with open(os.path.join(admin, "gitdir"), "r", encoding="utf-8",
                  errors="replace") as fh:
            back = fh.read(4096).strip()
    except OSError as exc:
        return f"its admin's back reference cannot be read: {exc}"
    if not back:
        return "its admin's back reference is empty"
    if not os.path.isabs(back):
        back = os.path.join(admin, back)
    if _key(back) != _key(dotgit):
        return (f"its admin names {os.path.normpath(back)}, not this path (moved, copied, "
                "or reached through a link): left for a person")
    return ""


def _git(cwd: str, *args: str):
    import subprocess

    return subprocess.run(["git", "--no-optional-locks", "-C", cwd, *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=60)


def _repo_root(path: str) -> str:
    """The main checkout of the repository ``path`` is a worktree of."""
    done = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common = (done.stdout or "").strip()
    if done.returncode or not common:
        return ""
    common_path = Path(common)
    return str(common_path.parent if common_path.name == ".git" else common_path)


def _pushed(path: str) -> bool:
    """Whether the checkout's HEAD is reachable from a remote-tracking ref."""
    done = _git(path, "branch", "-r", "--contains", "HEAD")
    return done.returncode == 0 and bool((done.stdout or "").strip())


#: The files claunch's own worktree creation writes into a checkout
#: (claunch-ef0q8). A worktree of a session's own repository -- the
#: repository sits inside the tree being deleted and has no remote outside
#: it -- may go with that tree when these are its only untracked files, or
#: when the checkout itself sits at a strict pytest basetemp artifact path
#: (:func:`_may_let_go`).
CLAUDE_CREATED_FILES = (".claunch/worktree.yaml", ".cow-worktree-spec.yaml")


def _session_own_repo(root: str, top) -> bool:
    """Whether ``root`` is a session's own repository for the deletion of
    ``top`` (claunch-ef0q8): ``root`` is inside ``top`` as written (links
    not resolved) and its remotes are none or every one inside ``top`` (a
    remote URL outside, or a config that cannot be read, is not the
    session's own)."""
    from .. import worktree_remove

    if not top or not root:
        return False
    written = worktree_remove._as_written(top)
    if not worktree_remove._under(root, written):
        return False
    urls = worktree_remove._remote_urls(os.path.join(root, ".git"))
    if urls is None:
        return False
    return all(not worktree_remove._remote_is_outside(u, root, written) for u in urls)


def _may_let_go(path: str, top) -> bool:
    """Whether a worktree of a session's own repository may go with the tree
    (claunch-ef0q8, s1433 msg-9737cb3fe9c6): no tracked change, and its
    untracked files are either claunch's own (:data:`CLAUDE_CREATED_FILES`)
    or the checkout itself sits at a strict pytest basetemp artifact path
    (:func:`worktree_remove.strict_pytest_artifact`; the mktemp widening
    does not count here). Anything else -- a tracked change anywhere, or an
    untracked file outside those shapes -- keeps it."""
    from .. import worktree_remove

    tracked, untracked, error = worktree_remove._status(Path(path))
    if error or tracked:
        return False
    if worktree_remove.strict_pytest_artifact(path, top):
        return True
    return all(rel in CLAUDE_CREATED_FILES for rel in untracked)


def remove_worktree(path: str, session: str, top=None) -> dict:
    """Take one linked worktree found in ``session``'s tree through
    :func:`worktree_remove.remove` -- changes, owner and links judged there.
    One whose admin does not name it back stays (``backref``, see
    :func:`back_reference`). Another session's checkout stays (``session``
    is passed); one with no
    owner record goes only when its HEAD is on a remote as well
    (``unpushed`` otherwise): a commit only it holds is never lost.

    A worktree of a session's own repository (:func:`_session_own_repo`,
    ``top`` given) goes with the tree when :func:`_may_let_go`: the
    repository it belongs to is inside ``top`` and is deleted with the same
    tree (claunch-ef0q8). Any tracked change, or an untracked file outside
    claunch's own files and a strict pytest artifact path, keeps it as
    before.
    Answers ``{"path", "state", "code", "reason"}``."""
    from .. import worktree_remove

    why = back_reference(path)
    if why:
        return {"path": path, "state": "kept", "code": BACKREF, "reason": why}
    root = _repo_root(path)
    if not root:
        return {"path": path, "state": "kept", "code": NO_REPO,
                "reason": "its repository cannot be read (git rev-parse failed)"}
    own = _session_own_repo(root, top) and _may_let_go(path, top)
    if not own and not worktree_remove.owner_of(Path(path)) and not _pushed(path):
        return {"path": path, "state": "kept", "code": UNPUSHED,
                "reason": "no owner record and its HEAD is on no remote-tracking ref"}
    done = worktree_remove.remove(root, path, session=session, explicit=True, force=own)
    return {"path": path, "state": done["state"], "code": done.get("code", done["state"]),
            "reason": done.get("reason", "")}


def remove_worktrees(top, session: str) -> list:
    """:func:`remove_worktree` for every worktree :func:`find_worktrees`
    finds under ``top``; the rows of those that were not removed."""
    kept = []
    for path in find_worktrees(top):
        try:
            row = remove_worktree(path, session, top)
        except Exception as exc:  # noqa: BLE001 -- a failure keeps the tree, never raises
            row = {"path": path, "state": "kept", "code": "error", "reason": str(exc)}
        if row["state"] != "removed":
            kept.append(row)
            log.warning("session tree %s: worktree %s kept (%s: %s)", top, path,
                        row["code"], row["reason"])
    return kept


#: Beside the kept tree's own files: the paths of the last notice it caused.
NOTICE_MARK = "kept-tree-notice.txt"


def kept_digest(kept: list) -> str:
    import hashlib

    return hashlib.sha1("\n".join(sorted(r["path"] for r in kept)).encode()).hexdigest()[:12]


def first_notice(top, kept: list) -> bool:
    """Whether ``kept`` is news for the tree ``top``: not the set its last
    notice named (``top/NOTICE_MARK``). Records it when it is. A mark that
    cannot be written lets the notice go (a repeat over a silence)."""
    mark = Path(top) / NOTICE_MARK
    digest = kept_digest(kept)
    try:
        if mark.read_text(encoding="utf-8").strip() == digest:
            return False
    except OSError:
        pass
    try:
        mark.write_text(digest + "\n", encoding="utf-8")
    except OSError:
        pass
    return True


def notice_text(name: str, how: str, kept: list) -> str:
    """The notice for a person: which worktrees and nested git clones kept
    ``name``'s directory and why, at most five listed. The first line counts
    the kept rows by reason (code); a clone is listed by its path alone
    (claunch-t9ska.19)."""
    clones = [r for r in kept if r.get("kind") == "clone"]
    trees = [r for r in kept if r.get("kind") != "clone"]
    what = []
    if trees:
        what.append(f"{len(trees)} registered worktree(s)")
    if clones:
        what.append(f"{len(clones)} git clone(s) with work kept")
    counts: dict = {}
    for row in kept:
        code = str(row.get("code") or "kept")
        counts[code] = counts.get(code, 0) + 1
    breakdown = ", ".join(f"{code} {n}"
                          for code, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    # The first line carries the count per reason so the card alone tells a
    # person what needs looking at (s1433 msg-3afc62305d94).
    lines = [f"claunch daemon: {how} of {name} left its session directory in place -- "
             f"{len(kept)} kept — {breakdown}"
             + (f" ({' and '.join(what)} stayed):" if what else ":")]
    shown = 0
    for row in trees[:5]:
        lines.append(f"- {row['path']} ({row['code']}: {row['reason']})")
        shown += 1
    for row in clones[:max(0, 5 - shown)]:
        lines.append(f"- {row['path']}")
        shown += 1
    if len(kept) > shown:
        lines.append(f"- ... and {len(kept) - shown} more")
    lines.append("Check them (a kept worktree goes with `claunch worktree remove <path>` "
                 "once settled); a later archive tries again.")
    return "\n".join(lines)


def notice_hook(app):
    """The manager's ``kept_tree_hooks`` callback for this daemon: the
    session's spawn parent when it is live (through the plan outbox), else a
    notice card for the user on the session's own thread list -- the
    recipients :mod:`hold_until_clock` and :mod:`lease_clock` use. One notice
    per session and set of kept paths (the thread ``ref``)."""
    def hook(name: str, how: str, kept: list) -> None:
        from ..threads import store as thread_store

        manager = app["manager"]
        text = notice_text(name, how, kept)
        ref = f"session-tree-kept:{name}:{kept_digest(kept)}"
        parent = ""
        try:
            parent = str(getattr(manager.get(name).sdef, "parent", None) or "")
        except Exception:  # noqa: BLE001 -- the record is gone (clear --logs)
            parent = ""
        try:
            alive = parent and not getattr(manager.get(parent), "exited", True)
        except Exception:  # noqa: BLE001 -- not a session this daemon holds
            alive = False
        outbox = app.get("plan_outbox")
        if alive and outbox is not None:
            outbox.send(ref, parent, "session-tree-kept", lambda: text)
            return
        threads = app.get("threads")
        if threads is None:
            log.warning("session tree kept: nobody to tell about %s", name)
            return
        if threads.by_ref(name, ref) is not None:
            return
        tid = threads.open(name, name, "세션 디렉터리 정리 보류")["thread"]["id"]
        threads.post(name, tid, f"@{thread_store.USER} {text}", ref=ref)

    return hook
