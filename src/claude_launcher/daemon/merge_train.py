"""MergeTrainClock: the daemon's merge train in shadow mode (claunch-ary2g.1.2).

Each tick:

1. read the unsettled landing rows (requested, waiting, deferred) of every
   ``improv-leader-v2`` run this daemon's merger sessions drive
   (:func:`merge_status.session_candidates` / :func:`merge_status.leader_runs`),
   grouped by repository (git common dir). A run in emergency-merge mode or
   ``aborted`` gives none (claunch-m8yfr). A run whose ``use_preview_test``
   input is false gives none (claunch-q3fvj); a repository left with no rows
   that way gets a note saying so;
2. for each repository whose checkout's ``tools/preview_land.py`` has
   ``--train`` (claunch-ary2g.1.1), reconcile the store with those rows and the
   target's tip: new rows queue, a changed tip is ``invalid`` -- and a running
   train that touches is stopped;
2a. a moved base (claunch-ary2g.1.5): when the checkout's tool answers
   ``--train --advance-to``, each running train and each set of greens left on
   an older base is judged against the advance once per base -- the advance
   reaches nothing it read: it stands (the train runs on, the greens are
   valid on the new base); otherwise the train is stopped and the greens are
   ``stale``. A checkout without that mode keeps the old rule: any move makes
   greens ``stale`` and stops the running train;
3. prune ``refs/claunch/train/<base>/`` namespaces of bases no longer in use;
4. a running train whose runner is gone is recovered from its receipt or put
   back (a daemon restart lands here);
5. with no train running, start the next one: one runner process
   (``python -m claude_launcher.merge_train_cli run-one``) in its own session,
   pid persisted, which takes ONE targeted window grant for the principal
   ``merge-train`` and runs the tool once. One train at a time across
   repositories, so the clock never holds more than one grant (DESIGN C2).

The structure is the delayed sweep Clock's (daemon/delayed_sweep.py):
SQLite state, a detached runner, the pid in the store, the work off the event
loop. Shadow mode: the clock writes the store and git train refs only --
no leader run, worker, board or merge is touched.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .. import merge_train, store as cfg_store
from . import paths, pools

log = logging.getLogger("claunch.daemon.merge_train")

LEADER_WORKFLOW = "improv-leader-v2"
#: Leader run statuses whose landing rows the train leaves out (claunch-m8yfr):
#: an aborted run merges nothing. ``done`` is not here -- the leader recurs and
#: the next round adopts its rows (see :func:`collect_requests`).
SKIPPED_RUN_STATUSES = ("aborted",)
#: How many trains may measure at once (``merge_train_concurrent``). One
#: repository still holds one train; this caps the machine's load, which is why
#: its default is the one-at-a-time behaviour (claunch-pe24z).
CONCURRENT = 1
#: The hard ceiling on that setting: beyond this the window's targeted lanes and
#: the host's CPU are the binding constraint, not the clock.
CONCURRENT_MAX = 4


def _positive(value: Any, fallback: float) -> float:
    """``value`` as a positive finite float, or ``fallback``.

    ``float("inf")`` and ``float("nan")`` both parse, and neither is a bound a
    runner can honour -- ``inf`` never cuts and ``nan`` makes every comparison
    false. Both answer the fallback (s7431 review)."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return fallback
    if not math.isfinite(number) or number <= 0:
        return fallback
    return number


