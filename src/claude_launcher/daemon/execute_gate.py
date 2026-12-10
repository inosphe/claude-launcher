"""The approval gate an agent's request to run a person's action waits behind
(claunch-8p9oy).

Some actions are a person's by policy: the ``permissions`` table denies them
to an agent (``milestone.export`` reopens a milestone's ended scopes on gds6
and records the export). Before this gate an agent that needed one could only
stop and ask in prose, and the person then had to type the exact command. Now
the agent files a request here; the web UI shows it as a notification card
with the exact command; a person's Approve makes **the daemon** run it, and
the result is typed into the asking session's terminal.

Settlement:

* **Approved** -- the daemon runs the action's command (``running``) and the
  request ends ``done`` (exit 0) or ``failed`` (non-zero exit, the run time
  limit, or a command that could not start). The command is the one built
  when the request was filed and shown on the card: the agent does not call
  again after the approval, so nothing it sends later can change what runs.
* **Rejected** -- nothing runs.
* **Withdrawn** -- the asker took it back (only the asker can).
* **Lost** -- the daemon stopped while the command was running. It is not
  run again (the side effect may already have happened); the asker is told
  the result is unknown.
* **Unanswered** -- stays pending. There is no deadline and time never counts
  as approval: the only thing with a time limit is the run itself
  (:attr:`Action.timeout`).

Who may answer: a person. An approve or reject that declares an agent (or a
workflow's machinery) is refused at the route -- the asker and the decider
must be different people for the approval to mean anything. The actor header
is a declaration, not proof (``daemon/actors.py``); this is the same policy
level as ``permissions``.

The command runs as the person: the daemon starts it with the session
variables removed from its environment (:func:`exec_env`), so the CLI's own
actor reading (``cli_spec._actor``) finds no managed session and the
``permissions`` table answers as it does for a person's shell. The record's
``ran_as`` (``via: execute-gate``) is for the audit trail only -- nothing
grants anything because of it.

Actions are registered (:func:`register`): each declares its fields (the only
argument keys an agent may send), how they are checked and normalised, the
command built from them, its side effects in words for the card, and its run
time limit. The output paths are the daemon's (``execute-results/<id>/``),
never the agent's. A new tool reuses the gate by registering an action; the
first one is ``milestone.export`` (:mod:`.execute_actions`).

Requests are kept in ``execute-requests.json`` (pending ones are never
pruned) so a daemon restart does not drop the question; the full output of a
run is kept under ``execute-results/<id>/``. A second ask with the same
session, action and normalised arguments while the first is pending returns
the first one, as does an ask with a ``request_id`` the session used before.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import hashlib
import json
import logging
import os
import re
import secrets
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence

from .. import atomic

log = logging.getLogger(__name__)

FILE = "execute-requests.json"
RESULTS = "execute-results"

#: Settled records kept for the asker and the notification history to read.
#: Pending ones are never pruned.
KEEP_SETTLED = 50

REASON_MAX = 4000
REQUEST_ID_MAX = 128

#: How much of stdout/stderr the result block carries: this many characters
#: from the start and as many from the end. The whole stream is in a file.
EXCERPT_HEAD = 1000
EXCERPT_TAIL = 1000

#: Seconds between SIGTERM and SIGKILL when a run passes its time limit.
KILL_GRACE = 5.0

#: How many times an untold settlement is offered to the asker's terminal
#: (it is retried on later reads: right after a daemon start the session may
#: not be back yet).
TELL_ATTEMPTS = 20

#: Environment variables that make a process a managed session's: removed
#: from the command's environment so it runs as the person.
SESSION_VARS = ("CLAUNCH_SESSION", "CLAUNCH_SCRATCH", "CLAUNCH_TEST_DIR",
                "CLAUNCH_MCP_TOKEN")

PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
REJECTED = "rejected"
WITHDRAWN = "withdrawn"
LOST = "lost"

#: States in which the request is not finished.
OPEN = (PENDING, RUNNING)

#: The actor a run is recorded under. Audit only (see the module docstring).
VIA = "execute-gate"


class GateRefused(Exception):
    """The request cannot be filed or settled as asked (HTTP 400/403/404/409)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclasses.dataclass(frozen=True)
