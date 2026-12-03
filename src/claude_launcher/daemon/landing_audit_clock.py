"""The landing audit on the daemon's clock (claunch-te1s5).

``tools/landing_audit.py`` compares the leader's landing queue with the forge
and reports three lists. Until now the leader read it once per standby
rotation, so the comparison only happened while a leader was standing in its
loop with the wording of that rotation. Three landing requests were lost on
2026-11-28 while the queue was empty and no rotation ran; this clock runs the
same audit from the daemon, which is always up, and turns the report into queue
writes:

* ``row_missing`` with ``row_missing_complete`` true: an open pull request that
  no landing row names becomes a ``requested`` row. The row's key is
  ``pr-<number>`` because ``landing-queue`` keys on ``issue`` and the PR has no
  issue of its own yet; the leader attaches one later. The row carries
  ``pr_number``, ``branch`` (``headRefName``), ``tip`` (``headRefOid``) and
  ``base``. A train stacks by tip, so a row without one is not written.
  A ``pr_number`` that any row already names is left alone -- the same PR is
  pushed at most once per queue.
* ``row_stale_closed`` whose ``label`` is ``merged``: that row settles to
  ``landed`` (``landing-queue.access.set.landed`` admits the daemon; ``landed``
  is the only status the daemon may set). ``closed`` (closed without a merge)
  and every ``cannot_tell`` / ``row_stale_base`` entry are reported only: the
  audit never decides a landing, and neither does this clock.

Row insertion is gated by ``daemon.landing_audit_enqueue`` (default off): a
daemon that writes queue rows without an operator's consent would be a second
decision maker on every leader it serves. With the flag off the clock still
runs the audit and records the report (``Clock.last``) without writing.

Settling is not gated by that flag: it moves a row whose pull request already
merged to the status the queue's own lifecycle treats as finished, and the
daemon is the principal that declaration names for ``set.landed``.

A pass is skipped while a sweep holds the test window (``daemon/window.py``):
the audit shells out to ``gh`` per stale row, and the sweep is why the window
exists.

Why this shape, and not the leader's rotation: a leader's standby loop is one
workflow's wording, replaced whenever the workflow changes, and a leader that
is stopped or held runs no rotation at all. The daemon clock outlives both.
The leader's rotation keeps reporting the same lists (``improv-leader-v2.yaml``
standby) so a person reading its terminal still sees them; it no longer writes
the rows this clock writes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any, Callable, Dict, List, Optional

from .. import landing_audit, store as cfg_store
from . import pools

log = logging.getLogger("claunch.daemon.landing_audit_clock")

#: The workflow whose run holds the landing queue a leader reads.
LEADER_WORKFLOW = "improv-leader-v2"
#: The resource class whose holder pauses the pass (``daemon/window.py``).
SWEEP = "sweep"
#: ``by``/``requested_by`` recorded on a row this clock writes.
WRITER = "daemon:landing_audit"
#: Seconds between passes, and the first pass's delay after boot.
TICK = 300.0
INITIAL = 60.0


def _positive(value: Any, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return fallback
    if number != number or number <= 0 or number == float("inf"):
        return fallback
    return number


def config(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The clock's settings from the daemon block (read live on every pass)."""
    cfg = cfg_store.daemon_config() if cfg is None else cfg
    return {
        "enabled": bool(cfg.get("landing_audit_clock", True)),
        "enqueue": bool(cfg.get("landing_audit_enqueue", False)),
        "base": str(cfg.get("landing_audit_base") or "master"),
        "interval": _positive(cfg.get("landing_audit_interval"), TICK),
    }


# --------------------------------------------------------------------------- #
# the report -> queue writes (pure)
# --------------------------------------------------------------------------- #
def missing_items(report: Dict[str, Any], rows: List[Dict[str, Any]],
                  base: str = "master") -> List[Dict[str, Any]]:
    """The ``requested`` rows to push for this queue.

    ``row_missing_complete`` false means a scope or the forge could not be
    read, so the list may miss the unread side and a row built from it could
    revive an already-landed PR. Then nothing is written.

    ``rows`` are the queue's own records: a ``pr_number`` they name is skipped,
    so the same pass twice writes once. A missing ``headRefOid`` skips that PR
    -- the train stacks by tip and a row without one lands nothing.
    """
    if not report.get("row_missing_complete"):
        return []
    have = {r.get("pr_number") for r in rows if r.get("pr_number") is not None}
    out: List[Dict[str, Any]] = []
    for pr in report.get("row_missing") or []:
        number = pr.get("number")
        if number is None or number in have:
            continue
        tip = pr.get("headRefOid") or ""
        if not tip:
            continue
        out.append({
            "issue": f"pr-{number}",
            "branch": pr.get("headRefName") or "",
            "tip": tip,
            "requested_by": WRITER,
            "pr_number": number,
            "base": pr.get("baseRefName") or base,
            "medium": "pr",
            "note": "landing_audit: open pull request with no landing row",
        })
    return out