def config(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = cfg_store.daemon_config() if cfg is None else cfg
    try:
        length = max(1, int(cfg.get("merge_train_length", merge_train.DEFAULT_LENGTH)))
    except (TypeError, ValueError, OverflowError):
        length = merge_train.DEFAULT_LENGTH
    # claunch-cg39l: a checkout whose measurement takes longer than the tool's
    # default hour is stopped with exit 2, and the clock starts the same train
    # again -- which starves every other repository behind the one train at a
    # time rule. Both bounds the runner applies are settings so an operator can
    # raise them without a code change; the defaults are the old constants.
    timeout = _positive(cfg.get("merge_train_timeout"), merge_train.TOOL_TIMEOUT)
    # The window queue is not the measurement: raising the tool's bound must
    # not also make a stuck train sit twice as long waiting for a grant
    # (s7431 review). Its default is the tool's own constant -- what both
    # bounds were until now -- so an install that sets nothing is unchanged.
    window_wait = _positive(cfg.get("merge_train_window_wait"), merge_train.TOOL_TIMEOUT)
    try:
        workers = max(1, int(cfg.get("merge_train_workers", merge_train.WORKERS)))
    except (TypeError, ValueError, OverflowError):
        workers = merge_train.WORKERS
    # claunch-pe24z: how many trains may measure at once. Kept as a setting with
    # the old default (one) -- a raised cap is a load trade the operator makes,
    # and every receipt records the concurrent count it was measured under.
    try:
        concurrent = int(cfg.get("merge_train_concurrent", CONCURRENT))
    except (TypeError, ValueError, OverflowError):
        concurrent = CONCURRENT
    concurrent = max(1, min(CONCURRENT_MAX, concurrent))
    return {"enabled": bool(cfg.get("merge_train_shadow", True)), "length": length,
            "target": str(cfg.get("merge_train_target") or "master"),
            "timeout": timeout, "window_wait": window_wait, "workers": workers,
            "concurrent": concurrent}


def collect_requests(manager, mesh=None, *, runs_of=None, common_of=None
                     ) -> Dict[str, Dict[str, Any]]:
    """``{common dir: {checkout, rows}}`` from the leader runs of this daemon.

    ``rows`` carry ``issue, tip, seq, branch, status, leader, at`` -- every
    landing row of every leader run of the repository; the store drops the
    settled ones. Called off the event loop (reads run state and git).

    A leader run whose ``use_preview_test`` input is false gives no rows
    (claunch-q3fvj): that leader merges without reading the train, so a train
    built from its rows would hold the test window for a measurement nobody
    reads. Its session is listed under ``preview_off`` instead, a key the
    entry carries only when such a run exists. Each run follows its own value,
    so two leaders of one repository may differ: the train holds the rows of
    the leaders that read it.

    Two more leader runs give no rows (claunch-m8yfr): a run in emergency-merge
    mode (``emergency_merge`` input on, claunch-fg985), whose leader merges
    without the train, and an ``aborted`` run, which merges nothing. Their
    candidates leave the store on reconcile and a train measuring them is
    stopped. A ``done`` run keeps its rows: ``improv-leader-v2`` recurs, and the
    next round adopts the queued rows within about a minute -- dropping them
    in that gap would cancel a train only to rebuild it."""
    from . import merge_status

    if runs_of is None:
        cache: Dict[str, List[str]] = {}
        runs_of = lambda cwd, session: merge_status.leader_runs(  # noqa: E731
            cwd, session, cache, workflow=LEADER_WORKFLOW)
    if common_of is None:
        from ..cflow import landing as cflow_landing
        common_of = cflow_landing.common_dir
    out: Dict[str, Dict[str, Any]] = {}
    for cand in merge_status.session_candidates(manager, mesh):
        cwd = cand.get("cwd") or ""
        if not cwd or cand.get("state") == "exited" and not merge_status.is_merger(cand["roles"]):
            continue
        runs = [r for r in runs_of(cwd, cand["session"]) if r.get("workflow") == LEADER_WORKFLOW]
        if not runs:
            continue
        common = common_of(cwd)
        if not common:
            continue
        entry = out.setdefault(common, {"checkout": cwd, "rows": []})
        for run in runs:
            if run.get("emergency_merge") is True or run.get("status") in SKIPPED_RUN_STATUSES:
                continue
            if run.get("preview_test") is False:
                entry.setdefault("preview_off", []).append(cand["session"])
                continue
            for item in run.get("landing") or []:
                entry["rows"].append({"issue": item.get("issue"), "tip": item.get("tip"),
                                      "seq": item.get("seq") or 0,
                                      "branch": item.get("branch") or "",
                                      "status": item.get("status") or "",
                                      "leader": cand["session"], "at": item.get("at") or ""})
    return out


def preview_off_note(sessions: List[str]) -> str:
    """The repository note when ``sessions`` turned the train off and no
    leader run that reads the train has a landing row here."""
    from .merge_status import PREVIEW_TEST_INPUT

    return (f"{PREVIEW_TEST_INPUT}=false on the {LEADER_WORKFLOW} run of "
            f"{', '.join(sorted(set(sessions)))}: no pre-landing train; that leader "
            f"merges without one (claunch-q3fvj)")


def runner_argv(database, train_id: str, scratch, python: Optional[str] = None, *,
                timeout: Optional[float] = None,
                workers: Optional[int] = None,
                window_wait: Optional[float] = None) -> List[str]:
    """The runner runs under the daemon's own interpreter: it is this
    package's code, not the measured checkout's (the tool itself runs in the
    checkout through ``uv run``, with ``PYTHON_GIL`` dropped).

    ``timeout`` and ``workers`` come from the daemon's settings
    (:func:`config`); omitted, the runner keeps the tool's own defaults.
    """
    root = str(Path(merge_train.__file__).resolve().parent.parent)
    bootstrap = ("import sys; sys.path.insert(0, {root!r}); "
                 "from claude_launcher.merge_train_cli import main; "
                 "raise SystemExit(main())").format(root=root)
    argv = [python or sys.executable, "-c", bootstrap, "run-one", "--database", str(database),
            "--train", train_id, "--scratch", str(scratch)]
    if timeout is not None:
        argv += ["--timeout", str(float(timeout))]
    if workers is not None:
        argv += ["--workers", str(int(workers))]
    if window_wait is not None:
        argv += ["--window-wait", str(float(window_wait))]
    return argv


def scratch_dir() -> Path:
    return paths.base_home() / "daemon" / "merge-train"


class Clock:
    def __init__(self, manager, mesh=None, store=None, poll=30.0, *,
                 requests: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
                 spawn: Optional[Callable[..., Any]] = None,
                 alive: Optional[Callable[[int], bool]] = None,
                 stop: Optional[Callable[[int], int]] = None,
                 base_of: Optional[Callable[[str, str], Optional[str]]] = None,
                 supports: Callable[[str], bool] = merge_train.supports_train,
                 supports_advance: Callable[[str], bool] = merge_train.supports_advance,
                 advance: Optional[Callable[..., Dict[str, Any]]] = None,
                 prune: Callable[..., Any] = merge_train.prune_train_refs,
                 cfg: Optional[Dict[str, Any]] = None,
                 scratch: Optional[Path] = None):
        self.manager = manager
        self.mesh = mesh
        self.store = store
        self.poll = poll
        self.task = None
        self.requests = requests
        self.spawn = spawn
        self.alive = alive
        self.stop_runner = stop
        self.base_of = base_of or merge_train.rev
        self.supports = supports
        self.supports_advance = supports_advance
        self.advance = advance
        self.prune = prune
        self.cfg = cfg
        self.scratch = scratch
        self.runners: list = []

    def start(self):
        self.task = asyncio.create_task(self.run())

    async def shutdown(self):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        # The runner is detached: it keeps measuring across a restart, and the
        # next clock finds its pid alive (or its receipt) instead of rerunning.

    async def run(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("merge train tick failed")
            await asyncio.sleep(self.poll)

    def _reap(self):
        self.runners = [r for r in self.runners
                        if not (callable(getattr(r, "poll", None)) and r.poll() is not None)]

    def _alive(self, pid: int) -> bool:
        if self.alive is not None:
            return self.alive(pid)
        from ..delayed_sweep import group_alive
        from .window import pid_alive
        return bool(pid) and (pid_alive(pid) or group_alive(pid))

    def _stop(self, pid: int):
        if not pid:
            return
        if self.stop_runner is not None:
            self.stop_runner(pid)
            return
        from ..delayed_sweep import stop_runner
        stop_runner(pid)

    async def tick(self):
        self._reap()
        settings = config(self.cfg if self.cfg is not None
                          else await pools.background(cfg_store.daemon_config))
        if not settings["enabled"]:
            return
        store = self.store or await pools.background(merge_train.Store)
        self.store = store
        scratch = self.scratch or scratch_dir()
        await pools.background(self.step, store, settings, scratch)
        await self.start_trains(store, settings, scratch)

    async def start_trains(self, store, settings, scratch):
        """Start trains for the free slots this tick.

        ``pick`` answers None when the cap is reached or no repository is free,
        so this never waits for another train to finish -- the next tick fills
        the slot (claunch-pe24z: no edge in the wait graph points at another
        train)."""
        for _ in range(max(1, int(settings.get("concurrent") or 1))):
            nxt = await pools.background(self.pick, store, settings)
            if nxt is None:
                break
            await self.launch(store, nxt, scratch, settings)

    def step(self, store, settings, scratch):
        """Everything of a tick before a launch, on a worker thread."""
        groups = self.requests() if self.requests else collect_requests(self.manager, self.mesh)
        bases = {}
        for common, entry in groups.items():
            checkout = entry["checkout"]
            target = settings["target"]
            if not self.supports(checkout):
                store.note_repo(common, checkout, target, "",
                                note="tools/preview_land.py has no --train; not measured")
                continue
            base = self.base_of(checkout, target)
            if not base:
                store.note_repo(common, checkout, target, "", note=f"{target} does not resolve")
                continue
            bases[common] = (checkout, base)
            defer = bool(self.supports_advance(checkout))
            stop = list(store.reconcile(common, checkout, target, base, entry["rows"],
                                        defer_moved=defer))
            if defer:
                stop += self.judge_advance(store, common, checkout, base, scratch)
            for tid in stop:
                train = store.train(tid)
                if train and train["pid"]:
                    log.info("merge train %s superseded; stopping runner %s", tid, train["pid"])
                    self._stop(train["pid"])
            if entry.get("preview_off") and not entry["rows"]:
                # Said in the store so `claunch merge-train status` tells "turned
                # off" from "waiting for a measurement"; :meth:`pick` passes a
                # repository with a note (claunch-q3fvj).
                store.note_repo(common, checkout, target, base,
                                note=preview_off_note(entry["preview_off"]))
        for train in store.running():
            if train["pid"] and self._alive(train["pid"]):
                continue
            if not train["pid"] and train["started"] == 0 and train["created"] > _now() - 120:
                continue  # just begun; the runner is being started
            how = merge_train.recover(store, train, str(scratch))
            log.info("merge train %s: runner gone, %s", train["id"], how)
        keep_by_repo: Dict[str, set] = {}
        for train in store.running():
            keep_by_repo.setdefault(train["repo"], set()).add(train["base"])
        for common, (checkout, base) in bases.items():
            self.prune(checkout, keep_by_repo.get(common, set()) | {base}
                       | store.kept_bases(common))

    def judge_advance(self, store, repo, checkout, base, scratch) -> List[str]:
        """Ask the tool about each measurement the advance to ``base`` has not
        been judged against; returns the trains to stop."""
        stop = []
        for job in store.advance_jobs(repo, base):
            if not job["tips"]:
                result = {"exit": 2, "output": "no tips recorded for the measurement"}
            else:
                argv = merge_train.advance_argv(merge_train.DEFAULT_COMMAND, job["old"], base,
                                                job["tips"],
                                                scratch=str(Path(scratch) / "advance"))
                ask = self.advance or merge_train.run_tool
                result = ask(argv, cwd=checkout, env=merge_train.tool_env(),
                             timeout=merge_train.ADVANCE_TIMEOUT)
            tail = " ".join(l.strip() for l in (result.get("output") or "").splitlines()
                            if l.strip().startswith("advance"))[-400:]
            log.info("merge train %s %s: advance %s..%s exit %s", job["kind"], job["train"],
                     job["old"][:12], base[:12], result["exit"])
            tid = store.advance_result(repo, job, base, int(result["exit"]), note=tail)
            if tid:
                stop.append(tid)
        return stop

    def pick(self, store, settings) -> Optional[Dict[str, Any]]:
        # One repository holds at most one train; the clock starts up to
        # ``concurrent`` trains. A slot that is not free is not waited for --
        # the next tick fills it -- so no train depends on another finishing
        # (claunch-pe24z).
        limit = max(1, int(settings.get("concurrent") or 1))
        running = store.running()
        if len(running) >= limit:
            return None
        busy = {t["repo"] for t in running}
        # Least recently measured first: with one train at a time across
        # repositories, insertion order lets one busy repository hold the clock
        # forever (claunch-hfcgw, measured 2026-11-30). The order stays with
        # concurrency on (claunch-pe24z criterion 2).
        last = store.last_clock_release()
        for repo in sorted(store.status()["repos"], key=lambda r: last.get(r["repo"], 0.0)):
            if repo["repo"] in busy:
                continue
            if not repo["base"] or repo["note"]:
                continue
            members = store.next_members(repo["repo"], repo["base"], settings["length"])
            if members:
                return store.begin(repo["repo"], repo["base"], members)
        return None

    async def launch(self, store, train, scratch, settings=None):
        scratch = Path(scratch)
        await pools.background(scratch.mkdir, parents=True, exist_ok=True)
        settings = settings or {}
        argv = runner_argv(store.database, train["id"], scratch,
                           timeout=settings.get("timeout"),
                           workers=settings.get("workers"),
                           window_wait=settings.get("window_wait"))
        env = merge_train.tool_env()
        logfile = scratch / f"merge-train-{train['id']}.log"
        try:
            if self.spawn is not None:
                runner = await asyncio.to_thread(self.spawn, argv, env)
            else:
                from .delayed_sweep import spawn_runner
                with logfile.open("ab") as output:
                    runner = await spawn_runner(*argv, stdout=output, stderr=output, env=env)
            self.runners.append(runner)
            await pools.background(store.spawned, train["id"], runner.pid)
        except Exception as exc:  # noqa: BLE001 - a failed start puts the train back
            log.warning("merge train %s: runner did not start: %s", train["id"], exc)
            await pools.background(store.cancel, train["id"], f"runner did not start: {exc}")


def _now() -> float:
    import time
    return time.time()
