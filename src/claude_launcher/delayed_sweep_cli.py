"""Record, inspect and execute immutable post-merge verification jobs.

This is the queue tool's command line, shipped inside the package so a target
repository needs no copy of it. ``claunch delayed-sweep <action>`` is the
installed spelling; ``python -m claude_launcher.delayed_sweep_cli`` is the
same entry point the daemon's runner uses. A checkout's
``tools/delayed_sweep.py`` is a thin wrapper over this module, kept so the
older spelling in workflows and notices still runs (claunch-sr6ex).

What stays outside the package: the sweep itself (``tools/sweep.py`` of the
repository the job verifies). ``enqueue`` records that path with the job and
``run_one`` imports it to produce and read the receipt, so it is resolved
from the target repository (``--repo``'s ``tools/sweep.py`` unless ``--tool``
names another), never from this module's own location.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from .delayed_sweep import Queue, git, run_one


def check_commit(repo, sha):
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("checkpoint requires a full commit SHA")
    if git(repo, "rev-parse", f"{sha}^{{commit}}") != sha:
        raise ValueError("checkpoint SHA does not name a commit")
    if not Queue.contains(repo, sha, "refs/heads/master"):
        raise ValueError("checkpoint commit is not contained in master")


def merge_sha_of(repo, item):
    """Full SHA of a reported merge that is in master and has the requested tip as second parent."""
    sha = item["merge_sha"]
    check_commit(repo, sha)
    parents = git(repo, "show", "-s", "--format=%P", sha).split()
    if len(parents) != 2 or parents[1] != item["tip"]:
        raise ValueError("merge second parent does not match the requested tip")
    return sha


def find_job(queue, repo, sha):
    matches = [j for j in queue.status(repo)["jobs"] if j["sha"] == sha]
    if not matches or matches[0]["status"] == "pending":
        raise ValueError(f"merge {sha} has no queued checkpoint")
    return matches[0]


def load_record(args):
    """The reported record from --env NAME, --json TEXT or --file PATH."""
    if args.json is not None:
        return json.loads(args.json)
    if args.file is not None:
        return json.loads(args.file.read_text())
    return json.loads(os.environ[args.env])


def record_items(value):
    repo = Path(value["repo"])
    items = value["merges"]
    if not repo.is_absolute() or not items:
        raise ValueError("batch requires an absolute repo and nonempty items")
    return repo, items


def classify(queue, value):
    """Sort a reported merges record into ok / missing / mismatch / conflict / invalid.

    ok        every row names its merge's one job (the gate would pass)
    missing   a merge has no queued job or its fixed ref is gone: enqueue the same SHA again
    mismatch  only the report is wrong: several rows share one merge, or a row names a
              different issue than the merge's job while the job's own issue is in the report;
              ``suggested`` regroups the rows into one row per merge, keeping job.issue
    conflict  a row names an issue that is not the job's and the job's issue is not reported
    invalid   not a merge of its tip into master, or the fixed ref moved: nothing to repair here
    Never writes: no job, ref or label is created or changed."""
    repo, items = record_items(value)
    rows, groups = [], {}
    for item in items:
        row = {"issue": item.get("issue"), "merge_sha": item.get("merge_sha"), "tip": item.get("tip")}
        rows.append(row)
        try:
            sha = merge_sha_of(repo, item)
        except (ValueError, KeyError, subprocess.CalledProcessError) as exc:
            row.update(kind="invalid", problem=str(exc))
            continue
        try:
            job = find_job(queue, repo, sha)
        except ValueError as exc:
            row.update(kind="missing", problem=str(exc))
            continue
        row["job_issue"] = job["issue"]
        try:
            ref_sha = git(repo, "rev-parse", job["ref"])
        except subprocess.CalledProcessError:
            row.update(kind="missing", problem=f"fixed ref {job['ref']} is gone")
            continue
        if ref_sha != sha:
            row.update(kind="invalid", problem=f"fixed ref {job['ref']} moved")
            continue
        groups.setdefault(sha, []).append(row)
        row["kind"] = "ok" if job["issue"] == item["issue"] else "mismatch"
    for sha, group in groups.items():
        if any(r["kind"] == "ok" for r in group):
            for r in group:
                if r["kind"] == "mismatch":
                    r["problem"] = f"merge {sha} is already reported as {group[0]['job_issue']}"
        else:
            for r in group:
                r["kind"] = "conflict"
                r["problem"] = f"merge {sha} belongs to {r['job_issue']}, which this report does not name"
    kinds = {r["kind"] for r in rows}
    for kind in ("invalid", "missing", "conflict", "mismatch"):
        if kind in kinds:
            break
    else:
        kind = "ok"
    result = {"class": kind, "rows": rows}
    if kind == "mismatch":
        merged = []
        for sha, group in groups.items():
            first = next(r for r in group if r["kind"] == "ok")
            src = [i for i in items if i["merge_sha"] == sha]
            also = [a for i in src for a in i.get("also", [])]
            also += [r["issue"] for r in group if r["kind"] != "ok"]
            also = [a for n, a in enumerate(also) if a != first["issue"] and a not in also[:n]]
            row = {"issue": first["issue"], "tip": first["tip"], "merge_sha": sha}
            if also:
                row["also"] = also
            merged.append(row)
        result["suggested"] = {**{k: v for k, v in value.items() if k != "merges"}, "merges": merged}
    return result


def check_merges(queue, value):
    """Advisory pre-report shape check of a merges record; reads only."""
    repo, items = record_items(value)
    if "master" in value:
        check_commit(repo, value["master"])
    seen = {}
    for item in items:
        issue, sha = item["issue"], merge_sha_of(repo, item)
        if sha in seen:
            raise ValueError(f"merge {sha} is reported twice ({seen[sha]}, {issue}): one row per "
                             "merge, other issues of the same branch and tip go in also")
        seen[sha] = issue
        also = item.get("also", [])
        if not isinstance(also, list) or not all(isinstance(a, str) for a in also) or issue in also:
            raise ValueError("also must list other issue ids of the same merge")
        try:
            job = find_job(queue, repo, sha)
        except ValueError:
            continue  # not enqueued yet: the gate owns that
        if job["issue"] != issue:
            raise ValueError(f"merge {sha} already belongs to {job['issue']}: report that issue")
    return {"checked": len(items)}


def daemon_sync_pause(repo):
    """The daemon's answer to ``GET /api/reposync/pause`` for ``repo``, or None
    when no daemon runs (then no sync agent runs either). A daemon that is up
    but does not answer refuses: a pause it could not report is not absent."""
    from urllib.parse import quote
    from claude_launcher import daemon_client
    client, report = daemon_client.connect_with_diagnosis()
    if client is None:
        if daemon_client.is_absent(report):
            return None
        raise ValueError(f"the daemon did not answer the sync pause check ({report.get('state')}); "
                         "defer this candidate and admit it again")
    try:
        return client.get("/api/reposync/pause?repo=" + quote(str(Path(repo).resolve()), safe=""))
    except daemon_client.DaemonClientError as exc:
        if getattr(exc.__cause__, "code", None) == 404:
            # a daemon started before the route existed has no sync pause to report
            print("delayed sweep: the daemon does not report sync pauses yet "
                  "(restart it to enable them)", file=sys.stderr)
            return None
        raise ValueError(f"sync pause check failed: {exc}; defer this candidate") from exc


def admit_state(queue, repo, sync_pause=daemon_sync_pause):
    """What ``admit --repo`` without ``--issue`` prints (claunch-0vlgr): the
    regression pause and the sync merge pauses of ``repo``, read-only.

    ``open`` is True when an ordinary candidate would be admitted, False when
    a pause refuses it, and None when the sync pause could not be read;
    ``paused`` is its negation (None when ``open`` is None). The
    exit code of this mode is 0 whenever the state was printed: it does not
    say open or closed (that is ``open``), so it never collides with the
    0 admitted / 2 refused of a call that names ``--issue``."""
    pause = next(iter(queue.status(repo)["pauses"]), None)
    if pause is None:
        regression = {"state": "none", "job": None, "repair_issue": None, "cleared_sha": None}
    else:
        regression = {"state": "active" if pause["job"] else "cleared",
                      "job": pause["job"] or None, "repair_issue": pause["repair_issue"],
                      "cleared_sha": pause["cleared_sha"]}
    try:
        answer = sync_pause(repo) or {}
    except ValueError as exc:
        sync = {"state": "unknown", "error": str(exc), "pauses": []}
    else:
        held = (answer.get("pauses") or [answer["pause"]]) if answer.get("paused") else []
        sync = {"state": "paused" if held else "none", "pauses": held}
    if regression["state"] == "active" or sync["state"] == "paused":
        is_open = False
    elif sync["state"] == "unknown":
        is_open = None
    else:
        is_open = True
    # ``paused`` is ``open`` turned over and said out loud: a reader who
    # only sees exit 0 must still find "paused": true in the output.
    return {"repo": str(Path(repo).resolve()), "read_only": True, "open": is_open,
            "paused": None if is_open is None else not is_open,
            "regression_pause": regression, "sync_pause": sync}


#: How many failing test lines ``check-pause`` carries from the pause job's detail.
PAUSE_FAILURES_SHOWN = 5


def failure_lines(detail, limit=PAUSE_FAILURES_SHOWN):
    """The first ``limit`` failing-test lines of a job's ``detail``, and how many
    there were. ``detail`` is a JSON list of ``FAILED ...`` lines for a sweep
    that ran, or free text (a runner error, a remeasure note): free text is one
    line."""
    if not detail:
        return [], 0
    try:
        lines = json.loads(detail)
    except (TypeError, ValueError):
        lines = None
    if not isinstance(lines, list):
        lines = [str(detail)]
    lines = [str(line) for line in lines]
    return lines[:limit], len(lines)


def landing_requested(cwd, scope):
    """The issues of the ``requested`` rows in the ``landing`` collection of the
    v2 run in (``cwd``, ``scope``); an empty set when there is no such run.

    ``check-pause --wake-on-landing`` reads it from the probe of
    improv-leader-v2's ``merge-paused`` wait, whose environment names the run
    (``CFLOW2_SCOPE``) and whose working directory is the run's own."""
    from .cflow2 import store as store2

    if not scope:
        return set()
    st = store2.RunStore(cwd, scope)
    if not st.exists():
        return set()
    landing = (st.load_state().get("collections") or {}).get("landing") or {}
    return {str(item.get("issue") or "") for item in landing.get("items") or []
            if isinstance(item, dict) and item.get("status") == "requested"} - {""}


