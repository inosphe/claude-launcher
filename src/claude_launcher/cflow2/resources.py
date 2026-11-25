"""The machine's cflow v2 resource table (docs/cflow-v2.md 2.17.2, claunch-az237.11.2).

One file per machine, ``<base home>/daemon/cflow2-resources.json``, read and
written under an OS file lock (``cflow2-resources.lock`` next to it). The
engine runs ``_mutate`` in the daemon's clock and in every MCP/CLI process,
and a block's release must be written by the transaction that leaves the
block, so the table cannot live in one daemon's memory -- the same reason
``daemon/window.py`` keeps its state in a locked file (claunch-afmzw).

Shape (design 5)::

    {"version": 1,
     "keys": {"mutex:<scope>:<qualifier>:<name>": {
         "kind": "mutex", "capacity": 1,
         "holders": [{cwd, scope, instance, run, session, n, since, daemon_pid}],
         "waiters": [{cwd, scope, instance, run, session, n, since, deadline,
                      ancestors}]}},
     "signals": {}}

An owner is one block instance: ``(cwd, scope, instance)`` of the run that
entered the ``mutex`` node (decision d-lock-owner). ``run`` is the run id,
so a later run of the same slot whose instance ids repeat is not taken for
the owner. ``ancestors`` are the owner ids of the ``mutex`` blocks the
waiter sits inside -- in its own run, and in the callers that wait on it
(the parent link's ``mutex_holders``, claunch-az237.11.10) -- the edges the
wait-graph cycle check follows (decision d-deadlock) and what a re-entry is
read from.

Lock order: a caller holding a run's lock may take this table's lock; code
holding this table's lock never takes a run's lock (it reads run state
without it, :func:`revalidate`).
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from . import store as store_mod

TABLE_FILE = "cflow2-resources.json"
LOCK_FILE = "cflow2-resources.lock"
#: Seconds an operation waits for the table lock before it fails (the caller
#: records ``release_pending`` or fails the request).
LOCK_TIMEOUT = 10.0
VERSION = 1

SCOPE_RUN = "run"
SCOPE_SESSION = "session"
SCOPE_REPO = "repo"
SCOPE_MACHINE = "machine"
SCOPES = (SCOPE_RUN, SCOPE_SESSION, SCOPE_REPO, SCOPE_MACHINE)

KIND_MUTEX = "mutex"

#: :func:`request` answers.
GRANTED = "granted"
WAITING = "waiting"
REENTRY = "reentry"
DEADLOCK = "deadlock"
#: :func:`poll` answers (besides ``GRANTED`` / ``WAITING``).
MISSING = "missing"

#: Seconds an entry is left alone by :func:`revalidate` after it was written:
#: the request is written inside the run's transaction, before the run's own
#: state records it, so a younger entry may belong to a save still under way.
FRESH = 60.0
#: Seconds after a daemon start before waiters whose run no longer waits are
#: dropped (the window's ``REATTACH_GRACE``).
WAITER_GRACE = 300.0


class TableError(Exception):
    """The table could not be read or written (lock not had, I/O)."""


def table_path() -> Path:
    from ..daemon import paths

    return paths.base_home() / "daemon" / TABLE_FILE


def owner_id(cwd: Any, scope: str, instance: str) -> str:
    return f"{cwd}|{scope}|{instance}"


def entry_id(entry: Dict[str, Any]) -> str:
    return owner_id(entry.get("cwd"), str(entry.get("scope") or ""), str(entry.get("instance") or ""))


_COMMON_DIRS: Dict[str, str] = {}


def repo_qualifier(cwd: Any) -> str:
    """The realpath of ``git rev-parse --git-common-dir`` in ``cwd`` -- one
    value for every worktree of a repository. A directory outside git
    qualifies by its own realpath."""
    key = str(cwd)
    if key in _COMMON_DIRS:
        return _COMMON_DIRS[key]
    out = ""
    try:
        proc = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=key,
                              capture_output=True, text=True, timeout=10)
        if proc.returncode == 0 and proc.stdout.strip():
            out = os.path.realpath(os.path.join(key, proc.stdout.strip()))
    except (OSError, subprocess.SubprocessError):
        out = ""
    _COMMON_DIRS[key] = out or os.path.realpath(key)
    return _COMMON_DIRS[key]


def make_key(scope: str, name: str, *, cwd: Any, slot: str, session: str) -> str:
    """``mutex:<scope>:<qualifier>:<name>`` (design 3.2)."""
    if scope == SCOPE_RUN:
        qual = slot
    elif scope == SCOPE_SESSION:
        qual = session
    elif scope == SCOPE_REPO:
        qual = repo_qualifier(cwd)
    else:
        qual = ""
    return f"{KIND_MUTEX}:{scope}:{qual}:{name}"


# -- the file ----------------------------------------------------------------


def _empty() -> Dict[str, Any]:
    return {"version": VERSION, "keys": {}, "signals": {}}


def _load(path: Path) -> Dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty()
    except (OSError, ValueError) as exc:
        raise TableError(f"resource table {path} unreadable: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("keys"), dict):
        raise TableError(f"resource table {path} has no keys map")
    doc.setdefault("signals", {})
    return doc


def read() -> Dict[str, Any]:
    """The table as it stands (no lock: the file is replaced atomically)."""
    return _load(table_path())


@contextlib.contextmanager
def _locked(timeout: float = LOCK_TIMEOUT) -> Iterator[Tuple[Dict[str, Any], List[bool]]]:
    """The table under its lock; set ``dirty[0]`` to write it back."""
    path = table_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise TableError(f"resource table directory unavailable: {exc}") from exc
    lock = path.parent / LOCK_FILE
    try:
        import fcntl  # type: ignore
    except ImportError:  # Windows
        fcntl = None  # type: ignore
    try:
        cm = (store_mod._flock(lock, fcntl, timeout) if fcntl is not None
              else store_mod._excl_lock(lock, timeout))
        with cm:
            doc = _load(path)
            dirty = [False]
            yield doc, dirty
            if dirty[0]:
                _gc(doc)
                _write(path, doc)
    except store_mod.StoreError as exc:
        raise TableError(f"resource table lock not taken: {exc}") from exc
    except OSError as exc:
        raise TableError(f"resource table write failed: {exc}") from exc


def _write(path: Path, doc: Dict[str, Any]) -> None:
    """Replace the file (scratch + rename). A seam for tests that make the
    write fail (release_pending)."""
    store_mod._atomic_write(path, json.dumps(doc, ensure_ascii=False, indent=1, sort_keys=True))


def _gc(doc: Dict[str, Any]) -> None:
    for key in [k for k, v in doc["keys"].items()
                if not v.get("holders") and not v.get("waiters")]:
        del doc["keys"][key]


def _slot(doc: Dict[str, Any], key: str) -> Dict[str, Any]:
    return doc["keys"].setdefault(key, {"kind": KIND_MUTEX, "capacity": 1,
                                        "holders": [], "waiters": []})


def _iso(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    from datetime import datetime, timezone

    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat(timespec="seconds")


def _epoch(text: Any) -> Optional[float]:
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(text)).timestamp()
    except (TypeError, ValueError):
        return None


# -- the wait graph ------------------------------------------------------------


def _cycle(doc: Dict[str, Any], key: str, ancestors: List[str]) -> Optional[List[Dict[str, str]]]:
    """Would a waiter on ``key`` whose enclosing held blocks are
    ``ancestors`` close a cycle? Walk: key -> its holders -> any waiter
    inside a holder (the holder is among the waiter's ancestors or is the
    waiter) -> that waiter's key -> ... back to one of ``ancestors``.
    Returns the cycle as ``[{key, holder}]`` or ``None``."""
    mine = set(ancestors)
    seen = set()

    def walk(k: str, path: List[Dict[str, str]]) -> Optional[List[Dict[str, str]]]:
        if k in seen:
            return None
        seen.add(k)
        for h in (doc["keys"].get(k) or {}).get("holders") or []:
            hid = entry_id(h)
            step = path + [{"key": k, "holder": hid}]
            if hid in mine:
                return step
            for k2, slot in doc["keys"].items():
                for w in slot.get("waiters") or []:
                    if hid == entry_id(w) or hid in (w.get("ancestors") or []):
                        found = walk(k2, step)
                        if found:
                            return found
        return None

    return walk(key, [])


# -- operations ------------------------------------------------------------------


def request(key: str, owner: Dict[str, Any], *, ancestors: List[str],
            deadline: Optional[float]) -> Dict[str, Any]:
    """Ask for ``key`` as ``owner`` (``{cwd, scope, instance, run, session}``).

    ``{"result": granted}`` -- the owner holds it now;
    ``{"result": waiting, "position", "holder"}`` -- queued (FIFO);
    ``{"result": reentry, "holder"}`` -- an enclosing block of the same run
    holds it (no wait registered);
    ``{"result": deadlock, "cycle"}`` -- waiting would close a wait-graph
    cycle (no wait registered).
    Asking again as an owner that already holds or waits is answered with
    its standing, so a retried transaction does not queue twice."""
    oid = entry_id(owner)
    with _locked() as (doc, dirty):
        slot = _slot(doc, key)
        holders, waiters = slot["holders"], slot["waiters"]
        if any(entry_id(h) == oid for h in holders):
            return {"result": GRANTED}
        for pos, w in enumerate(waiters):
            if entry_id(w) == oid:
                return {"result": WAITING, "position": pos + 1,
                        "holder": entry_id(holders[0]) if holders else None}
        if any(entry_id(h) in ancestors for h in holders):
            return {"result": REENTRY, "holder": entry_id(holders[0])}
        now = time.time()
        rec = {**owner, "n": 1, "since": _iso(now), "daemon_pid": os.getpid()}
        if len(holders) < int(slot.get("capacity") or 1) and not waiters:
            holders.append(rec)
            dirty[0] = True
            return {"result": GRANTED}
        cycle = _cycle(doc, key, ancestors)
        if cycle:
            if not holders and not waiters:
                del doc["keys"][key]
            return {"result": DEADLOCK, "cycle": cycle,
                    "holder": entry_id(holders[0]) if holders else None}
        rec.pop("daemon_pid", None)
        rec["deadline"] = _iso(deadline)
        rec["ancestors"] = list(ancestors)
        waiters.append(rec)
        dirty[0] = True
        return {"result": WAITING, "position": len(waiters),
                "holder": entry_id(holders[0]) if holders else None}


def _promote(slot: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Strict FIFO: move waiters at the head into the free places."""
    granted = []
    cap = int(slot.get("capacity") or 1)
    while slot["waiters"] and len(slot["holders"]) < cap:
        w = slot["waiters"].pop(0)
        w.pop("deadline", None)
        w.pop("ancestors", None)
        w["granted"] = _iso(time.time())
        w["daemon_pid"] = os.getpid()
        slot["holders"].append(w)
        granted.append(w)
    return granted


