"""Tree ownership, session location and session ro/rw (claunch-fnu6g A·B).

Three records, all written by the daemon and none inferred:

**Tree records** (``<daemon dir>/trees.json``) -- one per *linked* worktree,
keyed by its resolved path: ``owner`` (one session), ``co_writers`` (grants,
each with who granted it and when), and ``base_branch``/``base_commit`` for a
tree cut from another branch. The main checkout has no record: it is nobody's
(D9 -- whether a workflow may write there is the workflow's rule). A record is
written when a spawn cuts a worktree for a session or a session is created in
a linked worktree nobody owns; the deploy backfill fills the same from the
sessions alive at boot.

**Session location** (``SessionDef.location``) -- ``{path, source, at}``: the
checkout a session was created in, the worktree a spawn cut for it, or the
place a migrate moved it to. ``work_cwd`` (the transcript's last cwd) is not a
location; it only ever warns.

**Session access** -- ``ro`` or ``rw``. A person's explicit value
(``SessionDef.access``, set from the dashboard only) wins; otherwise
:func:`default_access` decides from the record: a quick-fork, a reviewer and
a coordinator (mesh role ``pm``) are ``ro``; a session with a location record
is ``rw``; a session with none is ``ro``.

A cflow v2 run that needs ``rw`` (its nodes' effects, ``cflow2/ir.py``
:func:`~claude_launcher.cflow2.ir.required_access`) is refused at start for an
``ro`` driver -- but only once *this* daemon instance has run the backfill
(:data:`STATE`), so a daemon still running the code from before this change,
or a record left on disk by an earlier boot, never turns the refusal on.

Every file here is written to a scratch file and renamed over the target
(:mod:`claude_launcher.atomic`).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .. import atomic
from . import paths

log = logging.getLogger(__name__)

RO = "ro"
RW = "rw"
ACCESS_VALUES = (RO, RW)

#: Primary mesh roles whose sessions default to ``ro`` (claunch-fnu6g B): a
#: reviewer reads another's tree, a coordinator (``pm``; ``coordinator`` is
#: its alias, daemon/mesh_roles.py) plans and hands out work. A subrole does
#: not count -- a leader holding the reviewer subrole still integrates.
RO_ROLES = frozenset({"reviewer", "pm"})

SOURCE_CREATED = "created"
SOURCE_SPAWN_WORKTREE = "spawn-worktree"
SOURCE_MIGRATE = "migrate"
SOURCE_BACKFILL = "backfill"

TREES_FILE = "trees.json"
BACKFILL_FILE = "tree-backfill.json"

#: How many daemon-write records a tree keeps. The exit guard
#: (``cflow2/tree_guard``) compares one node's entry and exit; older events
#: than this cannot describe a transition still in flight, and keeping them
#: forever would grow the record without bound.
DAEMON_WRITES_KEPT = 8

#: Where a person changes a session's access; every refusal names it.
CHANGE_HOW = ("a person sets it in the dashboard: the session's detail panel, "
              "ro/rw toggle (POST /api/sessions/<name>/access, dashboard login only)")

#: Where a person changes who may write a linked worktree (claunch-bxqxw).
#: The ro/rw toggle above does not touch the tree record, so an ownership
#: refusal names this instead: the detail panel's permissions section, whose
#: buttons call ``POST /api/trees/action``, and the request the refusal files.
TREE_CHANGE_HOW = ("a person changes it in the dashboard: the session's detail panel, "
                   "permissions section (take over / grant co-writer; "
                   "POST /api/trees/action, dashboard login only) -- the refusal also "
                   "files a request there for a person to approve")

_lock = threading.Lock()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _norm(path: str) -> str:
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(path))


def _write_json(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic.scratch(path) as tmp:
        tmp.write_text(json.dumps(doc, indent=1, ensure_ascii=False), encoding="utf-8")
        atomic.replace(tmp, path)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(atomic.read_text(path))
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------
# git facts

def _git(path: str, *args: str) -> str:
    try:
        out = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True,
                             timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def tree_root(path: str) -> str:
    """The top of the checkout ``path`` is in, or ``""`` outside git."""
    top = _git(path, "rev-parse", "--show-toplevel")
    return _norm(top) if top else ""


def is_linked_worktree(path: str) -> bool:
    """Whether ``path`` is inside a linked worktree (not the main checkout)."""
    git_dir = _git(path, "rev-parse", "--path-format=absolute", "--git-dir")
    common = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return bool(git_dir and common) and _norm(git_dir) != _norm(common)


# --------------------------------------------------------------------------
# tree records

def trees_path() -> Path:
    return paths.daemon_dir() / TREES_FILE


def load_trees() -> Dict[str, Dict[str, Any]]:
    doc = _read_json(trees_path())
    trees = doc.get("trees") if isinstance(doc, dict) else None
    return dict(trees) if isinstance(trees, dict) else {}


def _save_trees(trees: Dict[str, Dict[str, Any]]) -> None:
    _write_json(trees_path(), {"version": 1, "trees": trees})


def tree_of(path: str) -> Optional[Dict[str, Any]]:
    """The record of the linked worktree ``path`` is in, or None (no record,
    the main checkout, outside git)."""
    root = tree_root(path)
    return load_trees().get(root) if root else None


def note_daemon_write(path: str, *, session: str, what: str,
                      before: Dict[str, str], after: Dict[str, str]
                      ) -> Optional[Dict[str, Any]]:
    """Record that the daemon itself moved the checkout at ``path``.

    The D exit guard compares a node's entry and exit snapshots and reports
    what the node's effects do not permit. A forced merge or a discard from
    the merge press is the daemon's change, not the session's node, so the
    transition is written here (``from``/``to`` are the same snapshot dicts
    the guard compares) and the guard reports it as a daemon write. The
    record is durable on purpose: consuming it (below) marks it, so the same
    write cannot excuse a second, unrelated transition.
    """
    root = tree_root(path)
    if not root or not before or not after:
        return None
    with _lock:
        trees = load_trees()
        rec = trees.get(root)
        if rec is None:
            return None
        events = rec.setdefault("daemon_writes", [])
        event = {"session": session, "what": what, "at": _now(),
                 "from": dict(before), "to": dict(after), "consumed_at": None}
        events.append(event)
        del events[:-DAEMON_WRITES_KEPT]
        _save_trees(trees)
    return dict(event)


def consume_daemon_write(path: str, before: Dict[str, str],
                         after: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """The unconsumed daemon write that explains exactly this transition
    (from, to and the ref facts all equal), now marked consumed. None when
    none does -- that change is the session's and stays a violation."""
    root = tree_root(path)
    if not root or not before or not after:
        return None
    with _lock:
        trees = load_trees()
        rec = trees.get(root)
        if not rec:
            return None
        for event in rec.get("daemon_writes") or []:
            if event.get("consumed_at"):
                continue
            if event.get("from") == before and event.get("to") == after:
                event["consumed_at"] = _now()
                _save_trees(trees)
                return dict(event)
    return None


