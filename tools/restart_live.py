"""Restart the live daemon only when a restart would change what it serves.

``improv-leader``'s ``reflect`` step declares ``tools/restart_live.*`` as its
``restart:`` command, and the daemon's RestartClock runs that command the
moment the step is entered -- once per visit, before the step's checklist has
said anything. Until this file existed the two shell wrappers ran ``claunch
daemon restart`` unconditionally, so every round that reached ``reflect``
restarted the daemon, including rounds that had merged nothing (2026-09-11
17:09: the tip differed from the running daemon's commit only in
``.beads/``). A restart takes every attached session's turn down with it, so
one that serves nothing new is pure cost.

The decision is ``tools/deploy_check.py``'s, imported rather than restated,
and it is a one-sided one: the restart is skipped only on the answer that
proves it pointless, and taken on every other::

    0  serving the branch's code      -> nothing to do
    1  serving older code / nothing   -> restart
    2  cannot tell                    -> restart (the old, unconditional
                                         behaviour; a guess must not skip)
    3  the checkout is dirty          -> restart, and say the checklist
                                         will stay red until it is clean

2 is re-read for up to :data:`DEPLOY_RETRY_LIMIT` seconds before it is
believed, and again after the restart command returns, because a daemon that
is starting or stopping has no ``daemon.json`` for a moment
(claunch-jb6dj). The table's meaning is unchanged; only the moment the answer
is read moves.

3 is taken, not skipped, because of a deadlock measured on 2026-09-11 18:03:
``deploy_check`` folds the dirt the daemon *booted* with into its answer, so a
daemon that loaded edited files keeps answering 3 after those files are
committed -- and the only thing that clears boot-time dirt is a restart. A
first version of this file skipped on 3, and the round could not be closed by
committing, nor by forcing ``reflect`` again. Dirt that is still there *now*
is a different matter: the restart goes out (it may carry new commits), but
``deployed`` cannot turn green until somebody commits or sets that dirt aside,
which ``deploy_check`` says in its own words.

The two platform wrappers (``restart_live.ps1``, ``restart_live.sh``) call
this file and pass its exit status through, so the RestartClock's result block
carries the verdict to the run's driver. Exit 0 both when the daemon was
restarted and when it did not need to be: either way the step's checklist
(``deploy_check`` again, polled by the daemon) is what settles ``deployed``.

The restart goes out with ``--reason``: the verdict above and the commits of
``<branch>`` the live daemon does not serve yet (claunch-mm8zv). Run as the
driving session, the restart waits on the web UI's approval gate, and the
person deciding reads that reason on the card -- "these merges are not
live" is what makes approving it an informed click.

The restart keeps the sessions that run in the PTY host (claunch-xnnct.1):
the new daemon adopts them, still running. It adds ``--with-pty-host`` --
ending them and the host, and relaunching them on a new one -- only when the
PTY host would go on running other code than the new daemon loads. That is
the daemon's own answer (``GET /api/daemon/restart-check``, claunch-xnnct.3):
the code id the running host reported against the files on disk now. Only
when the daemon cannot answer (none running, or one older than the check)
does it fall back to comparing :data:`HOST_CODE` between the live daemon's
recorded HEAD and ``<branch>`` with git. The reason says which of the two it
is and why.

This file is the one place in the repository that runs ``claunch daemon
restart`` on a workflow's behalf. It runs as the daemon's child: the v1 and
v2 RestartClocks set ``CLAUNCH_SESSION`` to the driving run's session
(``cflow_clock.RestartClock._execute``, ``cflow2_clock.perform_restart``),
and a RestartClock marker, so a managed run's restart goes through the web
UI's approval gate. A restart typed in a session shell is refused.
An agent session must not run it, or the command inside it, by hand (see
README, "Who may restart or stop the daemon").
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import deploy_check  # noqa: E402  -- tools/deploy_check.py, from the line above

#: What to tell the driver on each answer that still ends in a restart.
#: Keyed by exit code so a new verdict in ``deploy_check`` is a KeyError here
#: (a test pins the set) rather than a silent guess.
_RESTARTING_BECAUSE = {
    deploy_check.NOT_RESTARTED: "restarting: the daemon serves older code than the branch tip",
    deploy_check.CANNOT_TELL: (
        "restarting: deploy_check cannot tell what the daemon serves, and a "
        "restart is the safe side of not knowing"
    ),
    deploy_check.DIRTY: (
        "restarting: the served content is no commit's (dirt at boot, or "
        "dirt now). A restart clears dirt the daemon booted with; dirt that "
        "is still in the checkout keeps the 'deployed' check red until it is "
        "committed or set aside"
    ),
}


#: The PTY host's code: a change here is what a restart that keeps the host
#: would leave unserved, so it restarts with ``--with-pty-host`` instead.
HOST_CODE = ("src/claude_launcher/daemon/ptyhost/", "src/claude_launcher/daemon/pty_backend.py")


def host_code_changed(repo: Path, branch: str, daemon_json: Optional[Path]) -> Optional[list]:
    """The :data:`HOST_CODE` files that differ between what the live daemon
    serves and ``<branch>`` -- or None when that cannot be told (no recorded
    HEAD, git refusing). An empty list means the host's code is the same."""
    try:
        _path, doc = deploy_check._daemon_doc(daemon_json)
        code = doc.get("code")
        head = code.get("head") if isinstance(code, dict) else None
        if not head:
            return None
        out = deploy_check._git(repo, "diff", "--name-only", head, branch, "--", *HOST_CODE)
    except Exception:  # noqa: BLE001 - best effort, as _unserved
        return None
    return [line for line in out.splitlines() if line.strip()]