def _drop(doc: Dict[str, Any], key: str, oid: str) -> Tuple[bool, List[Dict[str, Any]]]:
    slot = doc["keys"].get(key)
    if not slot:
        return False, []
    before = len(slot["holders"]) + len(slot["waiters"])
    slot["holders"] = [h for h in slot["holders"] if entry_id(h) != oid]
    slot["waiters"] = [w for w in slot["waiters"] if entry_id(w) != oid]
    changed = len(slot["holders"]) + len(slot["waiters"]) != before
    return changed, _promote(slot) if changed else []


def release(key: str, oid: str) -> List[Dict[str, Any]]:
    """Drop ``oid`` from ``key`` (held or waiting); the first waiters are
    marked granted in the same write. Returns the entries granted."""
    with _locked() as (doc, dirty):
        changed, granted = _drop(doc, key, oid)
        dirty[0] = changed
        return granted


def poll(key: str, oid: str) -> Dict[str, Any]:
    """Where ``oid`` stands on ``key``: granted (a holder), waiting (with
    its position and the first holder) or missing."""
    doc = read()
    slot = doc["keys"].get(key) or {}
    holders = slot.get("holders") or []
    if any(entry_id(h) == oid for h in holders):
        return {"result": GRANTED}
    for pos, w in enumerate(slot.get("waiters") or []):
        if entry_id(w) == oid:
            return {"result": WAITING, "position": pos + 1,
                    "holder": entry_id(holders[0]) if holders else None}
    return {"result": MISSING}