def record_owner(path: str, owner: str, *, source: str, base_branch: str = "",
                 base_commit: str = "") -> Tuple[Optional[Dict[str, Any]], str]:
    """Make ``owner`` the owner of the linked worktree at ``path``.

    Returns ``(record, outcome)``: ``recorded`` (new), ``same`` (already
    theirs), ``held`` (another session owns it -- left as it is; taking a
    tree over is a person's, claunch-fnu6g E), ``main`` (the main checkout:
    nobody's) or ``none`` (not a git checkout).
    """
    root = tree_root(path)
    if not root:
        return None, "none"
    if not is_linked_worktree(root):
        return None, "main"
    with _lock:
        trees = load_trees()
        rec = trees.get(root)
        if rec and rec.get("owner"):
            return rec, ("same" if rec["owner"] == owner else "held")
        rec = {
            "path": root,
            "owner": owner,
            "co_writers": [],
            "base_branch": base_branch or None,
            "base_commit": base_commit or None,
            "source": source,
            "at": _now(),
        }
        trees[root] = rec
        _save_trees(trees)
    return rec, "recorded"


def release_owner(owner: str, *, path: Optional[str] = None) -> List[str]:
    """Drop ``owner``'s ownership (a staged session that never started); the
    paths released. A person's take-over is :func:`take_over`, which keeps the
    record and changes whose it is (claunch-fnu6g E, D3). An owner that exits
    keeps its record: nothing on the exit path calls this."""
    gone: List[str] = []
    with _lock:
        trees = load_trees()
        for root, rec in list(trees.items()):
            if rec.get("owner") == owner and (path is None or root == tree_root(path)):
                trees.pop(root)
                gone.append(root)
        if gone:
            _save_trees(trees)
    return gone