def pause_state(queue, repo, requested=None):
    """What ``check-pause`` prints: the repository's regression pause.

    ``paused`` is True while a failed post-merge sweep stops every merge but
    the repair issue's (``pauses.job`` set). The pause job's SHA, issue and
    first failing tests ride along so a reader does not need the whole
    ``status`` dump. ``requested`` (the landing queue's requested issues, or
    None when not read) sets ``repair_requested``: the repair issue's landing
    request is waiting -- the one merge a paused leader can still make."""
    pause = next(iter(queue.status(repo)["pauses"]), None)
    state = {"paused": bool(pause and pause["job"]), "job": None, "sha": None, "issue": None,
             "repair_issue": None, "cleared_sha": (pause or {}).get("cleared_sha"),
             "failures": [], "failure_count": 0, "repair_requested": None}
    if not state["paused"]:
        return state
    state["job"] = pause["job"]
    state["repair_issue"] = pause["repair_issue"]
    try:
        row = queue.get(pause["job"])
    except ValueError:
        row = None
    if row is not None:
        state["sha"] = row["sha"]
        state["issue"] = row["issue"]
        state["failures"], state["failure_count"] = failure_lines(row["detail"])
    if requested is not None:
        state["repair_requested"] = bool(pause["repair_issue"]
                                         and pause["repair_issue"] in requested)
    return state


