"""Drain the durable sweep queue without holding a leader's workflow task."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import time
from pathlib import Path

from ..delayed_sweep import (BATCH_SETTLE, BATCH_SIZE, KIND_COMMAND, NOTIFIED, Queue,
                           auto_unbatch_policy, queue_policy)
from .. import config, git_identity, store, test_window
from . import instance_manifest, paths, pools
from .session import delivery_wake

log = logging.getLogger("claunch.daemon.delayed_sweep")


def _ensure_git_identity(env):
    """Give the runner a commit identity when git resolves none in `env`.

    The daemon has no GIT_CONFIG_GLOBAL, so tests that commit in scratch
    repositories fail with "Author identity unknown". A configured identity
    is left alone. The rule is shared with the engine's own commands
    (:func:`claude_launcher.git_identity.ensure_git_identity`, claunch-hq7aw);
    this wrapper keeps the runner's name and the seam a test patches to hold
    the lookup off the event loop.
    """
    git_identity.ensure_git_identity(env, name=git_identity.SWEEP_NAME,
                                     email=git_identity.SWEEP_EMAIL)


#: The queue tool's module inside the package. The runner used to be the
#: verified repository's ``tools/delayed_sweep.py``; that file is now only a
#: wrapper, and a repository needs no copy of it (claunch-sr6ex).
QUEUE_MODULE = "claude_launcher.delayed_sweep_cli"


def package_root():
    """The directory that has to be on ``sys.path`` to import the package.

    With an installed (or editable) package this is ``site-packages`` (or the
    checkout's ``src``); it is what the runner's bootstrap inserts, because the
    job's interpreter need not have the package installed."""
    import claude_launcher

    return Path(claude_launcher.__file__).resolve().parent.parent


def runner_argv(python, ident, database, scratch):
    """The argv that runs one job under the job's interpreter.

    The interpreter stays the job's own (``row["python"]``, the one the
    enqueueing checkout recorded): the runner has always run under it, and the
    sweep it starts uses the checkout's venv from inside ``run_one``. The
    package is made importable with ``-c`` rather than ``PYTHONPATH`` — a
    ``PYTHONPATH`` would also reach the sweep's pytest children and shadow the
    snapshot's own ``claude_launcher``, which is the tree being judged."""
    bootstrap = (
        "import sys; sys.path.insert(0, {root!r}); "
        "from {module} import main; raise SystemExit(main())"
    ).format(root=str(package_root()), module=QUEUE_MODULE)
    return [python, "-c", bootstrap, "--database", str(database),
            "run-one", "--job", ident, "--scratch", str(scratch)]


def _detached():
    """Popen arguments that keep the runner out of the daemon's lifetime.

    POSIX: its own session, so it leads a process group of its own (``pgid ==
    pid``) that the sweep's pytest tree inherits -- what ``Queue.claim`` probes
    to tell a live tree from a dead one. Windows: a new process group."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


async def spawn_runner(*argv, stdout, stderr, env):
    """Start one job's runner as a ``subprocess.Popen``, not an asyncio process.

    An asyncio subprocess transport kills its child when it is closed, and it
    is closed when the daemon's loop and objects are torn down: a restart sent
    the runner SIGKILL, the job went to ``retry`` ("runner interrupted") and
    its pytest tree, orphaned to init, kept running with nobody to record its
    result -- while the retry started a second copy of the same sweep
    (claunch-6oxg6 D, reproduced: the runner is gone and the grandchild's
    parent is the subreaper). A Popen in its own session outlives the daemon;
    the next daemon sees its pid alive through ``Queue.claim``. Started in a
    worker: fork/exec of a large process is not free."""
    return await asyncio.to_thread(
        subprocess.Popen, list(argv), stdin=subprocess.DEVNULL,
        stdout=stdout, stderr=stderr, env=env, **_detached())


def _recheck_line(body):
    """How the regressed list was confirmed, from the receipt's ``confirm``
    block (claunch-1u6u6.2). A receipt without one predates the recheck: each
    harness ran once (claunch-rq1x6)."""
    confirm = body.get("confirm") if isinstance(body, dict) else None
    if not isinstance(confirm, dict) or not confirm.get("repeats"):
        return "Each harness ran once (claunch-rq1x6). "
    n = confirm["repeats"]
    return (f"Each was rerun alone {n} time(s) on the tip it last passed on and "
            f"{n} time(s) on this tip: all passed there, all failed here "
            "(claunch-1u6u6.2). ")


def _one_line(text: str, limit: int = 300) -> str:
    """A log line and a refusal body from a message that may run to a traceback.

    Collapsing whitespace keeps one failure to one line, which is what the
    log and the notice to the owner are for."""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def suspect_lines(queue, job):
    """The notice lines naming the merges that can have broken a failed sweep.

    Empty when the list cannot be computed: a notice never waits on it."""
    try:
        found = queue.suspects(job["id"])
    except Exception:
        log.exception("suspects of %s were not computed", job["id"])
        return ""
    rows = [f"  {m['sha'][:12]} {m['issue'] or '-'} {m['subject'][:60]}"
            + (f" [meets {', '.join(m['meets_failing_tests'][:3])}]" if m["meets_failing_tests"] else "")
            for m in found["suspects"]]
    later = [f"  {m['sha'][:12]} {m['issue'] or '-'} {m['subject'][:60]}" for m in found["after"]]
    text = ("revert candidates (merges after the last green sweep, up to the failed SHA; "
            "those meeting a failing test first):\n" + "\n".join(rows) + "\n")
    if later:
        text += ("merged after the failed SHA (not measured, not suspects; a revert may "
                 "have to carry them):\n" + "\n".join(later) + "\n")
    return text


def command_notice(job):
    """The result block of a ``command`` job (claunch-8nhve): the commit, the
    command and its log, and how a failure is let go of. Only failed and
    stuck command jobs are told; a pass is recorded with ``notified=1``."""
    detail = str(job.get("detail") or "")
    lines = [l for l in detail.splitlines() if l.strip()]
    out = ("---\n# claunch delayed-sweep: deferred command result -- machine-generated\n"
           f"job: {job['id']}\nkind: command\nrepo: {job['repo']}\n"
           f"sha: {job['sha']}\nissue: {job['issue']}\nstatus: {job['status']}\n"
           f"command: {job['command']}\nlog: {job['receipt'] or '-'}\n"
           + (f"checkout: {job['checkout']}\n" if job.get("checkout") else "")
           + (f"detail: {_one_line(lines[0])}\n" if lines else ""))
    if job["status"] == "failed":
        out += ("protocol: the deferred command failed on this merge; the board has a "
                "DEFERRED FAILED record on the issue. Where the epic holds merges "
                "(hold_merges), 'claunch milestone integrate' refuses new merges on this "
                f"branch except one given '--fixes {job['id']}' until a later merge's "
                "command passes, or a person clears it: 'claunch milestone deferred-clear "
                f"<spec> --job {job['id']} --by <user> --why ...'. Read the log first: the "
                "failure may be the build machine's, not the merge's.\n---")
    else:
        out += ("protocol: the job ran out of retries without running its command to an "
                "end: fix what the detail names, then 'claunch delayed-sweep requeue "
                f"--job {job['id']}', or 'cancel --job {job['id']} --reason ...'. A stuck "
                "job holds no merge.\n---")
    return out


def batch_policy(cfg=None):
    """(size, settle seconds) for batching background sweeps, or None when off.

    ``delayed_sweep_batch_size`` 0 or false turns batching off: every merge is
    swept on its own, as before claunch-yfkt2."""
    cfg = store.daemon_config() if cfg is None else cfg
    try:
        size = int(cfg.get("delayed_sweep_batch_size", BATCH_SIZE) or 0)
        settle = float(cfg.get("delayed_sweep_batch_settle", BATCH_SETTLE))
    except (TypeError, ValueError):
        return None
    return (size, max(0.0, settle)) if size > 0 else None


def sweep_room(window):
    """Whether a background sweep may start now, and why not.

    Returns ``(room, why)``. Under worker lanes the rule is lane B's free
    width: a background grant is held to lane B, and lane A keeps running
    targeted tests beside it, so a sweep no longer waits for a window with no
    holder and no waiter -- a machine that always runs targeted tests never
    gave one (claunch-flg0f.2). While the lanes are off (both lane limits 0,
    or the budget off) the older rule stands: no holder and no waiter."""
    lanes = window.get("lanes") if isinstance(window, dict) else None
    if not isinstance(lanes, dict):
        held, waiting = window.get("holders") or [], window.get("queue") or []
        return (not held and not waiting), "the window has a holder or a waiter"
    try:
        used, width = int(lanes.get("sweep_used") or 0), int(lanes.get("sweep") or 0)
    except (TypeError, ValueError):
        return False, "the window's lane sizes are unreadable"
    if width > 0 and used < width:
        return True, ""
    return False, f"lane B has no free worker (in use: sweep {used} of {width})"


class Clock:
    def __init__(self, manager, queue=None, poll=15, window=None, batch=False, policy=None):
        self.manager = manager
        self.queue = queue
        self.poll = poll
        self.task = None
        #: Every runner this daemon started and has not reaped yet. More than
        #: one is normal: ``Queue.claim`` hands out a repair while a
        #: background runner is still going, and a single slot lost the
        #: first Popen, so its exit was never collected (claunch-hxgd6). A
        #: list because a test's stand-in runner need not be hashable.
        self.runners: list = []
        self.window = window
        #: True: group background merges into batches. The owner is told the
        #: verdict by ``tick``; no child session watches the batch.
        self.batch = batch
        #: (size, settle) fixed by the caller; None reads the daemon settings each tick.
        self.policy = policy

    def start(self):
        self.task = asyncio.create_task(self.run())

    async def shutdown(self):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        # An in-flight test keeps its pid-bound grant across daemon restarts:
        # the runner is a detached Popen (``spawn_runner``), so nothing here
        # stops it. The next clock observes the persisted runner pid (and its
        # process group) instead of rerunning it.

    def _reap(self):
        """Collect every exited runner of this daemon.

        An unreaped runner is a zombie, and ``kill(pid, 0)`` answers for a
        zombie: ``Queue.claim`` would keep a crashed runner's job ``running``
        until the daemon exited."""
        alive = []
        for runner in self.runners:
            poll = getattr(runner, "poll", None)
            if callable(poll) and poll() is not None:
                continue
            alive.append(runner)
        self.runners = alive

    @staticmethod
    def browser_notice(job):
        """The block a leader receives for a post-landing browser regression or
        persistent failure (claunch-1u6u6.4)."""
        try:
            body = json.loads(Path(job["browser_receipt"]).read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            body = {}
        regressed = body.get("regressed") or []
        failures = body.get("failures") or {}
        previous = body.get("previous") or {}
        if not isinstance(previous, dict):
            previous = {}

        def passed_on(h):
            # Per harness: its last measured outcome on an ancestor (claunch-rq1x6
            # review). An entry without a tip prints nothing rather than a guess.
            entry = previous.get(h)
            tip = entry.get("tip", "") if isinstance(entry, dict) else ""
            return f" (passed on {tip})" if tip else ""
        persistent = body.get("persistent") or {}
        if not isinstance(persistent, dict):
            persistent = {}
        persistent_new = [h for h in (body.get("persistent_new") or []) if h in persistent]
        sections = ""
        if regressed:
            lines = "".join(f"  {h}{passed_on(h)}: {_one_line(failures.get(h) or '', 200)}\n"
                            for h in regressed)
            sections += (
                f"regressed:\n{lines}"
                "Each of these harnesses passed in its last measured post-landing run on "
                "an ancestor of this tip and failed on it (a timeout counts as a failure). "
                f"{_recheck_line(body)}")
        if persistent_new:
            rule = body.get("persistent_rule") or {}
            k, w = rule.get("min", "?"), rule.get("window", "?")

            def runs(h):
                return ", ".join(f"{(r.get('tip') or '')[:12]} ({r.get('reason')})"
                                 for r in persistent[h].get("runs") or [])
            lines = "".join(
                f"  {h}: {persistent[h].get('failed')} of {persistent[h].get('window')} -- "
                f"{runs(h)}\n" for h in persistent_new)
            sections += (
                f"persistent (failures that did not pass the regressed check, "
                f"repeated in {k} of the last {w} measured runs):\n{lines}"
                "Each tip above is a post-landing run in which the harness failed and "
                "was not reported regressed; the reason in brackets is why: budget or "
                "checkout (the recheck could not finish), passed_on_recheck (a rerun "
                "passed), not_a_candidate (it had already failed in its last measured "
                "run, so no recheck ran). Reported once until the count drops below "
                f"{k} (claunch-1u6u6.4). ")
        # Only a notice that carries persistent failures and no regression is
        # titled for them; every other receipt keeps the regressed title.
        title = ("browser persistent failures" if persistent_new and not regressed
                 else "browser regressed")
        return (f"---\n# claunch delayed-sweep: {title} -- machine-generated\n"
                f"job: {job['id']}\nrepo: {job['repo']}\nsha: {job['sha']}\n"
                f"receipt: {job['browser_receipt']}\n"
                f"{sections}This stops no merge and opens no "
                "fix issue: a harness's verdict still changes from run to run (cause "
                "unknown), so a regression here is recorded and reported only "
                "(claunch-kyyyf). Re-enabling fix issues is claunch-ayxtq.\n---")

    async def notify_browser(self, queue):
        for job in await pools.background(queue.browser_unnotified):
            origin = json.loads(job["origin"])
            if (origin.get("instance") != paths.instance()
                    or origin.get("base") != str(paths.base_home().resolve())):
                continue
            try:
                session = self.manager.get(job["owner"])
            except KeyError:
                continue
            if session.exited and not getattr(session, "held_at", None):
                continue
            notice = await asyncio.to_thread(self.browser_notice, job)
            with delivery_wake("notice"):
                delivered = await session.deliver(notice)
            if delivered:
                await pools.background(queue.browser_notified_mark, job["id"])

    async def notify_dirty(self, queue):
        """Tell a command job's owner, once per wait, that its checkout has
        had uncommitted changes for DIRTY_NOTICE_AFTER (claunch-8nhve)."""
        origin_base = str(paths.base_home().resolve())
        for job in await pools.background(queue.dirty_overdue):
            try:
                origin = json.loads(job["origin"])
            except (TypeError, ValueError):
                continue
            if (origin.get("instance") != paths.instance()
                    or origin.get("base") != origin_base):
                continue
            try:
                session = self.manager.get(job["owner"])
            except KeyError:
                continue
            if session.exited and not getattr(session, "held_at", None):
                continue
            minutes = int((time.time() - job["dirty_since"]) // 60)
            notice = ("---\n# claunch delayed-sweep: checkout dirty -- machine-generated\n"
                      f"job: {job['id']}\nrepo: {job['repo']}\nsha: {job['sha']}\n"
                      f"command: {job['command']}\ncheckout: {job['checkout']}\n"
                      f"waiting: {minutes} min\n"
                      "protocol: the deferred command does not run while its checkout has "
                      "uncommitted changes, and nothing here touches them. Commit, stash or "
                      "discard them in that checkout and the job runs on its next try. "
                      "This notice is sent once per wait.\n---")
            with delivery_wake("notice"):
                delivered = await session.deliver(notice)
            if delivered:
                await pools.background(queue.dirty_notified_mark, job["id"])

    @staticmethod
    def _unbatch_note(job, auto_unbatch, released):
        """The notice line about a failed batch tip's covered merges."""
        if job["status"] not in ("failed", "stuck"):
            return ""
        if auto_unbatch:
            count = released.get(job["id"])
            if not count:
                return ""
            return (f"This tip covered other merges; delayed_sweep_auto_unbatch released "
                    f"{count} covered merge(s) to be swept one by one. ")
        # Narrowing a batch is the leader's call by default
        # (claunch-xavjh.4): delayed_sweep_auto_unbatch is off.
        return (f"If this tip covered other merges and the cause must be narrowed, "
                f"'claunch delayed-sweep unbatch --job {job['id']}' sweeps them one "
                "by one; nothing runs it automatically. ")

    async def _auto_unbatch(self, queue, jobs):
        """Release covered merges of this daemon's failed or stuck batch tips.

        Only runs when ``delayed_sweep_auto_unbatch`` is on (default off).
        Returns ``{tip id: released count}`` for the tips released this tick."""
        covered = {}
        for row in jobs:
            if row["status"] == "covered" and row.get("covered_by"):
                covered[row["covered_by"]] = covered.get(row["covered_by"], 0) + 1
        released = {}
        origin_base = str(paths.base_home().resolve())
        for job in jobs:
            if job["status"] not in ("failed", "stuck") or not covered.get(job["id"]):
                continue
            try:
                origin = json.loads(job["origin"])
            except (TypeError, ValueError):
                continue
            if (origin.get("instance") != paths.instance()
                    or origin.get("base") != origin_base):
                continue
            try:
                result = await pools.background(queue.unbatch, job["id"])
            except ValueError:
                continue
            if result.get("released"):
                released[job["id"]] = result["released"]
                log.info("delayed sweep: auto-unbatched %s, released %d covered merge(s)",
                         job["id"], result["released"])
        return released

    async def tick(self):
        # Everything below that touches the queue file, the config file or the
        # scratch directory runs on the background pool. On the loop thread a
        # sqlite read or a stat waits as long as the disk does: with two pytest
        # runs saturating it, ``queue.status()`` here was the most sampled frame
        # of 33 loop stalls (291.7 s, longest 45.9 s) while HTTP went
        # unanswered (claunch-6oxg6).
        self._reap()
        queue = self.queue or await pools.background(Queue)
        # Read every tick, not only when batching: the queue's bounds
        # (claunch-flg0f.2) live in the same settings file.
        cfg = await pools.background(store.daemon_config)
        jobs = (await pools.background(queue.status))["jobs"]
        auto_unbatch = auto_unbatch_policy(cfg)
        released = {}
        if auto_unbatch:
            released = await self._auto_unbatch(queue, jobs)
        origin_base = str(paths.base_home().resolve())
        for job in jobs:
            if job["status"] not in NOTIFIED or job["notified"]:
                continue
            origin = json.loads(job["origin"])
            if (origin.get("instance") != paths.instance()
                    or origin.get("base") != origin_base):
                continue
            try:
                session = self.manager.get(job["owner"])
                if session.exited and not getattr(session, "held_at", None):
                    continue
                notice = (command_notice(job) if job.get("kind") == KIND_COMMAND else (
                          "---\n# claunch delayed-sweep: result -- machine-generated\n"
                          f"job: {job['id']}\nrepo: {job['repo']}\n"
                          f"sha: {job['sha']}\nstatus: {job['status']}\n"
                          f"receipt: {job['receipt']}\n"
                          + (f"detail: {job['detail']}\n"
                             if job["status"] in ("stuck", "skipped") else "")
                          + (await asyncio.to_thread(suspect_lines, queue, job)
                             if job["status"] == "failed" else "")
                          + self._unbatch_note(job, auto_unbatch, released)
                          + "protocol: call flow_status, read 'claunch delayed-sweep status "
                          "--repo <this repository>' for its queue. A failed sweep stops no "
                          "merge: the leader's handle-regression opens a P1 fix issue under "
                          "the merge's issue and spawns a worker for it. "
                          + ("A stuck job ran out of retries without a verdict: fix what "
                             "the detail names, then 'claunch delayed-sweep requeue "
                             "--job <id>', or 'cancel --job <id> --reason ...'. "
                             if job["status"] == "stuck" else "")
                          + "Live deployment is separate.\n---"))
                with delivery_wake("notice"):
                    delivered = await session.deliver(notice)
                if delivered:
                    await pools.background(queue.notified, job["id"])
            except KeyError:
                pass
        await self.notify_browser(queue)
        await self.notify_dirty(queue)
        policy = (self.policy or batch_policy(cfg)) if self.batch else None
        if policy:
            await pools.background(queue.dispatch, *policy)
        # Bound the queue before taking from it, and before the memory gate
        # below: a job past the cap or the age limit is cancelled with its
        # reason, never run (claunch-flg0f.2), and a trim is one sqlite write
        # that starts no runner -- memory pressure is no reason to let the
        # queue keep growing while nothing is claimed (claunch-flg0f.2.1).
        bounds = queue_policy(cfg)
        if bounds:
            trimmed = await pools.background(queue.trim, *bounds)
            if trimmed.get("cancelled"):
                log.warning("delayed sweep: trimmed the waiting queue: %s", trimmed)
        # No new sweep under memory pressure (claunch-44qww): the job stays
        # queued and is claimed on a later tick, once memory is free again.
        from . import memory_guard

        refusal = memory_guard.admission_refusal("a new sweep", sweep=True)
        if refusal:
            if not getattr(self, "_memory_refused", False):
                log.warning("delayed sweep: not claiming a job: %s", refusal)
            self._memory_refused = True
            return
        if getattr(self, "_memory_refused", False):
            log.info("delayed sweep: memory is below the limit again; claiming resumes")
        self._memory_refused = False
        # Queue.claim persists runner leases and permits one repair to wait
        # ahead of the background runner. Resource exclusivity belongs to Window.
        window = self.window.status() if self.window is not None else {}
        room, blocked_by = sweep_room(window)
        # Where the sweep stops is the question every operator asks first, and
        # the old rule answered it in silence: a busy window refused every
        # background job for 50 hours and the log named only memory pressure
        # (claunch-flg0f.2). Logged once per transition, like the memory gate.
        if not room and not getattr(self, "_window_blocked", False):
            log.info("delayed sweep: not claiming a job: %s", blocked_by)
        elif room and getattr(self, "_window_blocked", False):
            log.info("delayed sweep: the window has room for a sweep again")
        self._window_blocked = not room
        job = await pools.background(queue.claim, background=room, batch=policy)
        if not job:
            return
        origin = json.loads(job["origin"])
        if not {"instance", "home", "base", "scratch"} <= origin.keys():
            await pools.background(queue.finish, job["id"], "retry",
                                   detail="job has no recorded originating instance")
            return
        scratch = Path(origin["scratch"])
        await pools.background(scratch.mkdir, parents=True, exist_ok=True)
        logfile = scratch / ("delayed-sweep-" + job["id"] + ".log")
        env = dict(os.environ)
        # The runner is the job's venv python, not the daemon's interpreter: a GIL
        # build dies in preinit on the free-threading daemon's PYTHON_GIL=0
        # (claunch-t9xko, claunch-jakfg).
        for name in instance_manifest.INTERPRETER_ONLY_ENV:
            env.pop(name, None)
        # A daemon-owned test must outlive its originating leader session.
        env.pop("CLAUNCH_SESSION", None)
        # ...but the Window page still names who it runs for (claunch-ersj2).
        env[test_window.WINDOW_REQUESTED_BY_ENV] = job["owner"]
        env.pop(test_window.WINDOW_MODE_ENV, None)
        for name in (test_window.WINDOW_GRANT_ENV, test_window.WINDOW_CLASS_ENV,
                     test_window.WINDOW_WORKERS_ENV, test_window.WINDOW_REPORT_ENV):
            env.pop(name, None)
        env["CLAUNCH_SCRATCH"] = str(scratch)
        # The runner is started by absolute interpreter path, so the suite's
        # `python` check commands find no interpreter unless its directory
        # is on PATH (what activating the venv would do).
        env["PATH"] = str(Path(job["python"]).parent) + os.pathsep + env.get("PATH", "")
        # The config file is <home>/.claunch.yaml, so it goes with the home:
        # another instance's daemon running this job cannot hand the suite its
        # own config file under the origin's home (claunch-edy0w). A ``config``
        # recorded by older code is not read.
        env[config.LAUNCHER_HOME_ENV] = origin["home"]
        env[paths.INSTANCE_BASE_ENV] = origin["base"]
        # The daemon of a named instance carries its manifest's bookkeeping
        # (applied name, previous values, port). The suite's first cli.main()
        # would see an "applied" instance that differs from the default one
        # and undo it, restoring CLAUDE_LAUNCHER_HOME to the pre-manifest
        # value -- the test's throwaway home becomes the real one. The runner
        # gets its home and instance explicitly, so none of it is passed on.
        for name in (instance_manifest.APPLIED_ENV, instance_manifest.PREV_ENV,
                     instance_manifest.PORT_ENV):
            env.pop(name, None)
        # The default instance is the absence of the variable: an empty value
        # is still "set" and the suite's leaked-instance-state guard rejects it.
        if origin["instance"]:
            env[paths.INSTANCE_ENV] = origin["instance"]
        else:
            env.pop(paths.INSTANCE_ENV, None)
        # git config lookups can take seconds; keep them off the event loop.
        await asyncio.to_thread(_ensure_git_identity, env)
        try:
            with logfile.open("ab") as output:
                runner = await spawn_runner(
                    *runner_argv(job["python"], job["id"], queue.database, scratch),
                    stdout=output, stderr=output, env=env)
            self.runners.append(runner)
            await pools.background(queue.spawned, job["id"], runner.pid)
        except Exception as exc:
            await pools.background(queue.finish, job["id"], "retry", detail=str(exc))

    async def run(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("delayed sweep tick failed")
            await asyncio.sleep(self.poll)
