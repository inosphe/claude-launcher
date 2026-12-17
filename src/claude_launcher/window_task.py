"""Detached window runs: ``claunch window run --detach`` (claunch-0wuyj).

A ``claunch window run`` in a session is a child of the session's harness.
On Windows that harness lives in a kill-on-close job the daemon holds, and a
child cannot leave it: ``CREATE_BREAKAWAY_FROM_JOB`` is refused (WinError 5)
and a ``DETACHED_PROCESS`` child stays a member, so the run ends when the
harness exits (``--resume``) or the daemon restarts (claunch-0wuyj MEASURE).

A detached run is started by the daemon instead (``daemon/window_tasks.py``),
outside every session job, as ``python -m claude_launcher.window_task SPEC``.
That *task process* owns the run from the wait for the window to the end of
the command, and it keeps its state in files of the session's metadata
directory (``<daemon dir>/sessions/<session>/window-tasks/``):

* ``<id>.json`` -- the record: spec, pids, state (``starting`` -> ``queued``
  -> ``running`` -> ``done``), the grant, the commit measured, the exit;
* ``<id>.lock`` -- held (an exclusive OS file lock) for the whole life of the
  task process. A free lock without a finished record is a dead run;
* ``<id>.out`` -- the command's stdout and stderr, at most
  :func:`output_cap` bytes: past it the front is cut and the first line says
  how many bytes were cut (:class:`OutputWriter`);
* ``<id>.end`` -- written by whoever ended the task (a session kill, the
  memory watch) before it did, so a reader can say why it stopped.

The environment the run needs is handed to the task process when it is
started and is never written to a file: values of variables whose name
looks like a secret (:func:`is_secret`) would otherwise sit on disk.

:func:`status` is the one place a run's state is judged; the CLI's
``window wait`` and the daemon both use it.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

#: A detached run's id: ``wd-`` and 12 hex digits.
TASK_PREFIX = "wd-"
_ID = re.compile(r"wd-[0-9a-f]{12}")

#: ``window run --detach`` could not hand the run to a daemon (none answered
#: within the retry budget): nothing was started. Apart from the codes a
#: command uses and the 75/86/87/127 the window run already gives.
DETACH_UNAVAILABLE_EXIT = 69
#: ``window wait <wd-id>``: the run is dead -- its task process went away
#: without a finished record, was ended (session kill, memory watch), or
#: could not keep the run alive across a restart (``not_durable``).
TASK_LOST_EXIT = 70

STARTING = "starting"
QUEUED = "queued"
RUNNING = "running"
DONE = "done"
LOST = "lost"
LIVE_STATES = (STARTING, QUEUED, RUNNING)

#: How long after the daemon started a task a free lock still reads as
#: ``starting`` (the task process has not taken its lock yet).
START_GRACE = 30.0
#: How long the task process tries to take its lock when a reader holds it
#: for a moment (:func:`status` takes the lock to test it).
LOCK_RETRY = 10.0

#: Default cap on a run's kept output; ``CLAUNCH_WINDOW_TASK_OUTPUT_CAP``
#: (bytes) overrides it.
OUTPUT_CAP = 64 * 1024 * 1024
OUTPUT_CAP_ENV = "CLAUNCH_WINDOW_TASK_OUTPUT_CAP"

#: Seconds the daemon calls of a run are repeated while no daemon answers
#: (``test_window``: acquire, report, release). Set for the task's command.
RETRY_ENV = "CLAUNCH_WINDOW_DAEMON_RETRY"
#: Where the task's ``window run`` writes its grant and commit once granted.
TASK_STATE_ENV = "CLAUNCH_WINDOW_TASK_STATE"
#: The id of the detached run a process belongs to.
TASK_ENV = "CLAUNCH_WINDOW_TASK"
DEFAULT_RETRY = 180.0

_SECRET = re.compile(r"TOKEN|KEY|SECRET|PASSWORD|PASSWD|CREDENTIAL|COOKIE", re.IGNORECASE)

#: Options of ``window run`` a detached run carries to its own window run.
RUN_OPTIONS = ("cls", "wait", "label", "workers", "no_lend", "no_setup")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id() -> str:
    return TASK_PREFIX + secrets.token_hex(6)


def valid_id(value: str) -> bool:
    return bool(_ID.fullmatch(str(value or "")))


def is_secret(name: str) -> bool:
    """A variable whose value must not be written to a task's files."""
    return bool(_SECRET.search(name or "")) or name.startswith("CLAUNCH_DAEMON_")


