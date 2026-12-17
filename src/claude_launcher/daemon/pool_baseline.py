"""Per-platform baselines of the test worker pool (claunch-i5bqz.5,
docs/test-worker-pool.md section 10.6).

A worker of a platform this daemon has not seen before may fail tests that
pass here for reasons of its own (a path separator, a missing tool). Before
its results count, the pool runs the default branch's tip once on that
platform -- the *baseline* -- and keeps the tests that failed there as the
platform's *known failures*, one list per (workspace, platform key).

* The key is :func:`worker_pool.platform_key`: ``<os>[-wsl]-py<major.minor>``.
* A baseline is asked for by demand: the first sweep or shard request of a
  workspace that a worker of a platform without a list could take. A
  workspace nobody sweeps gets none.
* Until a platform's first baseline is ready its workers take no other job of
  that workspace (they are left out of the scheduler's capacity, and the
  jobs it offers exclude them).
* A later result of that platform has its known failures taken out of its
  verdict (:func:`judge`): when every failing testcase of a run that ended
  with exit 1 is on the list, the run counts as passed. The receipt keeps
  every failure and names the excluded ones (``pool.baseline``).
* A test on the list that passes on that platform later is marked
  ``now_passing``; it stays on the list until a person asks for a new
  baseline (``POST /api/pool/baselines/<workspace>/<platform>/rerun``).
  While that runs, the old list stays in use.

The store is one JSON file per pair under ``<pool dir>/baselines/``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from .. import atomic

log = logging.getLogger("claunch.daemon.pool_baseline")

#: ``job.origin.by`` of a baseline job.
ORIGIN_BY = "pool-baseline"
#: Baselines run kept per pair, newest last.
HISTORY = 10
#: The pytest exits a baseline can be read from: all tests ran (0, 1).
USABLE_EXITS = (0, 1)

_SAFE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _part(name: str) -> str:
    """A file name part for ``name``: itself when safe, else a digest."""
    name = str(name)
    if _SAFE.match(name) and name not in (".", ".."):
        return name
    return "h-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]


# ---- junit ---------------------------------------------------------------- #

def _nodeid(classname: str, name: str, file: str = "") -> str:
    """A pytest node id from a junit testcase. ``junit_family`` xunit1 (what
    ``claunch worker`` runs, ``worker_lease``) names the test's ``file``: the
    classes are what ``classname`` holds after that module's dotted path.
    xunit2 keeps no ``file``: the dotted module path up to the first part
    that names a class (an upper-case initial), then the classes, then the
    test. A collection error has no class name and names the module itself."""
    file = (file or "").replace("\\", "/")
    if file.endswith(".py"):
        dotted = file[:-3].replace("/", ".")
        rest = classname[len(dotted):] if classname.startswith(dotted) else None
        if rest is not None and (rest == "" or rest.startswith(".")):
            classes = [c for c in rest.split(".") if c]
            return "::".join([file, *classes, name] if classname else [file])
    if not classname:
        parts = [p for p in name.split(".") if p]
        if parts and parts[-1] == "py":
            parts = parts[:-1]
        return "/".join(parts) + ".py" if parts else name
    parts = classname.split(".")
    split = next((i for i, p in enumerate(parts) if p[:1].isupper()), len(parts))
    module, classes = parts[:split], parts[split:]
    head = "/".join(module) + ".py" if module else ""
    return "::".join([x for x in [head, *classes, name] if x])


def parse_junit(text: Optional[str]) -> Optional[dict]:
    """``{"failed": {nodeid: "failure"|"error"}, "passed": [nodeid, ...]}``
    from a junit report, or None when there is none or it does not parse."""
    if not text or not isinstance(text, str):
        return None
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None
    failed: Dict[str, str] = {}
    passed: List[str] = []
    for case in root.iter("testcase"):
        nodeid = _nodeid(case.get("classname") or "", case.get("name") or "",
                         case.get("file") or "")
        kinds = {child.tag for child in case}
        if "error" in kinds:
            failed[nodeid] = "error"
        elif "failure" in kinds:
            failed[nodeid] = "failure"
        elif "skipped" not in kinds:
            passed.append(nodeid)
    return {"failed": failed, "passed": passed}


def _count(counts: dict, *names: str) -> int:
    total = 0
    for name in names:
        value = counts.get(name)
        if isinstance(value, int) and not isinstance(value, bool):
            total += value
    return total


def _summary_counts(output: str) -> Optional[int]:
    """failed + errors from pytest's last summary line, as ``tools/sweep.py``
    reads the output it files (its ``parse_counts``); None without one."""
    found = None
    for line in (output or "").splitlines():
        pairs = re.findall(r"(\d+) (passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?)",
                           line)
        if pairs and ("passed" in line or "failed" in line or "error" in line):
            found = sum(int(n) for n, kind in pairs if kind in ("failed", "error", "errors"))
    return found


def judge(remote: dict, body: dict, ready: Optional[dict], key: str) -> dict:
    """Take ``ready``'s known failures out of the borrowed result ``remote``
    (the scheduler's :meth:`remote_result`), in place, and return the
    ``pool.baseline`` record it now carries.

    Only a run that ended with exit 1 and a parsed junit report whose failing
    testcases are as many as both the worker's counts and the output's
    summary say: anything else (exit 2 or more, a timeout, no junit, counts
    that disagree) keeps its own verdict, and why is in ``skipped``.
    """
    record: dict = {"key": key, "commit": (ready or {}).get("commit"),
                    "raw_exit_code": remote.get("exit_code"),
                    "excluded": [], "counted": [], "all_failures": [], "skipped": None}
    pool = remote.setdefault("pool", {})
    pool["baseline"] = record
    if ready is None:
        record["skipped"] = "this platform has no ready baseline"
        return record
    parsed = parse_junit(body.get("junit"))
    if parsed is not None:
        record["all_failures"] = sorted(parsed["failed"])
    if remote.get("exit_code") != 1 or body.get("outcome") != "failed":
        record["skipped"] = f"the run ended with exit {remote.get('exit_code')}, " \
                            f"outcome {body.get('outcome')!r}: not a test failure"
        return record
    if parsed is None:
        record["skipped"] = "no junit report to name the failing tests"
        return record
    failing = parsed["failed"]
    reported = _count(body.get("counts") or {}, "failed", "errors", "error")
    summary = _summary_counts(str(remote.get("output") or ""))
    if not failing or len(failing) != reported or summary is None or summary != len(failing):
        record["skipped"] = (f"the junit report names {len(failing)} failing test(s), the worker "
                             f"counted {reported} and the output's summary {summary}")
        return record
    known = (ready or {}).get("failures") or {}
    record["excluded"] = sorted(n for n in failing if n in known)
    record["counted"] = sorted(n for n in failing if n not in known)
    if not record["counted"]:
        remote["exit_code"] = 0
        window_result = remote.get("window_result")
        if isinstance(window_result, dict):
            window_result["outcome"] = "passed"
            window_result["exit_code"] = 0
        pool["outcome"] = "passed"
    return record


# ---- the store ------------------------------------------------------------- #

class BaselineStore:
    """One JSON document per (workspace, platform key)::

        {"workspace", "platform", "platform_info", "toplevel",
         "ready": {commit, tree, branch, args, finished_at, worker,
                   failures: {nodeid: kind}, now_passing: {nodeid: {...}}} | null,
         "run":   {state: requested|running|failed, requested_at, by, branch,
                   commit, tree, args, job_id, attempts, reason, finished_at} | null,
         "history": [...]}
    """

    def __init__(self, root: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self.clock = clock

    def path(self, workspace: str, key: str) -> Path:
        return self.root / _part(workspace) / f"{_part(key)}.json"

    def get(self, workspace: str, key: str) -> Optional[dict]:
        try:
            doc = json.loads(atomic.read_text(self.path(workspace, key)))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            log.warning("pool baseline: unreadable %s", self.path(workspace, key))
            return None
        return doc if isinstance(doc, dict) else None

    def put(self, doc: dict) -> None:
        dest = self.path(doc["workspace"], doc["platform"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        with atomic.scratch(dest) as tmp:
            tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
            atomic.replace(tmp, dest)

    def all(self) -> List[dict]:
        out = []
        if not self.root.is_dir():
            return out
        for path in sorted(self.root.glob("*/*.json")):
            try:
                doc = json.loads(atomic.read_text(path))
            except (OSError, ValueError):
                continue
            if isinstance(doc, dict) and doc.get("workspace") and doc.get("platform"):
                out.append(doc)
        return out

    def ready(self, workspace: str, key: str) -> Optional[dict]:
        return (self.get(workspace, key) or {}).get("ready")

    def delete(self, workspace: str, key: str) -> bool:
        """Remove the pair's document: True when one was there. The workspace
        directory goes too when it is left empty."""
        path = self.path(workspace, key)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        try:
            path.parent.rmdir()
        except OSError:
            pass
        return True

    def request(self, workspace: str, key: str, *, platform_info: dict, toplevel: str,
                args: Iterable[str], by: str) -> Optional[dict]:
        """Open a run for the pair unless one is open: the new document, or
        None when a run was already requested or running."""
        doc = self.get(workspace, key) or {
            "workspace": workspace, "platform": key, "ready": None, "run": None, "history": []}
        run = doc.get("run") or {}
        if run.get("state") in ("requested", "running"):
            return None
        doc["platform_info"] = dict(platform_info or {})
        doc["toplevel"] = str(toplevel)
        doc["run"] = {"state": "requested", "requested_at": _iso(self.clock()), "by": by,
                      "args": [str(a) for a in args], "attempts": 0,
                      "branch": None, "commit": None, "tree": None, "job_id": None,
                      "reason": None, "finished_at": None}
        self.put(doc)
        return doc

    def update_run(self, workspace: str, key: str, **fields) -> Optional[dict]:
        doc = self.get(workspace, key)
        if doc is None or not doc.get("run"):
            return None
        doc["run"].update(fields)
        self.put(doc)
        return doc

    def fail(self, workspace: str, key: str, reason: str) -> Optional[dict]:
        doc = self.update_run(workspace, key, state="failed", reason=reason,
                              finished_at=_iso(self.clock()))
        if doc is not None:
            self._remember(doc, {"state": "failed", **doc["run"]})
            self.put(doc)
        return doc

    def finish(self, workspace: str, key: str, *, failures: Dict[str, str],
               worker: Optional[str]) -> Optional[dict]:
        doc = self.get(workspace, key)
        if doc is None or not doc.get("run"):
            return None
        run = doc["run"]
        doc["ready"] = {"commit": run.get("commit"), "tree": run.get("tree"),
                        "branch": run.get("branch"), "args": run.get("args") or [],
                        "finished_at": _iso(self.clock()), "worker": worker,
                        "requested_at": run.get("requested_at"), "by": run.get("by"),
                        "failures": dict(sorted(failures.items())), "now_passing": {}}
        self._remember(doc, {"state": "ready", "commit": run.get("commit"),
                             "finished_at": doc["ready"]["finished_at"],
                             "failures": len(failures), "worker": worker})
        doc["run"] = None
        self.put(doc)
        return doc

    def mark_passing(self, workspace: str, key: str, nodeids: Iterable[str], *,
                     commit: Optional[str], worker: Optional[str]) -> List[str]:
        """Mark the listed tests that passed in a result of this platform;
        the ones newly marked."""
        doc = self.get(workspace, key)
        ready = (doc or {}).get("ready")
        if not ready:
            return []
        marked = []
        passing = ready.setdefault("now_passing", {})
        for nodeid in nodeids:
            if nodeid in (ready.get("failures") or {}) and nodeid not in passing:
                passing[nodeid] = {"commit": commit, "at": _iso(self.clock()), "worker": worker}
                marked.append(nodeid)
        if marked:
            self.put(doc)
        return marked

    def note_partial_report(self, workspace: str, key: str, *, commit: Optional[str],
                            worker: Optional[str]) -> None:
        """A result of this platform carried failed testcases only
        (``junit_mode: failed-only``): ``now_passing`` could not be updated by
        it. Keep the last such result on the ready record, so ``GET
        /api/pool/baselines`` shows why the list stands still."""
        doc = self.get(workspace, key)
        ready = (doc or {}).get("ready")
        if not ready:
            return
        ready["now_passing_stalled"] = {"commit": commit, "at": _iso(self.clock()),
                                        "worker": worker}
        self.put(doc)

    @staticmethod
    def _remember(doc: dict, entry: dict) -> None:
        history = doc.setdefault("history", [])
        history.append({k: v for k, v in entry.items() if k != "args"})
        del history[:-HISTORY]


def view(doc: dict, behind: Optional[dict] = None) -> dict:
    """One pair as ``GET /api/pool/baselines`` lists it (docs 10.6)."""
    ready, run = doc.get("ready"), doc.get("run")
    shown = ready or run or {}
    failures = (ready or {}).get("failures") or {}
    passing = (ready or {}).get("now_passing") or {}
    return {
        "workspace": doc.get("workspace"),
        "platform": doc.get("platform"),
        "platform_info": doc.get("platform_info") or {},
        "state": "ready" if ready else (run or {}).get("state") or "failed",
        "branch": shown.get("branch"),
        "commit": shown.get("commit"),
        "tree": shown.get("tree"),
        "args": shown.get("args") or [],
        "requested_at": shown.get("requested_at"),
        "finished_at": shown.get("finished_at"),
        "worker": (ready or {}).get("worker"),
        "reason": None if ready else (run or {}).get("reason"),
        "attempts": (run or {}).get("attempts"),
        "retry_after": _iso((run or {}).get("retry_after")),
        "failures": [{"nodeid": n, "kind": k} for n, k in sorted(failures.items())],
        "now_passing": [{"nodeid": n, **v} for n, v in sorted(passing.items())],
        # Set when a result came with failed testcases only: now_passing is not
        # being updated (claunch-i5bqz.44).
        "now_passing_stalled": (ready or {}).get("now_passing_stalled"),
        "behind": behind,
        "rerun": None if not (ready and run) else {
            "state": run.get("state"), "requested_at": run.get("requested_at"),
            "by": run.get("by"), "reason": run.get("reason")},
        "history": doc.get("history") or [],
    }