def standing(key: str, oid: str) -> Dict[str, Any]:
    """:func:`poll` that never raises (status views)."""
    try:
        return poll(key, oid)
    except TableError:
        return {"result": MISSING}


# -- daemon side: session ends and restarts ------------------------------------------


def release_session(session: str) -> List[Tuple[str, Dict[str, Any]]]:
    """A session ended: everything it holds or waits for goes (d-release).
    Returns ``(key, entry)`` of what was dropped."""
    out: List[Tuple[str, Dict[str, Any]]] = []
    if not session:
        return out
    with _locked() as (doc, dirty):
        for key, slot in list(doc["keys"].items()):
            for e in list(slot.get("holders") or []) + list(slot.get("waiters") or []):
                if e.get("session") == session:
                    changed, _ = _drop(doc, key, entry_id(e))
                    if changed:
                        out.append((key, e))
                        dirty[0] = True
    return out


def _owner_state(entry: Dict[str, Any]) -> Optional[str]:
    """``held`` / ``waiting`` as the owner's run records it for this key, or
    ``None`` (no slot, another run, the run ended, the instance is gone)."""
    try:
        st = store_mod.RunStore(entry.get("cwd"), entry.get("scope"))
        if not st.exists():
            return None
        state = st.load_state()
    except (store_mod.StoreError, OSError, ValueError, TypeError):
        return None
    if entry.get("run") and state.get("run_id") != entry.get("run"):
        return None
    if state.get("status") not in ("running", "waiting_approval"):
        return None
    rec = (state.get("resources") or {}).get(str(entry.get("instance") or ""))
    if not rec or str(entry.get("instance") or "") not in (state.get("inst") or {}):
        return None
    return rec.get("status")