def take_over(path: str, session: str, *, by: str) -> Optional[Dict[str, Any]]:
    """Make ``session`` the owner of the linked worktree at ``path``, taking
    it from whoever the record holds (the workspace gate's ``take over``
    answer, claunch-fnu6g E, D3).

    The engine refuses this answer to every answerer that is not a person
    (``ask option by: user``); the transfer itself is mechanical. The record
    keeps the previous owner and who made the change so the tree's history is
    readable after the hand-over. A tree with no record (the main checkout) is
    left alone and ``None`` is returned."""
    root = tree_root(path)
    with _lock:
        trees = load_trees()
        rec = trees.get(root)
        if rec is None:
            return None
        previous = str(rec.get("owner") or "")
        rec["owner"] = session
        rec["taken_over_from"] = previous
        rec["taken_over_by"] = by
        rec["taken_over_at"] = _now()
        _save_trees(trees)
    return rec


def grant_co_writer(path: str, session: str, *, by: str) -> Optional[Dict[str, Any]]:
    """Record a co-writer grant on a linked worktree that has a record (the
    workspace gate's override, claunch-fnu6g E, is the caller)."""
    root = tree_root(path)
    with _lock:
        trees = load_trees()
        rec = trees.get(root)
        if rec is None:
            return None
        writers = [w for w in rec.get("co_writers") or [] if w.get("session") != session]
        writers.append({"session": session, "by": by, "at": _now()})
        rec["co_writers"] = writers
        _save_trees(trees)
    return rec


def revoke_co_writer(path: str, session: str, *, by: str) -> Optional[Dict[str, Any]]:
    """Take ``session``'s co-writer grant off the linked worktree at ``path``
    (claunch-bxqxw: the panel's revoke button). The record keeps who revoked
    it. A tree with no record is left alone and ``None`` is returned; a
    session that held no grant leaves the record unchanged."""
    root = tree_root(path)
    with _lock:
        trees = load_trees()
        rec = trees.get(root)
        if rec is None:
            return None
        writers = [w for w in rec.get("co_writers") or [] if w.get("session") != session]
        if len(writers) != len(rec.get("co_writers") or []):
            rec["co_writers"] = writers
            rec["co_writer_revoked"] = {"session": session, "by": by, "at": _now()}
            _save_trees(trees)
    return rec


def related_to(session: str, cwd: str = "") -> List[Dict[str, Any]]:
    """The tree records a session has to do with (claunch-bxqxw: the detail
    panel's permissions section): the one it stands in, the ones it owns and
    the ones it co-writes, in that order, each once."""
    trees = load_trees()
    out: List[Dict[str, Any]] = []
    seen = set()
    here = tree_root(cwd) if cwd else ""
    for root, rec in trees.items():
        if root == here:
            out.append(rec)
            seen.add(root)
    for root, rec in trees.items():
        if root in seen:
            continue
        writers = {str(w.get("session") or "") for w in rec.get("co_writers") or []}
        if rec.get("owner") == session or session in writers:
            out.append(rec)
            seen.add(root)
    return out


def owned_by(session: str) -> List[Dict[str, Any]]:
    return [rec for rec in load_trees().values() if rec.get("owner") == session]


# --------------------------------------------------------------------------
# session location and access

def location(path: str, source: str) -> Dict[str, str]:
    return {"path": str(path), "source": source, "at": _now()}


def default_access(*, quick_fork_of: Optional[str], roles: Iterable[str],
                   location: Optional[Dict[str, str]]) -> Tuple[str, str]:
    """``(access, reason)`` the default rule gives a session (claunch-fnu6g B).

    ``roles`` are the session's *primary* mesh roles (one per local mesh it is
    in). Order: quick-fork, then reviewer/coordinator, then the location
    record.
    """
    if quick_fork_of:
        return RO, f"quick-fork of {quick_fork_of}"
    held = sorted({str(r).strip().lower() for r in roles} & RO_ROLES)
    if held:
        return RO, f"mesh role {held[0]}"
    if location and location.get("path"):
        return RW, f"location record ({location.get('source') or 'recorded'})"
    return RO, "no location record"