class Action:
    """One registered action.

    ``check`` takes the agent's arguments (only ``fields`` keys, already
    filtered) and returns them normalised, or raises :class:`GateRefused`.
    ``command`` takes the normalised arguments, the board directory (the
    asking session's cwd) and the request's output directory, and returns
    the argv the daemon runs. ``outputs`` names the files (relative to the
    output directory) the result block reports with their sha256.
    """

    id: str
    title: str
    effects: str
    fields: Sequence[str]
    check: Callable[[Dict[str, object]], Dict[str, object]]
    command: Callable[[Dict[str, object], str, Path], List[str]]
    timeout: float
    outputs: Sequence[str] = ()

    def describe(self) -> dict:
        return {"id": self.id, "title": self.title, "effects": self.effects,
                "fields": list(self.fields), "timeout": self.timeout}


_ACTIONS: Dict[str, Action] = {}


def register(action: Action) -> Action:
    """Add ``action`` to the registry (the same id twice replaces it)."""
    _ACTIONS[action.id] = action
    return action


def actions() -> Dict[str, Action]:
    from . import execute_actions  # noqa: F401 -- registers the shipped actions

    return dict(_ACTIONS)


def action(action_id: str) -> Optional[Action]:
    return actions().get(str(action_id or ""))


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean_reason(text) -> str:
    reason = str(text or "").strip()
    if len(reason) > REASON_MAX:
        reason = reason[:REASON_MAX].rstrip() + " ...(truncated)"
    return reason


_REQUEST_ID = re.compile(r"^[A-Za-z0-9_.:-]+$")


def clean_request_id(value) -> str:
    rid = str(value or "").strip()
    if not rid:
        return ""
    if len(rid) > REQUEST_ID_MAX or not _REQUEST_ID.match(rid):
        raise GateRefused(400, "request_id: letters, digits and _ . : - only "
                               f"(at most {REQUEST_ID_MAX})")
    return rid


def normalise(act: Action, args) -> Dict[str, object]:
    """The agent's arguments checked against the action: a key outside its
    fields is refused, the rest goes through its ``check``."""
    if args is None:
        args = {}
    if not isinstance(args, Mapping):
        raise GateRefused(400, "args must be an object of the action's fields")
    unknown = sorted(str(k) for k in args if k not in act.fields)
    if unknown:
        raise GateRefused(400, f"{act.id} does not take {', '.join(unknown)} "
                               f"(its fields: {', '.join(act.fields)})")
    return act.check({str(k): v for k, v in args.items()})