def host_code_stale(check=None) -> Optional[list]:
    """The daemon's answer to "would a keep restart leave the PTY host on
    other code": the changed paths when it would, an empty list when it
    would not (also when no host is connected), None when the daemon cannot
    say. ``check`` stands in for :func:`daemon_client.restart_check`."""
    try:
        if check is None:
            from claude_launcher import daemon_client

            check = daemon_client.restart_check
        doc = check()
    except Exception:  # noqa: BLE001 - best effort; the git diff is the fallback
        return None
    if not isinstance(doc, dict) or "stale" not in doc:
        return None
    if not doc.get("stale"):
        return []
    return list(doc.get("changed") or []) or ["(the PTY host reports no code id)"]


#: How many unserved commits the reason lists by name before it counts the rest.
UNSERVED_SHOWN = 10


def _unserved(repo: Path, branch: str, daemon_json: Optional[Path]) -> list:
    """``<branch>``'s first-parent commits the live daemon does not serve yet,
    one ``<short sha> <subject>`` line each, newest first. Best effort: any
    failure to tell (no daemon.json, no recorded HEAD, git refusing) is an
    empty list, because the reason is for a person and must not stop the
    restart."""
    try:
        _path, doc = deploy_check._daemon_doc(daemon_json)
        code = doc.get("code")
        head = code.get("head") if isinstance(code, dict) else None
        if not head:
            return []
        out = deploy_check._git(
            repo, "log", "--first-parent", "--format=%h %s", f"{head}..{branch}"
        )
    except Exception:  # noqa: BLE001 - see the docstring
        return []
    return [line for line in out.splitlines() if line.strip()]


#: How long the workflow's ``sweep-idle`` wait (improv-leader-v2, before
#: ``reflect``) polls for running sweep jobs before it lets the restart go to
#: the approval gate anyway (claunch-tafim). It lives in the workflow because
#: ``reflect``'s ``restart.timeout`` is capped at 900 s by the cflow model and
#: a full sweep measured 969.8 s and 1108.4 s in round 41. 1500 s covers one
#: run with ~35% headroom. Past it the gate card names the job a restart
#: interrupts, and the person deciding the card is the one who is asked.
SWEEP_WAIT_LIMIT = 1500