def merged_rows(report: Dict[str, Any], scope: str) -> List[Dict[str, Any]]:
    """The rows of ``scope`` to settle: a ``row_stale_closed`` entry labeled
    ``merged`` whose row has not settled already. ``closed`` is not settled --
    a closed-unmerged pull request is a person's decision, not this clock's."""
    out: List[Dict[str, Any]] = []
    for entry in report.get("row_stale_closed") or []:
        if entry.get("label") != landing_audit.MERGED:
            continue
        if entry.get("scope") != scope:
            continue
        if str(entry.get("status") or "") in landing_audit.SETTLED:
            continue
        issue = entry.get("issue")
        if not issue:
            continue
        out.append({"issue": issue, "pr_number": entry.get("pr_number")})
    return out


# --------------------------------------------------------------------------- #
# which queues exist
# --------------------------------------------------------------------------- #
def leader_queues(manager, mesh=None, *,
                  runs_of: Optional[Callable[..., Any]] = None,
                  common_dir: Optional[Callable[[str], str]] = None) -> Dict[str, Dict[str, Any]]:
    """``{common dir: {"checkout": cwd, "runs": [...]}}`` for the leader runs of
    this daemon. Each run carries ``session, cwd, scope, rows`` (its landing
    items). Called off the event loop: it reads run state from disk.

    The same candidate set the merge train's clock uses (``merge_status``): a
    held or exited leader still owns its queue, an archived one does not.
    """
    from . import merge_status

    if runs_of is None:
        cache: Dict[str, List[str]] = {}

        def runs_of(cwd: str, session: str) -> List[Dict[str, Any]]:
            return merge_status.leader_runs(cwd, session, cache, workflow=LEADER_WORKFLOW)

    out: Dict[str, Dict[str, Any]] = {}
    for cand in merge_status.session_candidates(manager, mesh):
        cwd = cand.get("cwd") or ""
        if not cwd:
            continue
        runs = [r for r in runs_of(cwd, cand["session"])
                if r.get("workflow") == LEADER_WORKFLOW]
        if not runs:
            continue
        common = common_dir(cwd) if common_dir is not None else None
        if not common:
            from ..cflow import landing as cflow_landing
            common = cflow_landing.common_dir(cwd)
        if not common:
            continue
        entry = out.setdefault(common, {"checkout": cwd, "runs": []})
        for run in runs:
            entry["runs"].append({
                "session": cand["session"],
                "cwd": cwd,
                "scope": run.get("scope"),
                "rows": [dict(i) for i in run.get("landing") or [] if isinstance(i, dict)],
            })
    return out