def exec_env(base: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """The environment an approved command runs in: the daemon's own, without
    the variables that make a process a managed session's."""
    env = dict(base if base is not None else os.environ)
    for name in SESSION_VARS:
        env.pop(name, None)
    return env


def excerpt(text: str) -> str:
    """The first and last part of ``text``, the middle cut with a marker."""
    if len(text) <= EXCERPT_HEAD + EXCERPT_TAIL:
        return text
    cut = len(text) - EXCERPT_HEAD - EXCERPT_TAIL
    return (text[:EXCERPT_HEAD] + f"\n... ({cut} characters cut) ...\n"
            + text[-EXCERPT_TAIL:])


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def command_line(argv: Sequence[str]) -> str:
    """The argv as one line a person can read and paste into this machine's
    shell (POSIX quoting, or the Windows command-line rules)."""
    if os.name == "nt":
        import subprocess

        return subprocess.list2cmdline([str(a) for a in argv])
    import shlex

    return " ".join(shlex.quote(str(a)) for a in argv)


def _stream_lines(name: str, text: str, path: Optional[str]) -> List[str]:
    size = len(text.encode("utf-8"))
    if not text:
        return [f"{name}: (empty)"]
    lines = [f"{name} ({size} bytes" + (f", full: {path}" if path else "") + "):"]
    lines.append(excerpt(text.rstrip("\n")))
    return lines


def outcome_message(record: dict, *, stdout: str = "", stderr: str = "") -> str:
    """The block typed into the asking session when its request settles."""
    rid = record.get("id") or "?"
    act = record.get("action") or "?"
    status = record.get("status")
    by = record.get("decided_by") or "?"
    head = f"[claunch execute-request {rid}] {act}"
    if status == REJECTED:
        return (f"{head} rejected (by {by}): nothing ran. Do not ask again for the "
                "same reason; carry on without it, or ask the user what they want.")
    if status == LOST:
        return (f"{head} lost: the daemon stopped while the command was running, so "
                "its result is unknown. It was not run again. Check its effects "
                f"(output directory {record.get('out_dir') or '?'}) before asking again.")
    if status == WITHDRAWN:
        return f"{head} withdrawn: nothing ran."
    if status not in (DONE, FAILED):
        return f"{head} {status}"
    if record.get("timed_out"):
        state = f"failed (timeout after {record.get('timeout'):g}s; the process group was ended)"
    elif status == FAILED and record.get("error"):
        state = f"failed ({record.get('error')})"
    else:
        state = status
    lines = [f"{head} {state} (approved by {by})",
             f"command: {record.get('command') or '?'}",
             f"exit: {record.get('exit') if record.get('exit') is not None else '-'}"]
    lines += _stream_lines("stdout", stdout, record.get("stdout_path"))
    lines += _stream_lines("stderr", stderr, record.get("stderr_path"))
    for f in record.get("files") or []:
        lines.append(f"file: {f.get('path')} sha256 {f.get('sha256')} ({f.get('bytes')} bytes)")
    return "\n".join(lines)


#: ``(argv, cwd, env, timeout) -> (exit, stdout, stderr, timed_out)``.
Runner = Callable[[List[str], str, Dict[str, str], float], "asyncio.Future"]


async def run_command(argv: List[str], cwd: str, env: Dict[str, str],
                      timeout: float):
    """Run ``argv`` in its own process group without blocking the loop. Past
    ``timeout`` the whole group gets SIGTERM, then SIGKILL after
    :data:`KILL_GRACE`."""
    posix = hasattr(os, "killpg")
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd or None, env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=posix,
    )
    # The streams are read by tasks of their own: cancelling communicate()
    # at the limit would drop what it had already read.
    readers = [asyncio.ensure_future(proc.stdout.read()),
               asyncio.ensure_future(proc.stderr.read())]
    timed_out = False
    try:
        await asyncio.wait_for(proc.wait(), timeout)
    except asyncio.TimeoutError:
        timed_out = True
        _signal_group(proc, signal.SIGTERM if posix else None)
        try:
            await asyncio.wait_for(proc.wait(), KILL_GRACE)
        except asyncio.TimeoutError:
            _signal_group(proc, getattr(signal, "SIGKILL", None))
            await proc.wait()
    # A process that left the group may still hold the pipes: read what is
    # there and stop.
    done, pending = await asyncio.wait(readers, timeout=KILL_GRACE)
    for task in pending:
        task.cancel()
    out, err = (r.result() if r in done and not r.cancelled() else b"" for r in readers)
    return (proc.returncode, out.decode("utf-8", "replace"),
            err.decode("utf-8", "replace"), timed_out)


def _signal_group(proc, sig) -> None:
    try:
        if sig is not None and hasattr(os, "killpg"):
            os.killpg(proc.pid, sig)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError):
        pass


