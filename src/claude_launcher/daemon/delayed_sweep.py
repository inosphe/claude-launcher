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

from ..delayed_sweep import BATCH_SETTLE, BATCH_SIZE, NOTIFIED, Queue, queue_policy
from .. import config, store, test_window
from . import instance_manifest, paths, pools, spawn_events
from .session import delivery_wake

log = logging.getLogger("claunch.daemon.delayed_sweep")


def _ensure_git_identity(env):
    """Give the runner a commit identity when git resolves none in `env`.

    The daemon has no GIT_CONFIG_GLOBAL, so tests that commit in scratch
    repositories fail with "Author identity unknown". A configured identity
    is left alone.
    """
    for key, var in (("user.name", "NAME"), ("user.email", "EMAIL")):
        try:
            found = subprocess.run(["git", "config", "--get", key], env=env,
                                   capture_output=True, text=True, timeout=10)
            resolved = found.returncode == 0 and found.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            resolved = False
        if not resolved:
            value = "claunch delayed sweep" if var == "NAME" else "delayed-sweep@claunch.invalid"
            env.setdefault("GIT_AUTHOR_" + var, value)
            env.setdefault("GIT_COMMITTER_" + var, value)


#: Live watching sessions at once, and the pause before a failed spawn is tried again.
CHILDREN_MAX = 3
SPAWN_BACKOFF = 300.0
#: Seconds between nudges the watching session's workflow sends (its wait timeout).
WATCH_WORKFLOW = "sweep-job-v2"
#: The role that run declares for itself (``default_role`` in
#: workflows/v2/sweep-job-v2.yaml). Unlike a cflow2 delegation, the daemon
#: composes this spawn body itself, so it carries the name here; a test keeps
#: the two spellings equal.
WATCH_ROLE = "oneshot"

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


def queue_command(database):
    """The command a watcher session runs to read the queue.

    The action comes first: ``claunch delayed-sweep`` passes everything after
    the command name through, and that pass-through starts at the first
    positional, so the options follow the action."""
    return f"claunch delayed-sweep <action> ... --database {database}"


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


#: The routing slot whose setting picks the watcher's profile (claunch-cvife.1):
#: declared by improv-leader-v2 (``routing_slots.sweep-watch``), set on the
#: settings page's Routing slots card.
WATCH_SLOT = "improv-leader-v2/sweep-watch"


def watch_route() -> dict:
    """The ``profile``/``model`` fields of a watcher spawn, from
    :data:`WATCH_SLOT`; ``{}`` -- the leader's own profile -- when the slot
    has no setting, is not declared, or resolves to nothing usable. A
    failure is logged, never raised: the sweep runs whether or not it is
    watched, and a watcher on the leader's profile beats none."""
    from . import routing_slots

    try:
        decl = routing_slots.declaration(WATCH_SLOT)
        if decl is None:
            return {}
        result = routing_slots.resolve(WATCH_SLOT, decl=decl)
    except Exception as exc:  # noqa: BLE001 - routing must not stop a sweep
        log.warning("sweep watcher routing: %s", exc)
        return {}
    if not result["ok"]:
        log.warning("sweep watcher routing: %s -- spawning on the leader's profile",
                    result["error"])
        return {}
    out = {}
    if result["selector"]:
        out["profile"] = result["selector"]
    if result["model"]:
        out["model"] = result["model"]
    return out