def admit(queue, repo, issue, sync_pause=daemon_sync_pause):
    """The regression pause (``Queue.admit``), then the sync merge pause
    (claunch-z6da6): while a Workspaces sync agent stands in prepare..execute,
    only that sync's own issue may merge."""
    queue.admit(repo, issue)
    answer = sync_pause(repo) or {}
    pauses = (answer.get("pauses") or [answer["pause"]]) if answer.get("paused") else []
    for pause in pauses:
        if pause.get("issue") != issue:
            from claude_launcher.daemon import reposync_pause
            raise ValueError(reposync_pause.refusal(pause))


VERDICTS = ("passed", "failed", "stuck", "cancelled")


def job_state(queue, ident):
    """A job's own verdict state; a covered merge reports its batch tip's."""
    row = queue.get(ident)
    if row["status"] == "covered":
        tip = queue.get(row["covered_by"])
        return {"job": ident, "status": tip["status"], "tip": tip["id"], "done": tip["status"] in VERDICTS}
    return {"job": ident, "status": row["status"], "tip": ident, "done": row["status"] in VERDICTS}


def window_entries(sha, ref):
    """(holders, queue) entries of the daemon's test window that name this job, or None."""
    try:
        from claude_launcher import daemon_client
        client, _ = daemon_client.connect_with_diagnosis()
        if client is None:
            return None
        status = client.get("/api/window")
    except Exception:
        return None
    def mine(entry):
        label = str(entry.get("label") or "")
        return sha in label or ref in label
    holders = [e for e in status.get("holders") or [] if mine(e)]
    waiting = [i for i, e in enumerate(status.get("queue") or [], 1) if mine(e)]
    return holders, waiting, len(status.get("holders") or []), len(status.get("queue") or [])