def output_cap() -> int:
    try:
        value = int(os.environ.get(OUTPUT_CAP_ENV, "") or OUTPUT_CAP)
    except ValueError:
        value = OUTPUT_CAP
    return max(4096, value)


def retry_budget(default: float = DEFAULT_RETRY) -> float:
    """``CLAUNCH_WINDOW_DAEMON_RETRY`` in seconds; ``default`` when unset."""
    raw = os.environ.get(RETRY_ENV, "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


# ---- where the files are ------------------------------------------------- #


def tasks_dir(session: str) -> Path:
    from .daemon import paths

    return paths.session_dir(session) / "window-tasks"


def files(directory: Path, task_id: str) -> Dict[str, Path]:
    """The paths of run ``task_id``. Refuses (``ValueError``) any id that is
    not ``wd-`` and 12 hex digits: the id becomes part of a file name, and a
    caller's ``wd-../..`` must not reach a file outside ``directory``."""
    if not valid_id(task_id):
        raise ValueError(f"not a detached run id: {task_id!r}")
    d = Path(directory)
    return {
        "record": d / f"{task_id}.json",
        "lock": d / f"{task_id}.lock",
        "out": d / f"{task_id}.out",
        "end": d / f"{task_id}.end",
        "grant": d / f"{task_id}.grant.json",
        "log": d / f"{task_id}.runner.log",
    }


def job_name(instance: str, session: str, task_id: str) -> str:
    """The Windows job of a task: one name per daemon instance and run."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{instance or 'default'}-{session}")[:80]
    return f"claunch-wtask-{safe}-{task_id}"


def read_json(path: Path) -> Optional[dict]:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def write_json(path: Path, doc: dict) -> None:
    """Whole, by rename; a reader never sees half a record. On Windows the
    rename can meet a reader holding the file for a moment: tried again."""
    path = Path(path)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(doc, indent=1, sort_keys=True), encoding="utf-8")
    for attempt in range(50):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 49:
                raise
            time.sleep(0.02)


def update_record(path: Path, **fields) -> dict:
    rec = read_json(path) or {}
    rec.update(fields)
    rec["updated_at"] = _now_iso()
    write_json(path, rec)
    return rec


def iter_records(directory: Path) -> Iterator[Tuple[str, dict]]:
    d = Path(directory)
    if not d.is_dir():
        return
    for path in sorted(d.glob("wd-*.json")):
        task_id = path.name[: -len(".json")]
        if not valid_id(task_id):
            continue
        rec = read_json(path)
        if rec is not None:
            yield task_id, rec


# ---- the lock ------------------------------------------------------------- #


class FileLock:
    """An exclusive, non-blocking OS lock on one file. Released by the OS
    when the holder dies -- which is what makes it a liveness test."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fh = None

    def try_lock(self) -> bool:
        if self._fh is not None:
            return True
        fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def lock(self, budget: float) -> bool:
        deadline = time.monotonic() + budget
        while True:
            if self.try_lock():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def unlock(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        with contextlib.suppress(OSError):
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        from .daemon import win_job

        return win_job.pid_running(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _epoch(iso: Optional[str]) -> Optional[float]:
    if not iso:
        return None
    try:
        return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def status(directory: Path, task_id: str, *, now: Optional[float] = None) -> dict:
    """``{"state", "record", "why"}`` of a run; ``state`` None when there is
    no such run.

    A held lock is a live task process: its record says how far it got. A
    free lock with a ``done`` record is a finished run. A free lock on a
    ``starting`` record is still ``starting`` while the process the daemon
    started is alive or :data:`START_GRACE` has not passed since it started:
    the task has not taken its lock yet. Any other free lock is a dead run,
    ``lost``, with the ``.end`` note of whoever ended it when there is one.
    """
    f = files(directory, task_id)
    rec = read_json(f["record"])
    if rec is None:
        return {"state": None, "record": None, "why": f"no detached run {task_id}"}
    if rec.get("state") == DONE:
        return {"state": DONE, "record": rec, "why": ""}
    probe = FileLock(f["lock"])
    try:
        free = probe.try_lock()
    except OSError:
        free = False
    finally:
        probe.unlock()
    rec = read_json(f["record"]) or rec   # it may have finished meanwhile
    if rec.get("state") == DONE:
        return {"state": DONE, "record": rec, "why": ""}
    if not free:
        state = rec.get("state") if rec.get("state") in LIVE_STATES else RUNNING
        return {"state": state, "record": rec, "why": ""}
    if rec.get("state") == STARTING:
        now = time.time() if now is None else now
        began = rec.get("spawned_epoch") or _epoch(rec.get("spawned_at")) or 0.0
        if now - float(began) < START_GRACE or _pid_alive(int(rec.get("spawned_pid") or 0)):
            return {"state": STARTING, "record": rec, "why": ""}
    end = read_json(f["end"]) or {}
    why = end.get("reason") or "its task process went away without a finished record"
    return {"state": LOST, "record": rec, "why": why, "end": end or None}


# ---- output --------------------------------------------------------------- #

_CUT = re.compile(rb"^\[claunch: (\d+) earlier bytes cut\]\n")


class OutputWriter:
    """Appends a run's output to ``path`` and keeps it under ``cap`` bytes.

    Past the cap the file is rewritten with its newer half, behind one line
    ``[claunch: N earlier bytes cut]`` where N counts every byte cut so far.
    A reader keeps an offset into the whole stream (:func:`read_output`) and
    finds its place again from N."""

    def __init__(self, path: Path, cap: Optional[int] = None) -> None:
        self.path = Path(path)
        self.cap = cap or output_cap()
        self.cut = 0
        self.size = 0           # bytes of stream in the file (after the marker)
        with open(self.path, "wb"):
            pass

    def write(self, data: bytes) -> None:
        if not data:
            return
        with open(self.path, "ab") as fh:
            fh.write(data)
        self.size += len(data)
        if self.size > self.cap:
            self._trim()

    def _trim(self) -> None:
        raw = self.path.read_bytes()
        m = _CUT.match(raw)
        body = raw[m.end():] if m else raw
        keep = body[-(self.cap // 2):]
        self.cut += len(body) - len(keep)
        out = b"[claunch: %d earlier bytes cut]\n" % self.cut + keep
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "wb") as fh:
            fh.write(out)
        for _ in range(50):
            try:
                os.replace(tmp, self.path)
                break
            except PermissionError:
                time.sleep(0.02)
        self.size = len(keep)


def read_output(path: Path, offset: int = 0) -> Tuple[bytes, int, int]:
    """``(new bytes, next offset, bytes skipped)`` of a run's output from
    ``offset`` in the whole stream. ``bytes skipped`` is how much of what
    came after ``offset`` was cut before it could be read."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return b"", offset, 0
    m = _CUT.match(raw)
    cut = int(m.group(1)) if m else 0
    body = raw[m.end():] if m else raw
    skipped = 0
    if offset < cut:
        skipped = cut - offset
        offset = cut
    data = body[offset - cut:]
    return data, offset + len(data), skipped


# ---- the task process ----------------------------------------------------- #


def _hidden_creationflags() -> int:
    """Windows: a console child of the task process gets no console.

    The daemon starts the task process with ``DETACHED_PROCESS`` (no console).
    A console program started from it without ``CREATE_NO_WINDOW`` is given a
    new console; with Windows Terminal as the default terminal that opens a
    window which fails with ``ERROR_NO_DATA`` (0x800700e8)."""
    if os.name != "nt":
        return 0
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def run_argv(spec: dict) -> List[str]:
    """The ``claunch window run`` the task process runs for ``spec``."""
    opts = spec.get("options") or {}
    argv = [sys.executable, "-c",
            "import sys; from claude_launcher.cli import main; sys.exit(main())",
            "window", "run"]
    if opts.get("cls"):
        argv += ["--class", str(opts["cls"])]
    if opts.get("wait") is not None:
        argv += ["--wait", str(float(opts["wait"]))]
    if opts.get("label"):
        argv += ["--label", str(opts["label"])]
    if opts.get("workers"):
        argv += ["--workers", str(int(opts["workers"]))]
    if opts.get("no_lend"):
        argv.append("--no-lend")
    if opts.get("no_setup"):
        argv.append("--no-setup")
    return argv + ["--", *[str(a) for a in spec.get("argv") or []]]


def _finish(f: Dict[str, Path], **fields) -> None:
    update_record(f["record"], state=DONE, ended_at=_now_iso(), **fields)


def _durability_problem() -> Optional[str]:
    """Why this task process would not outlive the process that started it,
    or None. Windows: a kill-on-close job around this process (the innermost
    one is all that can be read) is closed with whoever holds it."""
    if os.name != "nt":
        return None
    from .daemon import win_job

    flags = win_job.own_job_flags()
    if flags and flags & win_job.KILL_ON_JOB_CLOSE:
        return (f"the task process is in a kill-on-close job (limit flags "
                f"{flags:#x}) that it did not make, so it would end with that "
                "job's holder; the run was not started")
    return None


def run(spec_path: Path) -> int:
    """The task process: take the lock, make its job, run ``window run``
    for the command with its output captured, keep the record current."""
    spec = read_json(spec_path)
    if not spec or not valid_id(spec.get("id", "")):
        print(f"window task: unreadable spec {spec_path}", file=sys.stderr)
        return 2
    directory = Path(spec_path).parent
    task_id = spec["id"]
    f = files(directory, task_id)
    lock = FileLock(f["lock"])
    if not lock.lock(LOCK_RETRY):
        print(f"window task {task_id}: its lock is held by another process", file=sys.stderr)
        return 1
    job = None
    try:
        update_record(f["record"], state=QUEUED, pid=os.getpid(), started_at=_now_iso())
        problem = _durability_problem()
        if problem:
            _finish(f, outcome="not_durable", reason=problem, exit_code=None)
            return TASK_LOST_EXIT
        if os.name == "nt":
            from .daemon import win_job

            name = spec.get("job") or ""
            job = win_job.ProcessJob.create_named(
                name, memory_limit=int(spec.get("memory_limit") or 0)) if name else None
            if job is not None and job.assign_self():
                update_record(f["record"], job=name)
            else:
                if job is not None:
                    job.close()
                job = None
                update_record(f["record"], job=None,
                              job_note="no job: the tree is ended by a process walk")
        else:
            update_record(f["record"], pgid=os.getpgid(0))
        env = dict(os.environ)
        env[TASK_STATE_ENV] = str(f["grant"])
        env[TASK_ENV] = task_id
        env.setdefault(RETRY_ENV, str(float(spec.get("retry") or DEFAULT_RETRY)))
        writer = OutputWriter(f["out"], int(spec.get("output_cap") or 0) or None)
        kw: dict = {}
        if os.name == "nt":
            kw["creationflags"] = _hidden_creationflags()
        try:
            proc = subprocess.Popen(run_argv(spec), cwd=spec.get("cwd") or None, env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, **kw)
        except OSError as exc:
            _finish(f, outcome="error", reason=f"window run did not start: {exc}",
                    exit_code=127)
            return 127
        update_record(f["record"], run_pid=proc.pid)
        pump = threading.Thread(target=_pump, args=(proc.stdout, writer), daemon=True)
        pump.start()
        seen_grant = False
        while True:
            try:
                code = proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
            if not seen_grant:
                seen_grant = _note_grant(f)
        pump.join(timeout=30)
        if not seen_grant:
            _note_grant(f)
        outcome = "passed" if code == 0 else "failed" if code == 1 else "error"
        _finish(f, outcome=outcome, exit_code=code)
        return code
    finally:
        lock.unlock()
        if job is not None:
            job.close()


def _pump(stream, writer: OutputWriter) -> None:
    while True:
        chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
        if not chunk:
            return
        try:
            writer.write(chunk)
        except OSError:
            pass


def _note_grant(f: Dict[str, Path]) -> bool:
    grant = read_json(f["grant"])
    if not grant:
        return False
    update_record(f["record"], state=RUNNING, grant_id=grant.get("grant_id"),
                  commit=grant.get("commit"), granted_at=grant.get("at"))
    return True


def note_grant(grant_id: str, commit: Optional[str]) -> None:
    """Called by ``window run`` once granted, when it runs for a detached
    run: its grant and the commit it measures, for the task's record."""
    target = os.environ.get(TASK_STATE_ENV, "").strip()
    if not target:
        return
    with contextlib.suppress(OSError):
        write_json(Path(target), {"grant_id": grant_id, "commit": commit, "at": _now_iso()})


# ---- ending a task -------------------------------------------------------- #


def end_task(directory: Path, task_id: str, *, by: str, reason: str,
             grace: float = 5.0) -> dict:
    """End a live run and everything under it, and file it as ended.

    The ``.end`` note is written first, so a reader that finds the task gone
    says why. Windows: the task's job, opened by name, ends every member at
    once; without one (the OS refused it), a process walk from the task's
    pid. POSIX: the task's process group, then the walk for what left it.
    Returns ``{"ended", "pids"}``."""
    f = files(directory, task_id)
    st = status(directory, task_id)
    if st["state"] not in LIVE_STATES:
        return {"ended": False, "state": st["state"]}
    rec = st["record"] or {}
    write_json(f["end"], {"by": by, "reason": reason, "at": _now_iso()})
    pid = int(rec.get("pid") or rec.get("spawned_pid") or 0)
    done = False
    if os.name == "nt":
        from .daemon import win_job

        job = win_job.ProcessJob.open_named(rec.get("job") or "")
        if job is not None:
            job.terminate(137)
            job.close()
            done = True
    else:
        import signal

        pgid = int(rec.get("pgid") or 0)
        if pgid > 1:
            with contextlib.suppress(OSError):
                os.killpg(pgid, signal.SIGTERM)
    if pid > 0:
        with contextlib.suppress(Exception):
            from .daemon import memory_guard

            memory_guard.end_tree_report(pid, grace=0.0 if done else grace)
    deadline = time.monotonic() + grace + 5.0
    probe = FileLock(f["lock"])
    while time.monotonic() < deadline:
        if probe.try_lock():
            try:
                rec = read_json(f["record"]) or rec
                if rec.get("state") != DONE:
                    update_record(f["record"], state=DONE, ended_at=_now_iso(),
                                  outcome="killed", exit_code=None,
                                  reason=reason, ended_by=by)
            finally:
                probe.unlock()
            return {"ended": True, "pid": pid}
        time.sleep(0.1)
    return {"ended": False, "pid": pid, "why": "the task still holds its lock"}


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: python -m claude_launcher.window_task SPEC", file=sys.stderr)
        return 2
    return run(Path(args[0]))


if __name__ == "__main__":  # pragma: no cover - the task process
    sys.exit(main())