class Clock:
    def __init__(self, manager, queue=None, poll=15, window=None, batch=False, spawn=None, policy=None):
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
        #: True: group background merges into batches and watch each with a child session.
        self.batch = batch
        self.spawn = spawn
        #: (size, settle) fixed by the caller; None reads the daemon settings each tick.
        self.policy = policy
        self.spawn_tried = {}
        #: ``(job id, generation)`` pairs that already got a watcher. The
        #: watcher is one-shot (it ends at its wait cap, see
        #: workflows/v2/sweep-job-v2.yaml), so an exited watcher of a job
        #: that has no verdict yet is not replaced: the verdict reaches the
        #: owner through ``tick``'s result block either way. ``retry-watcher``
        #: bumps the generation and asks for another one (claunch-1rsgm).
        self.watched: set = set()
        #: Jobs whose watcher the daemon refused in a way a retry cannot
        #: change, and the refusal it gave. A refused spawn never holds the
        #: sweep back, but an answer that is already final must not be asked
        #: for again every SPAWN_BACKOFF: each attempt costs a session number
        #: and a log line, and on 2026-10-27 it cost 34 of each per minute
        #: (claunch-k3acp).
        #: Keyed by ``(job id, generation)``, not by the job id alone: a person
        #: who fixes the cause the refusal named asks again with
        #: ``retry-watcher``, which bumps the generation, so the job gets a
        #: watcher without a daemon restart (claunch-k3acp review of
        #: 4f3f8b85).
        self.spawn_permanent: dict = {}
        #: Jobs whose owner has been told, and with which reason — one report
        #: per job and generation, whatever it says the second time.
        self.spawn_reported: dict = {}
        #: How often each reason has been seen, so repeats are counted
        #: instead of logged.
        self.spawn_failures: dict = {}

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
            if session.exited:
                continue
            notice = await asyncio.to_thread(self.browser_notice, job)
            with delivery_wake("notice"):
                delivered = await session.deliver(notice)
            if delivered:
                await pools.background(queue.browser_notified_mark, job["id"])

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
        for job in (await pools.background(queue.status))["jobs"]:
            if job["status"] not in NOTIFIED or job["notified"]:
                continue
            origin = json.loads(job["origin"])
            if (origin.get("instance") != paths.instance()
                    or origin.get("base") != str(paths.base_home().resolve())):
                continue
            try:
                session = self.manager.get(job["owner"])
                if session.exited:
                    continue
                notice = ("---\n# claunch delayed-sweep: result -- machine-generated\n"
                          f"job: {job['id']}\nrepo: {job['repo']}\n"
                          f"sha: {job['sha']}\nstatus: {job['status']}\n"
                          f"receipt: {job['receipt']}\n"
                          + (f"detail: {job['detail']}\n"
                             if job["status"] in ("stuck", "skipped") else "")
                          + (await asyncio.to_thread(suspect_lines, queue, job)
                             if job["status"] == "failed" else "")
                          # Narrowing a batch is the leader's call since
                          # claunch-xavjh.4: nothing unbatches by itself.
                          + (f"If this tip covered other merges and the cause must be narrowed, "
                             f"'claunch delayed-sweep unbatch --job {job['id']}' sweeps them one "
                             "by one; nothing runs it automatically. "
                             if job["status"] in ("failed", "stuck") else "")
                          + "protocol: call flow_status, read 'claunch delayed-sweep status "
                          "--repo <this repository>' for its queue. A failed sweep stops no "
                          "merge: the leader's handle-regression opens a P1 fix issue under "
                          "the merge's issue and spawns a worker for it. "
                          + ("A stuck job has no verdict and is not retried again: fix what "
                             "the detail names, then 'claunch delayed-sweep requeue "
                             "--job <id>', or 'cancel --job <id> --reason ...'. "
                             if job["status"] == "stuck" else "")
                          + "Live deployment is separate.\n---")
                with delivery_wake("notice"):
                    delivered = await session.deliver(notice)
                if delivered:
                    await pools.background(queue.notified, job["id"])
            except KeyError:
                pass
        await self.notify_browser(queue)
        policy = (self.policy or batch_policy(cfg)) if self.batch else None
        if policy:
            await self.attend(queue, policy)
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

        refusal = memory_guard.admission_refusal("a new sweep")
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

    def watch_body(self, job, queue=None):
        """Spawn request for the session that watches a batch tip.

        Reads the queue file: called off the event loop."""
        queue = queue or self.queue or Queue()
        members = len(queue.members(job["id"]))
        task = (f"스윕 작업 {job['id']}({job['sha'][:12]}, 머지 {1 + members}건)를 지켜보는 일회성 세션이다.\n"
                "스윕은 데몬이 테스트 창에서 단위 테스트보다 낮은 우선순위로 돌린다. 직접 테스트를 "
                "돌리지 않는다. 워크플로(sweep-job-v2)가 대기와 주기 알림을 몬다 — flow_status로 "
                "시작한다.\n"
                f"큐 도구: {queue_command(queue.database)}")
        return {"task": task, "workflow": WATCH_WORKFLOW, "workflow_version": 2,
                # The role the run declares (``default_role`` in
                # workflows/v2/sweep-job-v2.yaml). The daemon builds this body
                # itself, so the declaration is not read off the chart the way
                # ``cflow2_exec.session_body`` reads a delegation's — the two
                # are kept in step by a test, and the watcher joins its
                # parent's main mesh as ``oneshot`` rather than falling to the
                # handle's default.
                "role": WATCH_ROLE,
                "cflow_inputs": {"job": job["id"], "database": str(queue.database)},
                "beads": False,
                **watch_route()}

    async def attend(self, queue, policy):
        """Form batches, then give each unwatched batch tip a child session.

        A tip is swept whether or not it has a watcher; a spawn that fails is
        tried again after SPAWN_BACKOFF and never holds the sweep back.

        A failure the daemon answered finally (a 4xx about the request) is not
        tried again: the job is marked in ``spawn_permanent`` and its owner is
        told once. Every attempt costs a session number and a log line, and
        on 2026-10-27 an unretryable refusal was asked 34 times a minute
        (claunch-k3acp). Anything else — no answer, a timeout, a 5xx — keeps
        its retry."""
        await pools.background(queue.dispatch, *policy)
        jobs = (await pools.background(queue.status))["jobs"]
        live = 0
        for job in jobs:
            if not job["child"] or job["covered_by"] or job["status"] in ("passed", "failed", "skipped", "stuck", "cancelled"):
                continue
            try:
                gone = self.manager.get(job["child"]).exited
            except KeyError:
                gone = True
            except AttributeError:
                gone = False
            if gone:
                await pools.background(queue.attach_child, job["id"], "")
            else:
                live += 1
        spawn = self.spawn
        if spawn is None:
            from .cflow2_exec import default_spawn as spawn
        for job in await pools.background(queue.unattended):
            if live >= CHILDREN_MAX:
                break
            # A job still waiting for the window needs no session: the owner is
            # told the verdict by ``tick`` whether or not anyone watches. The
            # watcher starts when the sweep does (claunch-1rsgm).
            if job["status"] != "running":
                continue
            if (job["id"], job["generation"]) in self.watched:
                continue
            if (job["id"], job["generation"]) in self.spawn_permanent:
                continue
            origin = json.loads(job["origin"])
            if (origin.get("instance") != paths.instance()
                    or origin.get("base") != str(paths.base_home().resolve())):
                continue
            if time.monotonic() - self.spawn_tried.get((job["id"], job["generation"]),
                                                       -SPAWN_BACKOFF) < SPAWN_BACKOFF:
                continue
            try:
                if self.manager.get(job["owner"]).exited:
                    continue
            except KeyError:
                continue
            self.spawn_tried[(job["id"], job["generation"])] = time.monotonic()
            try:
                body = await pools.background(self.watch_body, job, queue)
                name = await asyncio.to_thread(spawn, job["owner"], body)
            except Exception as exc:  # noqa: BLE001 - refused or unreachable alike
                await self._spawn_failed(job, exc)
                # ``_spawn_failed`` owns everything this failure decides --
                # the log, the retry, and (for a permanent refusal) the typed
                # block plus the durable warning event, which it emits from
                # inside :meth:`_report_spawn_failure` so both ride the same
                # ``(job id, generation)`` condition (claunch-is4o4,
                # claunch-k3acp). Nothing is reported here: a second gate at
                # this call site would drift from that one the first time a
                # person bumps the generation with ``retry-watcher``.
                continue
            await pools.background(queue.attach_child, job["id"], name)
            self.watched.add((job["id"], job["generation"]))
            live += 1

    async def _spawn_failed(self, job, exc) -> None:
        """Record one failed watcher spawn; report it if it is final.

        The log carries one line per reason, not one per attempt: a transient
        failure repeats every SPAWN_BACKOFF and the count is the only thing
        that changes.

        A *transient* failure still reaches the person as a warning event in
        the session history (claunch-is4o4) -- that retry loop never becomes
        final, so nothing else would tell them it is happening (34 failures a
        minute, one session number burned each time). The event folds repeats
        of one (owner, reason) into one report, so it is not one row per
        attempt."""
        raw = str(exc) or exc.__class__.__name__
        reason = _one_line(raw)
        if getattr(exc, "permanent", False):
            self.spawn_permanent[(job["id"], job["generation"])] = reason
            self.spawn_failures[reason] = self.spawn_failures.get(reason, 0) + 1
            log.warning("sweep watcher for %s will not be created: %s",
                        job["id"], reason)
            # ``raw``, not ``reason``: the event's fold key is
            # ``normalize(reason)``, and the route that already reported this
            # same refusal keys on the untruncated sentence. ``_one_line``
            # cuts at 300 chars *before* the HTTP call prefix is stripped, so
            # handing it over would key the long case differently on each
            # side and write two rows (s5808-rev, claunch-is4o4).
            await self._report_spawn_failure(job, raw)
            return
        count = self.spawn_failures[reason] = self.spawn_failures.get(reason, 0) + 1
        if count == 1:
            log.warning("sweep watcher for %s could not be created: %s "
                        "(retrying every %ds; later repeats are counted, not logged)",
                        job["id"], reason, int(SPAWN_BACKOFF))
        else:
            log.debug("sweep watcher for %s still failing (%d times): %s",
                      job["id"], count, reason)
        spawn_events.report(
            job["owner"], kind="fail", reason=reason,
            site="delayed_sweep.attend", job=job["id"], sha=job.get("sha", ""),
            generation=job.get("generation"), permanent=False,
        )

    async def _report_spawn_failure(self, job, reason: str) -> None:
        """Tell the job's owner once, with the refusal and what it costs them.

        One report per job generation: the reason is kept, so a job the daemon
        refuses for a second reason still reports that second one, while a
        repeat of the first is not sent again. A generation bump
        (``retry-watcher``) is a new attempt by a person, and its report is
        new too.

        The durable event is emitted here, inside the same guard, rather than
        at the call site: the block below is typed text that scrolls away, and
        the event is what a person can still find afterwards. Keeping both on
        one ``(job id, generation)`` condition means a ``retry-watcher`` bump
        cannot deliver a block with no matching row, or the reverse
        (claunch-is4o4, claunch-k3acp)."""
        key = (job["id"], job["generation"])
        if self.spawn_reported.get(key) == reason:
            return
        self.spawn_reported[key] = reason
        # ``reason`` may be the untruncated sentence (see the caller): it is
        # what the event keys on, while the typed block shows one short line.
        line = _one_line(reason)
        spawn_events.report(
            job["owner"], kind="fail", reason=reason,
            site="delayed_sweep.attend", job=job["id"], sha=job.get("sha", ""),
            generation=job.get("generation"), permanent=True,
            # The block below already puts this in front of the person, so the
            # transient line is suppressed. The fold is left ON: the sweep's
            # default spawn is ``cflow2_exec.default_spawn``, which POSTs to
            # this daemon's own children route -- so the route has already
            # reported this same refusal once (``api.spawn``), and folding is
            # what keeps the two call sites to one row. Turning it off here
            # would also clear the pair from ``seen`` and make this report
            # write a second row beside the route's (s5808-rev, claunch-is4o4).
            # "Once per generation" is this guard's job, not the fold's: a
            # ``retry-watcher`` bump opens the guard and the report goes out
            # again, folding into the still-fresh route row inside the window.
            notice=False,
        )
        try:
            session = self.manager.get(job["owner"])
            if session.exited:
                return
            notice = ("---\n# claunch delayed-sweep: watcher not created -- machine-generated\n"
                      f"job: {job['id']}\n"
                      f"owner: {job['owner']}\n"
                      f"repo: {job['repo']}\n"
                      f"sha: {job['sha']}\n"
                      f"reason: {line}\n"
                      "protocol: the daemon refused this spawn with an answer a retry "
                      "cannot change, so it will not try again. The sweep itself still "
                      "runs; only the watching session is missing. Fix the cause named "
                      "above, then ask for the watcher again with "
                      f"'claunch delayed-sweep retry-watcher --job {job['id']}' — the "
                      "job keeps its status, its verdict and its covered merges, and the "
                      f"daemon gives it a watcher on the next tick. To drop the job "
                      f"instead: 'cancel --job {job['id']} --reason ...'.\n---")
            with delivery_wake("notice"):
                await session.deliver(notice)
        except KeyError:
            pass
        except Exception as exc:  # noqa: BLE001 - the report must not fail the tick
            log.warning("sweep watcher refusal for %s was not delivered: %s",
                        job["id"], _one_line(str(exc) or exc.__class__.__name__))

    async def run(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("delayed sweep tick failed")
            await asyncio.sleep(self.poll)