def nudge_text(queue, ident):
    """The reminder a sweep-watching session reads on every wake-up.

    A session whose sweep holds the test window is told to leave it alone; one
    still waiting for the window is told it has nothing to do but stay. Both are
    told the exit conditions, because an idle session is held (ended) by the
    daemon and only a message or a workflow notice brings it back."""
    state = job_state(queue, ident)
    row = queue.get(state["tip"])
    head = f"sweep job {row['id']} ({row['sha'][:12]}, {1 + len(queue.members(row['id']))} merge(s))"
    if state["done"]:
        return (f"DONE: {head} is {state['status']}. Read claunch delayed-sweep status for the "
                "receipt and report it; there is nothing left to wait for.")
    window = window_entries(row["sha"], row["ref"])
    if row["status"] == "running" and window and window[0]:
        return (f"TEST WINDOW HELD: {head} is running and holds the sweep window. Do not kill, "
                "restart or re-run it, and do not start any other test: a second sweep invalidates "
                "both. The result arrives through the queue. Wait for the next wake-up.")
    if window and window[1]:
        return (f"WAITING FOR WINDOW: {head} is number {window[1][0]} of {window[3]} in the test "
                "window queue (sweeps rank below unit tests, so the wait can be long). "
                "Nothing is wrong and nothing needs doing. Stay in the workflow's wait.")
    return (f"QUEUED: {head} is {row['status']} and not yet in the window queue; the daemon starts "
            "it when the window is idle. Nothing needs doing. Stay in the workflow's wait.")


def sweep_tool(repo, explicit=None):
    """The sweep module an ``enqueue`` records for the job.

    It is the verified repository's own ``tools/sweep.py``: ``run_one`` imports
    it to build the command, run it and read the receipt, and a repository's
    sweep is defined by that repository. This module's directory used to answer
    the question for a checkout that ran the tool from ``tools/``; the package
    has no sweep of its own, so the answer is resolved from ``--repo`` (or
    ``--tool``) and a missing file is refused here rather than retried by the
    runner forever."""
    path = Path(explicit) if explicit is not None else Path(repo) / "tools" / "sweep.py"
    path = path.resolve()
    if not path.is_file():
        raise ValueError(f"no sweep module at {path}: pass --tool <path to sweep.py>")
    return path