def revalidate(*, waiters: bool) -> List[Tuple[str, Dict[str, Any]]]:
    """Drop holders whose owning run no longer holds the key (its slot is
    gone, the run ended, the instance left) and, with ``waiters``, waiters
    whose run no longer waits. Run states are read without their locks
    (see the module doc on lock order). Returns ``(key, entry)`` dropped."""
    snapshot = read()
    now = time.time()  # entries are stamped with wall-clock time
    stale: List[Tuple[str, Dict[str, Any]]] = []

    def fresh(e: Dict[str, Any]) -> bool:
        at = _epoch(e.get("granted") or e.get("since"))
        return at is not None and now - at < FRESH

    for key, slot in snapshot["keys"].items():
        for h in slot.get("holders") or []:
            # a waiter promoted by a release reads "waiting" in its run until
            # the run's next pass takes the grant
            if not fresh(h) and _owner_state(h) not in ("held", "waiting"):
                stale.append((key, h))
        if waiters:
            for w in slot.get("waiters") or []:
                if not fresh(w) and _owner_state(w) != "waiting":
                    stale.append((key, w))
    if not stale:
        return []
    out = []
    with _locked() as (doc, dirty):
        for key, e in stale:
            changed, _ = _drop(doc, key, entry_id(e))
            if changed:
                out.append((key, e))
                dirty[0] = True
    return out
