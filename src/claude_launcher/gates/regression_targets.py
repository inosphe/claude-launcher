"""Which failed delayed-sweep jobs does the leader's handle-regression take?

``improv-leader-v2``'s standby picks ``handle-regression`` when a failed sweep
job has no fix issue yet, and that step files a P1 fix issue and a worker for
every such job. Both were prose over ``claunch delayed-sweep status``: every
failed job in the queue was a target, however old. A failed job is never
retired by the queue on its own (``trim`` keeps verdict rows, and ``cancel``
refuses a job that already has a verdict), so a job that failed weeks ago --
whose SHA master has long since moved past -- stayed a target on every standby
and asked for a fix worker against a tree nobody runs (th-d21c72, the user's
recommendation C2, claunch-cqaij).

This gate is the one reading both places use. It reads the queue (read-only,
:meth:`claude_launcher.delayed_sweep.Queue.status`) for one repository and
splits the ``failed`` jobs by age, measured from the job's ``created`` time:

* ``targets`` -- failed jobs created within ``--max-age-days`` (default 7):
  handle-regression's candidates. Whether a fix issue already exists is the
  step's own board search; this gate does not read the board.
* ``stale`` -- failed jobs older than that: not handle-regression's. They stay
  in the queue as they are; the leader names them in its retrospective report.

Exit code, following the other gates of these workflows: 0 at least one
target, 1 no target (no failed job, or only stale ones), 2 could not tell (the
queue could not be read). The answer is one JSON object on stdout.

``--jobs`` takes the job list as JSON (``-`` for stdin) instead of the queue,
which is how the tests give a queue without a daemon home; ``--now`` fixes the
clock (epoch seconds).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

#: At least one failed job is young enough to be handle-regression's.
TARGETS = 0
#: No failed job is young enough (none failed, or every one is stale).
NONE = 1
#: The queue could not be read.
CANNOT_TELL = 2

#: The age past which a failed job is no longer handle-regression's
#: (th-d21c72 C2: "생성 후 7일").
MAX_AGE_DAYS = 7.0

DAY = 86400.0

#: The fields each listed job carries -- enough to file the fix issue
#: (handle-regression step 2) without a second read of the queue.
FIELDS = ("id", "sha", "issue", "owner", "created", "receipt", "covered_by", "browser")


def _brief(job: Dict[str, Any], now: float) -> Dict[str, Any]:
    row = {k: job.get(k) for k in FIELDS}
    created = _created(job)
    row["age_days"] = round((now - created) / DAY, 2) if created is not None else None
    return row


def _created(job: Dict[str, Any]) -> Optional[float]:
    try:
        value = float(job.get("created"))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def split(jobs: Iterable[Dict[str, Any]], now: float,
          max_age_days: float = MAX_AGE_DAYS) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """``(targets, stale)`` of the ``failed`` jobs in ``jobs``.

    A job is stale when it was created more than ``max_age_days`` before
    ``now``. A failed job with no readable ``created`` is a target: an age this
    cannot read has not shown the job is old, and dropping it would hide a
    failure from the leader."""
    limit = max_age_days * DAY
    targets: List[Dict[str, Any]] = []
    stale: List[Dict[str, Any]] = []
    for job in jobs:
        if job.get("status") != "failed":
            continue
        created = _created(job)
        if created is not None and now - created > limit:
            stale.append(_brief(job, now))
        else:
            targets.append(_brief(job, now))
    return targets, stale


def judge(jobs: Iterable[Dict[str, Any]], now: float,
          max_age_days: float = MAX_AGE_DAYS) -> Tuple[int, Dict[str, Any]]:
    targets, stale = split(jobs, now, max_age_days)
    answer = {"max_age_days": max_age_days, "now": now,
              "targets": targets, "stale": stale}
    return (TARGETS if targets else NONE), answer


def jobs_from_queue(repo: str) -> Tuple[Optional[List[Dict[str, Any]]], str]:
    try:
        from claude_launcher.delayed_sweep import Queue
        return list(Queue().status(repo)["jobs"]), ""
    except Exception as exc:  # noqa: BLE001 -- any failure is "cannot tell"
        return None, f"the delayed-sweep queue could not be read: {exc}"


def _parse_jobs_arg(text: str) -> Tuple[Optional[List[Dict[str, Any]]], str]:
    raw = sys.stdin.read() if text == "-" else text
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        return None, f"--jobs is not JSON: {exc}"
    if isinstance(doc, dict):
        doc = doc.get("jobs")
    if not isinstance(doc, list) or not all(isinstance(j, dict) for j in doc):
        return None, "--jobs must be a JSON list of job objects (or {\"jobs\": [...]})"
    return doc, ""


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Which failed delayed-sweep jobs are young enough for "
                    "handle-regression? 0 some, 1 none, 2 cannot tell.")
    parser.add_argument("--repo", default=None,
                        help="the repository whose queue is read (default: the "
                             "working directory)")
    parser.add_argument("--jobs", default=None, metavar="JSON",
                        help="the job list as JSON, '-' for stdin, instead of the queue")
    parser.add_argument("--max-age-days", type=float, default=MAX_AGE_DAYS,
                        help=f"a failed job older than this is stale (default {MAX_AGE_DAYS:g})")
    parser.add_argument("--now", type=float, default=None,
                        help="the clock, epoch seconds (default: now)")
    args = parser.parse_args(argv)

    if args.jobs is not None:
        jobs, why = _parse_jobs_arg(args.jobs)
    else:
        jobs, why = jobs_from_queue(args.repo or os.getcwd())
    if jobs is None:
        print(f"cannot tell: {why}", file=sys.stderr)
        return CANNOT_TELL

    now = args.now if args.now is not None else time.time()
    code, answer = judge(jobs, now, args.max_age_days)
    print(json.dumps(answer, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