def take_database(argv):
    """``(--database value, argv without it)``.

    ``claunch delayed-sweep <action> ...`` passes everything after the command
    name straight through (``argparse.REMAINDER``), so an option placed after
    the action would reach the sub-command's parser, which does not declare it.
    Taking it out up front lets ``--database`` sit wherever the caller writes
    it, in either ``--database X`` or ``--database=X`` form."""
    rest: list = []
    database = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--database" and i + 1 < len(argv):
            database = Path(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--database="):
            database = Path(arg.split("=", 1)[1])
            i += 1
            continue
        rest.append(arg)
        i += 1
    return database, rest


def main(argv=None):
    database, argv = take_database(list(sys.argv[1:] if argv is None else argv))
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("enqueue", "admit", "repair", "release", "status"):
        p = sub.add_parser(action)
        p.add_argument("--repo", type=Path, required=True)
        if action in ("enqueue", "repair"):
            p.add_argument("--issue", required=True)
        if action == "admit":
            # Without --issue, admit only reports the pauses (claunch-0vlgr):
            # a usage error exited 2 like a refusal and was read as one.
            p.add_argument("--issue", help="the candidate to admit (exit 0 admitted, 2 refused); "
                                           "omit it to print the pause state read-only")
        if action == "enqueue":
            p.add_argument("--merge", required=True)
            p.add_argument("--owner", default=os.environ.get("CLAUNCH_SESSION"))
            p.add_argument("--command")
            p.add_argument("--tool", type=Path,
                           help="the sweep module the job runs; default: <repo>/tools/sweep.py")
        if action in ("repair", "release"):
            p.add_argument("--job", required=True)
        if action == "release":
            p.add_argument("--reason", required=True)
    p = sub.add_parser("cancel", help="drop a job that will never reach a verdict")
    p.add_argument("--job", required=True)
    p.add_argument("--reason", required=True)
    p = sub.add_parser("requeue", help="give a stuck or cancelled job fresh attempts")
    p.add_argument("--job", required=True)
    p = sub.add_parser("stop", help="end a running sweep (operator, any owner): kill its runner "
                       "and pytest tree; --requeue puts it back to wait for an idle window")
    p.add_argument("--job", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--requeue", action="store_true",
                   help="queue the job again instead of leaving it cancelled")
    p = sub.add_parser("list", help="the running and waiting sweeps, every owner")
    p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("retry-watcher",
                       help="ask again for the watching session a final refusal denied")
    p.add_argument("--job", required=True)
    p = sub.add_parser("remeasure", help="measure the active pause job's SHA again (leader action, once)")
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--job", required=True)
    p.add_argument("--reason", required=True)
    p = sub.add_parser("check-batch")
    p.add_argument("--env", required=True)
    p = sub.add_parser("check-pause",
                       help="exit 0 when no failed sweep pauses the repository, 1 while one does")
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--wake-on-landing", action="store_true",
                   help="exit 0 as well while the pause's repair issue has a requested landing "
                        "row in the v2 run named by CFLOW2_SCOPE (the probe's own run)")
    for action in ("check-enqueued", "check-merges"):
        p = sub.add_parser(action)
        source = p.add_mutually_exclusive_group(required=True)
        source.add_argument("--env")
        source.add_argument("--json")
        source.add_argument("--file", type=Path)
        if action == "check-enqueued":
            p.add_argument("--classify", action="store_true",
                           help="print the class (ok/missing/mismatch/conflict/invalid) and exit 2 unless ok")
    p = sub.add_parser("unbatch", help="release the merges a failed batch tip covered so each is swept alone")
    p.add_argument("--job", required=True)
    p = sub.add_parser("job-state", help="exit 0 once the job (or its batch tip) has a verdict, 1 while it waits")
    p.add_argument("--job", required=True)
    p = sub.add_parser("suspects", help="merges that can have broken a failed sweep, and the merges stacked on it")
    p.add_argument("--job", required=True)
    p = sub.add_parser("nudge", help="print the reminder for a session watching this sweep job")
    p.add_argument("--job", required=True)
    p = sub.add_parser("run-one")
    p.add_argument("--job", required=True)
    p.add_argument("--scratch", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        queue = Queue(database)
        if args.action == "enqueue":
            result = queue.enqueue(args.repo, args.merge, args.issue, args.owner or "",
                                   sweep_tool(args.repo, args.tool), args.command)
        elif args.action == "admit" and args.issue is None:
            result = admit_state(queue, args.repo)
        elif args.action == "admit":
            admit(queue, args.repo, args.issue)
            result = {"admitted": args.issue}
        elif args.action == "repair":
            queue.repair(args.repo, args.job, args.issue)
            result = {"repair_issue": args.issue, "job": args.job}
        elif args.action == "release":
            queue.release(args.repo, args.job, args.reason)
            result = {"released": args.job}
        elif args.action == "cancel":
            queue.cancel(args.job, args.reason)
            result = queue.get(args.job)
        elif args.action == "requeue":
            queue.requeue(args.job)
            result = queue.get(args.job)
        elif args.action == "stop":
            result = queue.operator_stop(args.job, args.reason, requeue=args.requeue)
        elif args.action == "list":
            result = queue.operator_view(limit=args.limit)
        elif args.action == "retry-watcher":
            queue.retry_watcher(args.job)
            row = queue.get(args.job)
            # The status is what makes the answer checkable: a bump is only
            # worth anything on a status the daemon gives a watcher to, and
            # ``retry_watcher`` refuses the rest (claunch-k3acp.1).
            result = {"job": args.job, "generation": row["generation"], "status": row["status"]}
        elif args.action == "unbatch":
            result = queue.unbatch(args.job)
        elif args.action == "job-state":
            result = job_state(queue, args.job)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["done"] else 1
        elif args.action == "suspects":
            result = queue.suspects(args.job)
        elif args.action == "nudge":
            print(nudge_text(queue, args.job))
            return 0
        elif args.action == "remeasure":
            queue.remeasure(args.repo, args.job, args.reason)
            result = queue.get(args.job)
        elif args.action == "status":
            result = queue.status(args.repo)
        elif args.action == "check-pause":
            requested = None
            if args.wake_on_landing:
                requested = landing_requested(os.getcwd(), os.environ.get("CFLOW2_SCOPE", ""))
            result = pause_state(queue, args.repo, requested)
            print(json.dumps(result, ensure_ascii=False))
            return 1 if result["paused"] and not result["repair_requested"] else 0
        elif args.action == "check-merges":
            result = check_merges(queue, load_record(args))
        elif args.action == "check-enqueued" and args.classify:
            result = classify(queue, load_record(args))
            if result["class"] != "ok":
                print(json.dumps(result, ensure_ascii=False))
                return 2
        elif args.action in ("check-batch", "check-enqueued"):
            value = json.loads(os.environ[args.env]) if args.action == "check-batch" else load_record(args)
            repo = Path(value["repo"])
            items = value["batch"] if args.action == "check-batch" else value["merges"]
            if not repo.is_absolute() or not items:
                raise ValueError("batch requires an absolute repo and nonempty items")
            if args.action == "check-enqueued" and "master" in value:
                check_commit(repo, value["master"])
            for item in items:
                if args.action == "check-batch":
                    admit(queue, repo, item["issue"])
                else:
                    sha = merge_sha_of(repo, item)
                    job = find_job(queue, repo, sha)
                    if job["issue"] != item["issue"] or git(repo, "rev-parse", job["ref"]) != sha:
                        raise ValueError("verification checkpoint does not match the merge")
            result = {"checked": len(items)}
        else:
            run_one(queue, args.job, args.scratch)
            result = queue.get(args.job)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (ValueError, LookupError, OSError, subprocess.CalledProcessError) as exc:
        print(f"delayed sweep: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