#: ``--sweep-idle`` exit codes, the probe protocol of a workflow ``wait``.
SWEEP_IDLE, SWEEP_BUSY, SWEEP_UNKNOWN = 0, 1, 2


#: How long a ``CANNOT_TELL`` answer is re-read before it is believed
#: (claunch-jb6dj). The old daemon removes ``daemon.json`` on its way out and
#: the new one writes it after it boots, so a read in that window answers
#: "no daemon.json ... nothing is serving". Observed after the restarts in
#: r178, r179 and r187, where re-reading by hand 6-20 s later gave the new
#: daemon's pid and tip. 30 s covers that window with room to spare; the
#: value is a wall clock, and a machine slower than this still ends at
#: ``CANNOT_TELL``, which is what the caller saw before.
DEPLOY_RETRY_LIMIT = 30.0
#: How often the answer is re-read inside :data:`DEPLOY_RETRY_LIMIT`.
DEPLOY_RETRY_INTERVAL = 2.0


def settle_verdict(check, *, limit: float = DEPLOY_RETRY_LIMIT,
                   interval: float = DEPLOY_RETRY_INTERVAL,
                   sleep=time.sleep, monotonic=time.monotonic):
    """``(verdict, message)`` from ``check``, re-read while it says
    ``CANNOT_TELL``. ``message`` is what the last call printed, captured so
    the intermediate answers do not each write a line.

    The retry changes when the answer is read, not what it means: an answer
    other than ``CANNOT_TELL`` is returned at once, and one that never
    settles is returned after ``limit`` seconds exactly as before.
    """
    def once():
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            verdict = check()
        return verdict, (out.getvalue() if verdict == deploy_check.SERVING
                         else err.getvalue())

    verdict, message = once()
    if verdict != deploy_check.CANNOT_TELL:
        return verdict, message
    deadline = monotonic() + limit
    while monotonic() < deadline:
        sleep(interval)
        verdict, message = once()
        if verdict != deploy_check.CANNOT_TELL:
            break
    return verdict, message


def _emit(verdict: int, message: str) -> None:
    """Print a settled ``deploy_check`` message on the stream its verdict
    belongs on (``deploy_check._say``'s rule: SERVING is stdout, the rest
    stderr)."""
    if message:
        (sys.stdout if verdict == deploy_check.SERVING else sys.stderr).write(message)


def running_sweep_jobs(repo: Path, run=subprocess.run, *,
                       since: Optional[float] = None,
                       ignore=()) -> Optional[list]:
    """Ids of this repository's delayed-sweep jobs in status ``running``
    -- the ones a restart would interrupt.

    The pause job counts: a restart interrupts it as it does any other, and
    an interrupted pause job gets another attempt, which lengthens the
    pause. None when the queue cannot be read (no ``claunch``, bad output);
    the caller then restarts as before.

    ``since`` and ``ignore`` drop the jobs the round that is restarting made
    itself (claunch-lrq3r). A round's ``integrate`` enqueues its batch's
    checkpoint sweep in that same round, so an unfiltered list makes
    ``sweep-idle`` wait out its whole limit for work it just started -- and
    the restart then interrupts that job (attempts +1). ``since`` is the
    branch's newest first-parent commit time: a job enqueued at ``integrate``
    is created after it. A job that cannot be dated tags ``0.0`` and stays
    counted, which is the pre-existing behaviour.
    """
    exe = shutil.which("claunch")
    if exe is None:
        return None
    try:
        proc = run(
            [exe, "delayed-sweep", "status", "--repo", str(repo)],
            capture_output=True, text=True, timeout=60,
        )
        doc = json.loads(proc.stdout)
        skipped = set(ignore or ())
        out = []
        for job in doc["jobs"]:
            if job.get("status") != "running" or job.get("id") in skipped:
                continue
            if since is not None:
                try:
                    created = float(job.get("created") or 0.0)
                except (TypeError, ValueError):
                    created = 0.0
                if created >= since:
                    continue
            out.append(job["id"])
        return out
    except Exception:  # noqa: BLE001 - best effort; an unreadable queue must not block
        return None