def resolve_access(sdef: Any, roles: Iterable[str]) -> Dict[str, Any]:
    """The session's effective access: ``{access, source, reason, location,
    explicit}``. ``source`` is ``explicit`` for a person's value, else
    ``default``."""
    explicit = getattr(sdef, "access", None) or None
    loc = getattr(sdef, "location", None) or None
    default, why = default_access(quick_fork_of=getattr(sdef, "quick_fork_of", None),
                                  roles=roles, location=loc)
    if explicit and explicit.get("value") in ACCESS_VALUES:
        return {"access": explicit["value"], "source": "explicit",
                "reason": f"set by {explicit.get('by') or 'a person'} at {explicit.get('at') or '?'}",
                "default": default, "default_reason": why, "location": loc,
                "explicit": dict(explicit)}
    return {"access": default, "source": "default", "reason": why, "default": default,
            "default_reason": why, "location": loc, "explicit": None}


# --------------------------------------------------------------------------
# backfill: this daemon instance's marker

class _State:
    """Whether *this process* has run the backfill. In memory on purpose: a
    marker file left by an earlier boot must not turn the refusal on."""

    def __init__(self) -> None:
        self.enforced = False
        self.report: Optional[Dict[str, Any]] = None


STATE = _State()


def backfill_path() -> Path:
    return paths.daemon_dir() / BACKFILL_FILE


def backfill(sessions: Iterable[Any], *, roles_of: Callable[[str], List[str]],
             set_location: Callable[[str, Dict[str, str]], None],
             boot_id: str = "", enforce: bool = True) -> Dict[str, Any]:
    """Fill owner and location records for the live sessions (deploy backfill).

    ``sessions`` are the live :class:`Session` objects. A session without a
    location gets one from its creation record (``sdef.cwd``); a non-fork
    session standing in a linked worktree nobody owns becomes its owner.
    Returns the report a person reads: ``filled``, ``unfilled`` (with the
    reason each could not be filled) and their counts, and ``ro`` (sessions
    the default rule makes read-only). Turns the start check on for this
    process (:data:`STATE`; ``enforce=False`` leaves that to a caller that
    still has records to write) and writes the report to :func:`backfill_path`.
    """
    filled: List[Dict[str, str]] = []
    unfilled: List[Dict[str, str]] = []
    owners: List[Dict[str, str]] = []
    read_only: List[Dict[str, str]] = []
    for session in sessions:
        sdef = session.sdef
        name = sdef.name
        loc = sdef.location
        if not loc:
            cwd = str(sdef.cwd or "")
            if cwd and Path(cwd).is_dir():
                loc = location(cwd, SOURCE_BACKFILL)
                set_location(name, loc)
                filled.append({"session": name, "path": cwd})
            else:
                unfilled.append({"session": name,
                                 "reason": "no creation cwd" if not cwd else f"cwd {cwd} is gone"})
        if loc and not sdef.quick_fork_of and is_linked_worktree(loc["path"]):
            rec, outcome = record_owner(loc["path"], name, source=SOURCE_BACKFILL)
            if outcome == "recorded":
                owners.append({"session": name, "tree": rec["path"]})
            elif outcome == "held":
                unfilled.append({"session": name,
                                 "reason": f"tree {rec['path']} is owned by {rec['owner']}"})
        info = default_access(quick_fork_of=sdef.quick_fork_of, roles=roles_of(name),
                              location=loc)
        explicit = (sdef.access or {}).get("value")
        if (explicit or info[0]) == RO:
            read_only.append({"session": name, "reason": info[1] if not explicit else "explicit"})
    report = {
        "boot_id": boot_id,
        "pid": os.getpid(),
        "at": _now(),
        "filled": filled,
        "owners": owners,
        "unfilled": unfilled,
        "read_only": read_only,
        "counts": {"filled": len(filled), "owners": len(owners),
                   "unfilled": len(unfilled), "read_only": len(read_only)},
    }
    try:
        _write_json(backfill_path(), report)
    except OSError:
        log.warning("tree backfill report could not be written", exc_info=True)
    STATE.report = report
    if enforce:
        STATE.enforced = True
    return report


def report_text(report: Dict[str, Any]) -> str:
    """The one-paragraph notice a person reads after the backfill."""
    c = report.get("counts") or {}
    lines = [f"tree ownership backfill: {c.get('filled', 0)} location(s) filled, "
             f"{c.get('owners', 0)} tree owner(s) recorded, "
             f"{c.get('unfilled', 0)} session(s) not filled, "
             f"{c.get('read_only', 0)} session(s) read-only by default."]
    for row in report.get("unfilled") or []:
        lines.append(f"- not filled: {row['session']} ({row['reason']})")
    return "\n".join(lines)