# --------------------------------------------------------------------------- #
# the clock
# --------------------------------------------------------------------------- #
class Clock:
    """Runs one audit pass every ``landing_audit_interval`` seconds.

    The pass is a worker-thread call (``pools.background``): the audit runs
    ``gh`` and reads every run slot. ``last`` keeps the pass's report for a
    reader that asks (tests, the web UI); ``skipped`` says why a pass wrote
    nothing when it wrote nothing.
    """

    def __init__(self, manager, mesh=None, window=None, *, cfg=None,
                 queues: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
                 audit: Optional[Callable[..., Dict[str, Any]]] = None,
                 apply: Optional[Callable[..., Any]] = None,
                 interval: Optional[float] = None, initial: Optional[float] = None):
        self.manager = manager
        self.mesh = mesh
        self.window = window
        self.cfg = cfg
        self.queues = queues
        self.audit = audit or landing_audit.audit
        self.apply = apply
        self.interval = interval
        self.initial = initial if initial is not None else INITIAL
        self.task: Optional[asyncio.Task] = None
        #: The last pass: ``{at, skipped, repos: {...}}``.
        self.last: Optional[Dict[str, Any]] = None

    def start(self) -> None:
        if self.task is None:
            self.task = asyncio.get_running_loop().create_task(
                self._run(), name="landing-audit-clock")

    async def shutdown(self) -> None:
        task, self.task = self.task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _run(self) -> None:
        if self.initial > 0:
            await asyncio.sleep(self.initial)
        while True:
            try:
                self.last = await pools.background(self.pass_once)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 -- one bad pass must not end the clock
                log.exception("landing audit pass failed")
            settings = config(self.cfg)
            await asyncio.sleep(self.interval or settings["interval"])

    # -- one pass -----------------------------------------------------------
    def sweeping(self) -> bool:
        """A sweep holder pauses the pass (its own grants run tests)."""
        window = self.window
        if window is None:
            return False
        try:
            status = window.status() if callable(getattr(window, "status", None)) else None
        except Exception:  # noqa: BLE001 -- an unreadable window does not hide a sweep
            return False
        holders = (status or {}).get("holders") or []
        return any(isinstance(h, dict) and h.get("cls") == SWEEP for h in holders)

    def pass_once(self) -> Dict[str, Any]:
        """Run the audit for every repository with a leader run and write what
        the report says to write. Returns the pass's record; never raises for a
        forge or a queue failure (they are logged and kept in the record)."""
        started = time.time()
        settings = config(self.cfg)
        record: Dict[str, Any] = {"at": started, "skipped": "", "repos": {}}
        if not settings["enabled"]:
            record["skipped"] = "landing_audit_clock is off"
            return record
        if self.sweeping():
            record["skipped"] = "a sweep holds the test window"
            return record
        queues = self.queues() if self.queues else leader_queues(self.manager, self.mesh)
        for common, entry in queues.items():
            checkout = entry.get("checkout") or ""
            if not checkout:
                continue
            try:
                report = self.audit(checkout, base=settings["base"])
            except Exception as exc:  # noqa: BLE001 -- a failing repo does not stop the rest
                log.warning("landing audit failed for %s: %s", checkout, exc)
                record["repos"][common] = {"error": str(exc)}
                continue
            repo_record: Dict[str, Any] = {
                "status": report.get("status"),
                "row_missing": [p.get("number") for p in report.get("row_missing") or []],
                "row_missing_complete": report.get("row_missing_complete"),
                "cannot_tell": report.get("cannot_tell"),
                "runs": {},
            }
            # One line per repository on every pass: with the setting off this
            # is the whole output, and a person can still see what the audit
            # saw without a queue write (the issue's off-state evidence).
            log.info("landing audit %s: status=%s missing=%s complete=%s cannot_tell=%s",
                     checkout, repo_record["status"], repo_record["row_missing"],
                     repo_record["row_missing_complete"], bool(repo_record["cannot_tell"]))
            for run in entry.get("runs") or []:
                scope = run.get("scope")
                run_record: Dict[str, Any] = {"pushed": [], "settled": []}
                if not scope:
                    continue
                rows = run.get("rows") or []
                if settings["enqueue"]:
                    for item in missing_items(report, rows, settings["base"]):
                        if self._push(run, item):
                            run_record["pushed"].append(item["issue"])
                for row in merged_rows(report, scope):
                    if self._settle(run, row["issue"]):
                        run_record["settled"].append(row["issue"])
                for entry_stale in report.get("row_stale_closed") or []:
                    if entry_stale.get("scope") != scope:
                        continue
                    if entry_stale.get("label") == landing_audit.CLOSED:
                        log.info("landing audit: %s row %s names a closed PR #%s",
                                 scope, entry_stale.get("issue"), entry_stale.get("pr_number"))
                repo_record["runs"][scope] = run_record
            if report.get("row_stale_base"):
                repo_record["row_stale_base"] = [r.get("issue") for r in report["row_stale_base"]]
            record["repos"][common] = repo_record
        return record

    def _apply(self, op: str, run: Dict[str, Any], **kwargs) -> Any:
        if self.apply is not None:
            return self.apply(op, run, **kwargs)
        from ..cflow2 import runtime

        return runtime.collection_op(op, "landing", cwd=run.get("cwd"), scope=run.get("scope"),
                                     principal="daemon", session=WRITER, **kwargs)

    def _push(self, run: Dict[str, Any], item: Dict[str, Any]) -> bool:
        try:
            self._apply("push", run, item=item)
        except Exception as exc:  # noqa: BLE001 -- reported, and the next pass retries
            log.warning("landing audit: push %s into %s failed: %s", item["issue"],
                        run.get("scope"), exc)
            return False
        log.info("landing audit: pushed %s (%s) into %s", item["issue"], item["tip"][:12],
                 run.get("scope"))
        return True

    def _settle(self, run: Dict[str, Any], issue: str) -> bool:
        try:
            self._apply("set", run, key=issue, fields={"status": "landed"})
        except Exception as exc:  # noqa: BLE001
            log.warning("landing audit: settle %s in %s failed: %s", issue,
                        run.get("scope"), exc)
            return False
        log.info("landing audit: settled %s in %s (its pull request merged)", issue,
                 run.get("scope"))
        return True