def own_round_start(repo: Path, branch: str = "master") -> Optional[float]:
    """Epoch of ``branch``'s newest first-parent commit, or None.

    Everything the round merged is at or before this instant, and a sweep job
    its ``integrate`` enqueued is created after it, so ``created >= this``
    separates the round's own jobs from an earlier round's. None when git
    cannot answer; the caller then counts every running job, as before.
    """
    try:
        out = deploy_check._git(
            repo, "log", "-1", "--first-parent", "--format=%ct", branch
        )
        return float(out.strip())
    except (LookupError, ValueError):
        return None


def restart_reason(
    verdict: int, unserved: list, host_changed: Optional[list] = None,
    sweeping: Optional[list] = None,
) -> str:
    """What the approval card shows: why this restart is needed, and what
    it does with the PTY host (``host_changed``: :func:`host_code_stale`, or
    :func:`host_code_changed` when the daemon cannot answer)."""
    lines = [_RESTARTING_BECAUSE[verdict]]
    if sweeping:
        lines.append(
            f"WARNING: sweep job(s) {', '.join(sweeping)} are running; this "
            f"restart interrupts them (attempts +1)"
        )
    if host_changed:
        lines.append(
            f"with the PTY host: its code changed ({', '.join(host_changed[:5])}"
            + (", ..." if len(host_changed) > 5 else "")
            + "), so the sessions end and are relaunched on a new host"
        )
    elif host_changed is None:
        lines.append("keeping the PTY host (whether its code changed cannot be told)")
    if unserved:
        lines.append(f"commits the live daemon does not serve yet ({len(unserved)}):")
        lines += [f"  {line}" for line in unserved[:UNSERVED_SHOWN]]
        if len(unserved) > UNSERVED_SHOWN:
            lines.append(f"  ... and {len(unserved) - UNSERVED_SHOWN} more")
    return "\n".join(lines)


#: Exit status when a restart hold stopped the restart (claunch-uvm1o); the
#: same value as ``restart_hold.HOLD_EXIT``, which a test pins.
HOLD_EXIT = 5


def standing_hold(read=None) -> Optional[dict]:
    """The restart hold that stands now (``claunch daemon restart-hold``), as
    ``restart_hold.status`` reports it, or None. Best effort: a hold that
    cannot be read is no hold, which is the behaviour before holds existed."""
    try:
        if read is None:
            from claude_launcher.daemon import restart_hold

            read = restart_hold.status
        doc = read()
    except Exception:  # noqa: BLE001 - see the docstring
        return None
    return doc if isinstance(doc, dict) and doc.get("active") else None


def _restart_command(reason: str = "", *, with_pty_host: bool = False) -> list:
    exe = shutil.which("claunch")
    if exe is None:
        raise LookupError("claunch is not on PATH; nothing can restart the daemon")
    command = [exe, "daemon", "restart"]
    if with_pty_host:
        command.append("--with-pty-host")
    if reason:
        command += ["--reason", reason]
    return command


