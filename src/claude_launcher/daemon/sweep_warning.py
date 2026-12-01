"""The leader's sweep-script warning bar (claunch-jkrxm).

A repository's delayed sweep is its own ``tools/sweep.py``. Without one, or
with one the runner cannot use, the queue records each merge's job
``skipped`` and the leader carries on (``delayed_sweep.script_skip``). This
module answers, for a session that drives an ``improv-leader-v2`` run,
whether its repository is in that state, so the session's web view can show
one yellow bar under the header:

* ``{"kind": "missing", "path"}`` -- ``<toplevel>/tools/sweep.py`` does not
  exist now;
* ``{"kind": "unusable", "path", "error", "job"}`` -- the file exists, and the
  newest job of the repository that has ended was skipped because its script
  could not be used (the runner's import raised or a runner name was absent).
  It clears once a later job ends any other way: the next merge after a fix
  runs normally and needs no requeue.

The answer rides each row of ``GET /api/cflow2/rail`` as ``sweep_warning``
(absent when there is nothing to say), stamped per answer like the session's
lifecycle, not cached with the row. Cost per answer: the repository of a
session directory is read with git once per directory for the daemon's life
(:func:`repo_of`), and each repository's answer -- one ``stat`` and one
indexed queue read -- is kept for :data:`TTL` seconds. The rail is read on a
worker thread, so none of this is on the event loop.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

log = logging.getLogger(__name__)

#: The workflow whose sessions show the bar: the leader is the one that
#: enqueues sweeps; workers never run one.
LEADER_WORKFLOW = "improv-leader-v2"

#: Seconds a repository's answer is reused across rail polls.
TTL = 15.0

_lock = threading.Lock()
_repos: Dict[str, Optional[Tuple[str, str]]] = {}
_answers: Dict[str, Tuple[float, Optional[dict]]] = {}


def repo_of(cwd: str) -> Optional[Tuple[str, str]]:
    """``(toplevel, common)`` of the checkout ``cwd`` is in, or None. The
    ``common`` is spelled as ``Queue.common`` spells it, so it finds the
    queue's rows. Read once per directory: a directory does not change
    repository while the daemon runs."""
    with _lock:
        if cwd in _repos:
            return _repos[cwd]
    found = None
    try:
        out = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--show-toplevel",
             "--git-common-dir"],
            capture_output=True, text=True, timeout=20)
        lines = out.stdout.split("\n") if out.returncode == 0 else []
        if len(lines) >= 2 and lines[0].strip() and lines[1].strip():
            common = os.path.normcase(str(Path(lines[1].strip()).resolve()))
            found = (lines[0].strip(), common)
    except (OSError, subprocess.SubprocessError):
        found = None
    with _lock:
        _repos[cwd] = found
    return found


def warning_for(toplevel: str, common: str, latest: Callable[[str], Optional[dict]]) -> Optional[dict]:
    """The bar for one repository, or None. ``latest`` is
    ``Queue.latest_verdict``."""
    from ..delayed_sweep import script_skip

    path = Path(toplevel) / "tools" / "sweep.py"
    if not path.is_file():
        return {"kind": "missing", "path": str(path)}
    row = latest(common)
    skip = script_skip(row)
    if skip and skip["kind"] == "unusable":
        return {**skip, "job": row["id"]}
    return None


def cached_warning(cwd: str, latest_factory: Callable[[], Callable[[str], Optional[dict]]],
                   now: Optional[float] = None) -> Optional[dict]:
    repo = repo_of(cwd)
    if repo is None:
        return None
    toplevel, common = repo
    now = time.monotonic() if now is None else now
    with _lock:
        hit = _answers.get(toplevel)
    if hit is not None and now - hit[0] < TTL:
        return hit[1]
    answer = warning_for(toplevel, common, latest_factory())
    with _lock:
        _answers[toplevel] = (now, answer)
    return answer


def stamp(rows: Dict[str, Dict[str, Any]],
          latest_factory: Optional[Callable[[], Callable[[str], Optional[dict]]]] = None) -> None:
    """Set ``sweep_warning`` on each leader row of a rail answer, and take it
    off every other row. Never raises: the rail is the dashboard's poll."""
    if latest_factory is None:
        def latest_factory():
            from ..delayed_sweep import Queue
            return Queue().latest_verdict
    for row in rows.values():
        warning = None
        if row.get("workflow") == LEADER_WORKFLOW and row.get("cwd"):
            try:
                warning = cached_warning(str(row["cwd"]), latest_factory)
            except Exception:  # noqa: BLE001 -- a bar that cannot be read is not drawn
                log.debug("sweep warning for %s failed", row.get("cwd"), exc_info=True)
        if warning:
            row["sweep_warning"] = warning
        else:
            row.pop("sweep_warning", None)


def reset() -> None:
    """Forget every cached answer (tests)."""
    with _lock:
        _repos.clear()
        _answers.clear()
