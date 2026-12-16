"""The daemon's side of detached window runs (claunch-0wuyj).

``claunch window run --detach`` asks the daemon to start the run because a
session's own children cannot leave the session's kill-on-close job on
Windows (claunch-0wuyj MEASURE). The daemon starts the task process
(:mod:`claude_launcher.window_task`) outside every session job:

* Windows: ``DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP``, plus
  ``CREATE_BREAKAWAY_FROM_JOB`` when the daemon's own innermost job allows a
  breakaway (a daemon started by a uv/venv launcher is in a 0x3000 job whose
  ``SILENT_BREAKAWAY_OK`` already keeps its children out). The interpreter
  itself is started, not a venv's ``python.exe`` launcher: the launcher puts
  its child in a kill-on-close job of its own. The task makes its named job
  (without kill-on-close, with the session's hard memory limit) and holds a
  handle on it, so a daemon after a restart opens it by name to end the tree.
* POSIX: a session of its own (``start_new_session``), under the session
  memory backend's wrapper when it has one (a systemd scope).

Nothing here keeps state the files do not: a daemon after a restart finds
the runs in the sessions' ``window-tasks`` directories. The memory watch
counts a session's live runs as part of its tree (:meth:`DetachedTasks.pids`),
and a session kill ends them (:meth:`DetachedTasks.end_session`).
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional

from .. import window_task

log = logging.getLogger("claunch.daemon.window_tasks")

#: Most live detached runs one session may have at once.
MAX_LIVE_PER_SESSION = 8


def task_python() -> tuple:
    """``(executable, env additions)`` to start the task process with.

    On Windows a venv's ``python.exe`` is a launcher that starts the real
    interpreter in a kill-on-close job of the launcher's own; the task would
    then judge itself not durable. The base interpreter is started instead,
    told by ``__PYVENV_LAUNCHER__`` which venv it runs for -- what the
    launcher itself does."""
    exe = sys.executable
    base = getattr(sys, "_base_executable", "") or exe
    if os.name == "nt" and base and os.path.normcase(base) != os.path.normcase(exe) \
            and Path(base).is_file():
        return base, {"__PYVENV_LAUNCHER__": str(Path(exe).resolve())}
    return exe, {}


def _creationflags() -> int:
    if os.name != "nt":
        return 0
    from . import win_job

    flags = 0x00000008 | 0x00000200   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    own = win_job.own_job_flags()
    if own and own & win_job.BREAKAWAY_OK and not own & win_job.SILENT_BREAKAWAY_OK:
        flags |= win_job.CREATE_BREAKAWAY_FROM_JOB
    return flags


def _settings() -> dict:
    try:
        from .. import store

        cfg = store.daemon_config()
    except Exception:  # noqa: BLE001
        cfg = {}
    try:
        retry = float(cfg.get("window_detach_retry", window_task.DEFAULT_RETRY))
    except (TypeError, ValueError):
        retry = window_task.DEFAULT_RETRY
    return {"retry": max(0.0, retry)}


def _memory_limit() -> int:
    try:
        from . import memory_limit

        return memory_limit.hard_limit_bytes()
    except Exception:  # noqa: BLE001
        return 0


class DetachedTasks:
    """Start, find and end the detached runs of this daemon's sessions."""

    def __init__(self, *, instance: str = "",
                 tasks_dir: Callable[[str], Path] = window_task.tasks_dir,
                 memory_limit: Callable[[], int] = _memory_limit,
                 settings: Callable[[], dict] = _settings,
                 session_root: Callable[[str], Optional[int]] = lambda _s: None,
                 join_memory: Optional[Callable[[int, int], bool]] = None) -> None:
        self.instance = instance
        self._tasks_dir = tasks_dir
        self._memory_limit = memory_limit
        self._settings = settings
        #: The session's harness pid: the run joins its hard memory limit.
        self._session_root = session_root
        if join_memory is None:
            from . import memory_limit as memory_limit_mod

            join_memory = memory_limit_mod.join
        self._join_memory = join_memory
        self._lock = threading.Lock()
        #: Popen objects of the runs this daemon started, so they are reaped.
        self._procs: Dict[str, subprocess.Popen] = {}

    # ---- reads ---- #

    def directory(self, session: str) -> Path:
        return self._tasks_dir(session)

    def statuses(self, session: str) -> List[dict]:
        out = []
        for task_id, _rec in window_task.iter_records(self.directory(session)):
            st = window_task.status(self.directory(session), task_id)
            st["id"] = task_id
            out.append(st)
        return out

    def live(self, session: str) -> List[dict]:
        return [s for s in self.statuses(session) if s["state"] in window_task.LIVE_STATES]

    def pids(self, session: str) -> List[int]:
        """The task-process pids of the session's live runs: the memory watch
        counts them, and what they started, as the session's tree."""
        out = []
        for st in self.live(session):
            rec = st["record"] or {}
            pid = int(rec.get("pid") or rec.get("spawned_pid") or 0)
            if pid > 0:
                out.append(pid)
        return out

    def task_of_pid(self, session: str, pid: int,
                    parent: Callable[[int], Optional[int]]) -> Optional[str]:
        """The live run of ``session`` whose tree ``pid`` is in, walking up
        through ``parent`` (a snapshot's ppid), or None."""
        roots = {}
        for st in self.live(session):
            rec = st["record"] or {}
            root = int(rec.get("pid") or rec.get("spawned_pid") or 0)
            if root > 0:
                roots[root] = st["id"]
        seen = set()
        cur: Optional[int] = pid
        while cur and cur not in seen:
            if cur in roots:
                return roots[cur]
            seen.add(cur)
            cur = parent(cur)
        return None

    # ---- start ---- #

    def matching(self, session: str, cwd: str, fingerprint: str) -> List[dict]:
        """Live runs of ``session`` for the same cwd and command (the
        claunch-yoqw5 rule). A finished run is not matched: running the
        command again is a new run; ``window wait <id>`` reads an old one."""
        out = []
        for st in self.live(session):
            spec = (st["record"] or {}).get("spec") or {}
            if spec.get("cwd") == cwd and spec.get("fingerprint") == fingerprint:
                out.append(st)
        return out

    def create(self, *, session: str, cwd: str, argv: List[str],
               env: Mapping[str, str], options: Optional[dict] = None,
               fingerprint: str = "", commit: Optional[str] = None,
               reattach: bool = True) -> dict:
        """Start a detached run, or answer the live one it matches.

        ``{"id", "reattached", "dir", ...}``; ``{"ambiguous": [...]}`` when
        two live runs match; ``{"error"}`` when it cannot start. ``env`` is
        handed to the process and never written to a file."""
        if not session:
            return {"error": "a detached run belongs to a session"}
        if not argv:
            return {"error": "a detached run wants a command"}
        directory = self.directory(session)
        directory.mkdir(parents=True, exist_ok=True)
        if reattach and fingerprint:
            found = self.matching(session, cwd, fingerprint)
            if len(found) == 1:
                st = found[0]
                return {"id": st["id"], "reattached": True, "state": st["state"],
                        "dir": str(directory)}
            if len(found) > 1:
                return {"ambiguous": [{"id": s["id"], "state": s["state"],
                                       "created_at": (s["record"] or {}).get("created_at"),
                                       "commit": ((s["record"] or {}).get("spec") or {}).get("commit")}
                                      for s in found]}
        if len(self.live(session)) >= MAX_LIVE_PER_SESSION:
            return {"error": f"session {session} already has {MAX_LIVE_PER_SESSION} "
                             "live detached runs"}
        task_id = window_task.new_id()
        f = window_task.files(directory, task_id)
        cfg = self._settings()
        limit = int(self._memory_limit() or 0)
        spec = {
            "id": task_id,
            "session": session,
            "instance": self.instance,
            "cwd": cwd,
            "argv": [str(a) for a in argv],
            "options": {k: v for k, v in (options or {}).items()
                        if k in window_task.RUN_OPTIONS and v not in (None, False, "")},
            "fingerprint": fingerprint,
            "commit": commit,
            "retry": cfg["retry"],
            # Set below, once it is known whether the run shares the
            # session's limit or carries one of its own.
            "memory_limit": 0,
            "memory": "none" if limit <= 0 else "pending",
            "job": window_task.job_name(self.instance, session, task_id),
            # Names only: the values are handed to the process, not stored.
            "env_names": sorted(env),
            "env_withheld": sorted(k for k in env if window_task.is_secret(k)),
        }
        spec_path = directory / f"{task_id}.spec.json"
        window_task.write_json(spec_path, spec)
        now = time.time()
        window_task.write_json(f["record"], {
            "id": task_id, "spec": spec, "state": window_task.STARTING,
            "created_at": window_task._now_iso(), "spawned_at": window_task._now_iso(),
            "spawned_epoch": now,
        })
        exe, extra = task_python()
        child_env = dict(env)
        child_env.update(extra)
        child_env[window_task.RETRY_ENV] = str(cfg["retry"])
        child_env["CLAUNCH_SESSION"] = session
        argv_task = [exe, "-m", "claude_launcher.window_task", str(spec_path)]
        kw: dict = {}
        if os.name == "nt":
            # Suspended until it is under the session's memory limit, so no
            # process it starts escapes the limit.
            from . import win_job

            kw["creationflags"] = _creationflags() | win_job.CREATE_SUSPENDED
        else:
            kw["start_new_session"] = True
            argv_task, child_env = self._posix_limit(argv_task, child_env, session)
        try:
            log_fh = open(f["log"], "ab")
        except OSError as exc:
            return {"error": f"cannot open {f['log']}: {exc}"}
        try:
            proc = subprocess.Popen(argv_task, cwd=cwd or None, env=child_env,
                                    stdin=subprocess.DEVNULL, stdout=log_fh,
                                    stderr=subprocess.STDOUT, close_fds=True, **kw)
        except OSError as exc:
            window_task.update_record(f["record"], state=window_task.DONE, outcome="error",
                                      exit_code=None, reason=f"not started: {exc}",
                                      ended_at=window_task._now_iso())
            return {"error": f"the task process did not start: {exc}"}
        finally:
            log_fh.close()
        if os.name == "nt":
            spec.update(self._windows_memory(session, proc.pid, limit))
            window_task.write_json(spec_path, spec)
            from . import win_job

            if not win_job.resume_process(proc.pid):
                with contextlib.suppress(OSError):
                    proc.kill()
                window_task.update_record(f["record"], state=window_task.DONE,
                                          outcome="error", exit_code=None,
                                          reason="the task process could not be resumed",
                                          ended_at=window_task._now_iso())
                return {"error": "the task process could not be resumed"}
        elif limit > 0:
            spec.update({"memory": "own scope", "memory_limit": limit})
            window_task.write_json(spec_path, spec)
        window_task.update_record(f["record"], spawned_pid=proc.pid, spec=spec)
        with self._lock:
            self._procs[task_id] = proc
        threading.Thread(target=self._reap, args=(task_id, proc), daemon=True,
                         name=f"window-task-reap-{task_id}").start()
        return {"id": task_id, "reattached": False, "state": window_task.STARTING,
                "dir": str(directory), "pid": proc.pid,
                "env_withheld": spec["env_withheld"]}

    def _windows_memory(self, session: str, pid: int, limit: int) -> dict:
        """Put the suspended task under its session's hard memory limit.

        The harness's job carries ``JobMemoryLimit``; the task joins that job,
        so the harness's tree and the run's tree share one limit, and the job
        the task makes nests inside it with no limit of its own. When the
        task cannot join (no harness pid, the harness had no job, the OS
        refused), its own job carries the same value: then each tree has a
        limit of its own and the two together may hold twice it -- the
        session memory watch, which counts both, is what holds the sum."""
        if limit <= 0:
            return {"memory": "none", "memory_limit": 0}
        root = None
        with contextlib.suppress(Exception):
            root = self._session_root(session)
        if root and self._join_memory(int(root), int(pid)):
            return {"memory": "shared", "memory_limit": 0, "memory_root": int(root)}
        return {"memory": "own job", "memory_limit": limit}

    def _posix_limit(self, argv: List[str], env: Dict[str, str], session: str):
        limit = int(self._memory_limit() or 0)
        if limit <= 0:
            return argv, env
        try:
            from . import memory_limit

            be = memory_limit.backend()
            return be.wrap_argv(list(argv), f"wtask-{session}", limit), be.spawn_env(env)
        except Exception:  # noqa: BLE001
            return argv, env

    def _reap(self, task_id: str, proc: subprocess.Popen) -> None:
        try:
            proc.wait()
        except Exception:  # noqa: BLE001
            pass
        with self._lock:
            self._procs.pop(task_id, None)

    # ---- end ---- #

    def end(self, session: str, task_id: str, *, by: str, reason: str) -> dict:
        return window_task.end_task(self.directory(session), task_id, by=by, reason=reason)

    def end_session(self, session: str, *, by: str, reason: str) -> List[dict]:
        """End every live run of ``session`` (a session kill). Blocking."""
        out = []
        for st in self.live(session):
            res = self.end(session, st["id"], by=by, reason=reason)
            res["id"] = st["id"]
            out.append(res)
            log.info("detached run %s of %s ended (%s): %s", st["id"], session, reason, res)
        return out

    def end_session_soon(self, session: str, *, by: str, reason: str) -> None:
        """:meth:`end_session` on a thread: callers on the event loop."""
        threading.Thread(target=self._end_quietly, args=(session, by, reason),
                         daemon=True, name=f"window-task-end-{session}").start()

    def _end_quietly(self, session: str, by: str, reason: str) -> None:
        try:
            self.end_session(session, by=by, reason=reason)
        except Exception:  # noqa: BLE001
            log.exception("could not end the detached runs of %s", session)


_current: Optional[DetachedTasks] = None


def install(tasks: Optional[DetachedTasks]) -> None:
    global _current
    _current = tasks


def current() -> Optional[DetachedTasks]:
    return _current