def main(argv: Optional[list] = None, *, run=subprocess.call, check=None,
         jobs=None, deploy=None, sleep=time.sleep,
         monotonic=time.monotonic, hold=None) -> int:
    jobs = jobs or running_sweep_jobs
    ap = argparse.ArgumentParser(
        prog="restart_live",
        description="restart the live daemon if it is serving older code than <branch>",
    )
    ap.add_argument("--repo", type=Path, default=Path("."))
    ap.add_argument("--branch", default="master")
    ap.add_argument("--daemon-json", type=Path, default=None)
    ap.add_argument("--allow-dirty", default=None, metavar="PATHS|sha1:HEX")
    ap.add_argument(
        "--sweep-idle", action="store_true",
        help="probe only: exit 0 when no sweep job of --repo is running, 1 when "
             "one is, 2 when the queue cannot be read; restarts nothing",
    )
    ap.add_argument(
        "--skip-own-round", action="store_true",
        help="with --sweep-idle: do not count jobs this round enqueued itself "
             "(created at or after the branch's newest first-parent commit)",
    )
    ap.add_argument(
        "--dry-run", action="store_true",
        help="say what would happen and exit 0 without restarting anything",
    )
    args = ap.parse_args(argv)

    since = None
    if args.skip_own_round:
        since = own_round_start(args.repo, args.branch)
        if since is None:
            print("cannot read the branch's newest commit; every running job counts",
                  file=sys.stderr)

    if args.sweep_idle:
        running = jobs(args.repo, since=since)
        if running is None:
            print("cannot read the sweep queue", file=sys.stderr)
            return SWEEP_UNKNOWN
        if running:
            print(f"sweep job(s) running: {', '.join(running)}")
            return SWEEP_BUSY
        print("no sweep job is running")
        return SWEEP_IDLE

    check_argv = ["--repo", str(args.repo), "--branch", args.branch]
    if args.daemon_json is not None:
        check_argv += ["--daemon-json", str(args.daemon_json)]
    if args.allow_dirty is not None:
        check_argv += ["--allow-dirty", args.allow_dirty]
    if deploy is None:
        def deploy():
            return deploy_check.main(check_argv)
    verdict, message = settle_verdict(
        deploy, limit=0.0 if args.dry_run else DEPLOY_RETRY_LIMIT,
        sleep=sleep, monotonic=monotonic,
    )
    _emit(verdict, message)

    if verdict == deploy_check.SERVING:
        print("no restart needed: the daemon already serves this code")
        return 0
    # A restart hold (claunch-uvm1o) stops the restart, never the verdict:
    # the daemon's RestartClock waits for the hold to end and runs this
    # command again, and the merges that pile up meanwhile go out together.
    held = standing_hold(hold)
    if held is not None:
        print(f"hold: a restart hold stands until {held.get('until')} "
              f"(session {held.get('session') or '?'}, reason: "
              f"{held.get('reason') or '-'}); not restarting"
              + ("" if args.dry_run else
                 f"; exit {HOLD_EXIT}, the RestartClock runs this again when it ends"))
        return 0 if args.dry_run else HOLD_EXIT
    host_changed = host_code_stale(check)
    if host_changed is None:
        host_changed = host_code_changed(args.repo, args.branch, args.daemon_json)
    sweeping = [] if args.dry_run else (jobs(args.repo, since=since) or [])
    reason = restart_reason(
        verdict, _unserved(args.repo, args.branch, args.daemon_json), host_changed,
        sweeping,
    )
    print(reason, file=sys.stderr)
    with_host = bool(host_changed)
    if args.dry_run:
        print("dry run: would run 'claunch daemon restart"
              + (" --with-pty-host" if with_host else "") + "' now; not doing it")
        return 0

    try:
        command = _restart_command(reason, with_pty_host=with_host)
    except LookupError as exc:
        print(f"cannot restart: {exc}", file=sys.stderr)
        return 1
    print(f"running: {' '.join(command[:3])} (reason above)", flush=True)
    code = int(run(command))
    if code == 0:
        # The restart command returns when the new daemon answers. Its
        # ``daemon.json`` can still be a moment away, so read the new
        # daemon's verdict now rather than leaving "cannot tell" on the
        # record for the deployed-wait step to re-read (claunch-jb6dj).
        after, after_message = settle_verdict(deploy, sleep=sleep, monotonic=monotonic)
        _emit(after, after_message)
        if after == deploy_check.CANNOT_TELL:
            print(f"the new daemon did not answer deploy_check within "
                  f"{DEPLOY_RETRY_LIMIT:.0f}s; deployed-wait re-checks", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