class ExecuteGate:
    """The execute requests of one daemon, pending and recently settled.

    Everything runs on the daemon's event loop. The run itself is a task the
    approval starts; the ``running`` state keeps a second Approve press from
    finding anything pending.
    """

    def __init__(
        self,
        *,
        manager=None,
        path: Optional[Path] = None,
        results: Optional[Path] = None,
        notify: Optional[Callable[[str, str], bool]] = None,
        runner: Optional[Callable] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.manager = manager
        self.path = Path(path) if path is not None else None
        self.results = Path(results) if results is not None else (
            self.path.parent / RESULTS if self.path is not None else None)
        self._notify = notify
        self._runner = runner or run_command
        self._env = env
        self.records: Dict[str, dict] = {}
        self._tasks: set = set()
        self._load()

    # ------------------------------------------------------------------ #
    # persistence
    # ------------------------------------------------------------------ #
    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("unreadable %s; starting with no execute requests", self.path)
            return
        lost = False
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            # A run the previous daemon was in the middle of did not finish
            # with it. It is not run again: the side effect may have happened.
            if row.get("status") == RUNNING:
                row["status"] = LOST
                row["finished_at"] = _utcnow()
                row["told"] = False
                row["tell_attempts"] = 0
                lost = True
            self.records[str(row["id"])] = row
        if lost:
            self._save()

    def _save(self) -> None:
        if self.path is None:
            return
        self._trim()
        body = json.dumps(list(self.records.values()), ensure_ascii=False, indent=1)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(self.path) as tmp:
                tmp.write_text(body, encoding="utf-8", newline="\n")
                atomic.replace(tmp, self.path)
        except OSError:
            log.exception("could not write %s", self.path)

    def _trim(self) -> None:
        settled = [r for r in self.records.values() if r.get("status") not in OPEN]
        settled.sort(key=lambda r: r.get("decided_at") or r.get("requested_at") or "")
        for row in settled[:-KEEP_SETTLED] if len(settled) > KEEP_SETTLED else []:
            self.records.pop(row["id"], None)

    def _out_dir(self, rid: str) -> Path:
        base = self.results if self.results is not None else Path.cwd() / RESULTS
        return base / rid

    # ------------------------------------------------------------------ #
    # the ask
    # ------------------------------------------------------------------ #
    def _session_cwd(self, session: str) -> str:
        if self.manager is None:
            return ""
        try:
            found = self.manager.get(session)
        except Exception:  # noqa: BLE001 -- ManagerError: no such record
            raise GateRefused(404, f"no session named {session!r}") from None
        return str(getattr(getattr(found, "sdef", None), "cwd", "") or "")

    def submit(self, *, session: str, action_id: str, args=None, reason: str = "",
               request_id: str = "", cwd: str = "") -> dict:
        """File ``session``'s request to run ``action_id`` with ``args``.

        Returns the record; the same request asked again (by ``request_id``,
        or the same action and normalised arguments while it is pending) is
        returned as it is with ``existing``."""
        session = str(session or "").strip()
        if not session:
            raise GateRefused(400, "session (the asking session) is required")
        act = action(action_id)
        if act is None:
            known = ", ".join(sorted(actions())) or "none"
            raise GateRefused(404, f"no registered action {action_id!r} (registered: {known})")
        normalised = normalise(act, args)
        rid_in = clean_request_id(request_id)
        if rid_in:
            for row in self.records.values():
                if row.get("session") == session and row.get("request_id") == rid_in:
                    return {**copy.deepcopy(row), "existing": True}
        for row in self.records.values():
            if (row.get("status") == PENDING and row.get("session") == session
                    and row.get("action") == act.id and row.get("args") == normalised):
                return {**copy.deepcopy(row), "existing": True}
        board = self._session_cwd(session) or str(cwd or "")
        rid = secrets.token_hex(6)
        out_dir = self._out_dir(rid)
        argv = [str(a) for a in act.command(normalised, board, out_dir)]
        record = {
            "id": rid,
            "session": session,
            "action": act.id,
            "title": act.title,
            "effects": act.effects,
            "args": normalised,
            "argv": argv,
            "command": command_line(argv),
            "cwd": board,
            "out_dir": str(out_dir),
            "timeout": float(act.timeout),
            "reason": clean_reason(reason),
            "request_id": rid_in,
            "requested_at": _utcnow(),
            "status": PENDING,
            "decided_by": None,
            "decided_at": None,
        }
        self.records[rid] = record
        self._save()
        return copy.deepcopy(record)

    # ------------------------------------------------------------------ #
    # reading
    # ------------------------------------------------------------------ #
    def list(self) -> List[dict]:
        self.retell()
        rows = sorted(
            self.records.values(),
            key=lambda r: (r.get("status") not in OPEN, r.get("requested_at") or ""),
        )
        return [copy.deepcopy(r) for r in rows]

    def get(self, rid: str) -> Optional[dict]:
        self.retell()
        row = self.records.get(rid)
        return copy.deepcopy(row) if row is not None else None

    # ------------------------------------------------------------------ #
    # the settlement
    # ------------------------------------------------------------------ #
    def approve(self, rid: str, *, decided_by: str = "web") -> Optional[dict]:
        """Start the run. None when ``rid`` is not pending. The run goes on in
        a task; :meth:`wait` awaits it (tests, shutdown)."""
        row = self.records.get(rid)
        if row is None or row.get("status") != PENDING:
            return None
        row["status"] = RUNNING
        row["decided_by"] = decided_by
        row["decided_at"] = _utcnow()
        row["started_at"] = row["decided_at"]
        row["ran_as"] = {"kind": "user", "via": VIA, "name": decided_by}
        self._save()
        task = asyncio.get_event_loop().create_task(self._run(row))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return copy.deepcopy(row)

    async def wait(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _run(self, row: dict) -> None:
        out_dir = Path(row["out_dir"])
        stdout = stderr = ""
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            code, stdout, stderr, timed_out = await self._runner(
                list(row["argv"]), row.get("cwd") or "", exec_env(self._env),
                float(row.get("timeout") or 0) or None)
        except Exception as exc:  # noqa: BLE001 -- reported to the asker
            row["status"] = FAILED
            row["error"] = f"could not run: {exc}" if str(exc) else type(exc).__name__
            row["exit"] = None
            timed_out = False
        else:
            row["exit"] = code
            row["timed_out"] = bool(timed_out)
            row["status"] = DONE if code == 0 and not timed_out else FAILED
        row["finished_at"] = _utcnow()
        for name, text in (("stdout", stdout), ("stderr", stderr)):
            target = out_dir / f"{name}.txt"
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
                row[f"{name}_path"] = str(target)
            except OSError:
                row[f"{name}_path"] = None
        files = []
        act = _ACTIONS.get(row.get("action") or "")
        for rel in (act.outputs if act is not None else ()):
            target = out_dir / rel
            if target.is_file():
                files.append({"path": str(target), "sha256": sha256_of(target),
                              "bytes": target.stat().st_size})
        row["files"] = files
        self._save()
        self._tell(row, stdout=stdout, stderr=stderr)

    def reject(self, rid: str, *, decided_by: str = "web") -> Optional[dict]:
        if self._settle(rid, REJECTED, decided_by) is None:
            return None
        self._tell(self.records[rid])
        return copy.deepcopy(self.records[rid])

    def withdraw(self, rid: str, *, session: str) -> Optional[dict]:
        """The asker takes its request back; nobody else may."""
        row = self.records.get(rid)
        if row is None or row.get("status") != PENDING:
            return None
        if str(session or "") != row.get("session"):
            raise GateRefused(403, f"only {row.get('session') or 'the asker'} can withdraw {rid}")
        return self._settle(rid, WITHDRAWN, str(session))

    def _settle(self, rid: str, status: str, decided_by: str) -> Optional[dict]:
        row = self.records.get(rid)
        if row is None or row.get("status") != PENDING:
            return None
        row["status"] = status
        row["decided_by"] = decided_by
        row["decided_at"] = _utcnow()
        self._save()
        return copy.deepcopy(row)

    # ------------------------------------------------------------------ #
    # telling the asker
    # ------------------------------------------------------------------ #
    def _tell(self, row: dict, *, stdout: Optional[str] = None,
              stderr: Optional[str] = None) -> None:
        if self._notify is None or not row.get("session"):
            return
        if stdout is None:
            stdout = _read(row.get("stdout_path"))
        if stderr is None:
            stderr = _read(row.get("stderr_path"))
        row["tell_attempts"] = int(row.get("tell_attempts") or 0) + 1
        try:
            row["told"] = bool(self._notify(
                row["session"], outcome_message(row, stdout=stdout, stderr=stderr)))
        except Exception:  # noqa: BLE001 -- the answer stands without the note
            log.exception("could not tell %s about execute request %s",
                          row.get("session"), row.get("id"))
            row["told"] = False
        self._save()

    def retell(self) -> None:
        """Offer the untold settlements again (a lost run found at start, a
        session that was not back yet)."""
        for row in list(self.records.values()):
            if row.get("status") not in (DONE, FAILED, REJECTED, LOST):
                continue
            if row.get("told") is not False:
                continue
            if int(row.get("tell_attempts") or 0) >= TELL_ATTEMPTS:
                continue
            self._tell(row)


def _read(path) -> str:
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def pending_reply(record: dict) -> dict:
    """What a filed request answers: nothing ran yet, and how the asker hears
    the answer."""
    return {
        "pending": record.get("status") == PENDING,
        "execute_request": record.get("id"),
        "status": record.get("status"),
        "action": record.get("action"),
        "command": record.get("command"),
        "existing": bool(record.get("existing")),
        "note": (
            f"{record.get('action')} is a person's action: the request {record.get('id')} "
            "is on the web UI's notification card with no deadline. Nothing has run. If a "
            "person approves, the daemon runs the command shown and types the result into "
            "this terminal as a [claunch execute-request] block -- do not poll, and do not "
            "ask again."
        ),
    }


def path(base: Optional[Path] = None) -> Path:
    from . import paths

    return (Path(base) if base is not None else paths.daemon_dir()) / FILE


#: The Python the daemon runs claunch's own CLI with.
PYTHON = sys.executable
