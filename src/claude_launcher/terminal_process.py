"""``claunch terminal run``: the remote PC's side of a remote terminal
(claunch-supqt, docs/remote-terminal.md sections 1, 2 and 4).

For each daemon in ``terminal/config.json`` it enrols (the pool worker's
way: a secret, a person's approval, a token), sends a heartbeat, long-polls
for jobs and runs each one in a shell: the output goes back in chunks, masked
a line at a time, and the exit code at the end. A job past its timeout, or
one the daemon asks to stop, is ended with its whole process tree.

It shares no state with ``claunch worker run``: its own settings file, its
own registration, and on a relay its own backend name
(``claunch-terminal-<name>``). From the pool it imports only the transport,
the platform reading and the process-tree kill; the pool worker's code is
not changed.
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import logging
import os
import secrets
import shutil
import socket
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

from . import __version__
from . import terminal_config as tc
from . import worker_transport as wt
from .log_redact import secret_env_values
from .terminal_redact import LineRedactor

log = logging.getLogger(__name__)

PROTOCOL = 1
BACKEND_PREFIX = "claunch-terminal-"
HEARTBEAT_EVERY = 20.0
STATUS_EVERY = 10.0
RETRY_AFTER = 15.0
POLL_WAIT = 25.0
MAX_JOBS = 4
#: Output is sent at least this often while a job prints, and at most this
#: much at a time.
SEND_EVERY = 0.5
SEND_MAX = 64 * 1024

_PS_PRELUDE = ("[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
               "$OutputEncoding=[System.Text.Encoding]::UTF8; ")


def platform_doc() -> dict:
    from .worker_lease import platform_info

    return platform_info()


def shell_argv(shell: str, command: str, *, os_name: Optional[str] = None,
               which: Callable[[str], Optional[str]] = shutil.which) -> Union[List[str], str]:
    """The argv that runs ``command`` in ``shell`` on this OS.

    For ``cmd`` it is a string instead: the command line cmd itself reads,
    which the runner hands to the shell path of the subprocess module
    (``<ComSpec> /c "<line>"``, passed to CreateProcess as it is). An argv
    list would go through ``list2cmdline``, which writes an inner ``"`` as
    ``\\"`` -- cmd knows no backslash escape, so ``echo "a b"`` would run as
    ``echo \\"a b\\"`` (review 9). cmd strips the outer pair of quotes
    because the line holds ``&``; ``/d`` (skip AutoRun) is not passed on
    that path (docs/remote-terminal.md section 4)."""
    windows = (os_name or ("windows" if os.name == "nt" else "posix")) == "windows"
    if shell in ("powershell", "pwsh"):
        exe = which("pwsh") or ("powershell.exe" if shell == "powershell" and windows else None)
        if exe is None:
            raise RuntimeError(f"{shell} is not installed on this machine")
        # -EncodedCommand (base64 of UTF-16LE) and not -Command: the script
        # reaches PowerShell as one opaque word, so no quoting rule of the
        # Windows command line (list2cmdline's backslash-quote, which
        # PowerShell reads differently) can change what runs (review 9).
        script = base64.b64encode((_PS_PRELUDE + command).encode("utf-16-le")).decode("ascii")
        return [exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", script]
    if shell == "cmd":
        return "chcp 65001 >nul & " + command
    exe = which(shell)
    if exe is None and shell == "bash":
        exe = which("sh")
    if exe is None:
        raise RuntimeError(f"{shell} is not installed on this machine")
    return [exe, "-c", command]


def pool_facts() -> dict:
    """The pool worker on this machine, if one is configured: its name and
    its slot root (read only, for the daemon's 'lease' marks)."""
    out: Dict[str, Any] = {"pool_worker": None, "slot_root": None}
    try:
        from . import worker_config as wc

        if wc.path().exists():
            cfg = wc.load()
            if cfg.get("daemons"):
                out["pool_worker"] = wc.worker_name(cfg)
        from .config import launcher_home

        out["slot_root"] = str(launcher_home() / "worker" / "slots")
    except Exception:  # noqa: BLE001 -- a pool that cannot be read is none
        log.debug("terminal: no pool facts", exc_info=True)
    return out


class Connection:
    def __init__(self, key: str, entry: dict, transport) -> None:
        self.key = key
        self.entry = entry
        self.transport = transport
        self.status = entry.get("status") or "new"
        self.error = ""

    @property
    def token(self) -> Optional[str]:
        return self.entry.get("token")


class TerminalProcess:
    def __init__(self, cfg: Optional[dict] = None, *, cfg_file: Optional[Path] = None,
                 transport_factory: Optional[Callable[[str, dict], Any]] = None,
                 clock: Callable[[], float] = time.time,
                 say: Callable[[str], None] = print) -> None:
        self.cfg_file = cfg_file
        self.cfg = cfg if cfg is not None else tc.load(cfg_file)
        self.name = tc.terminal_name(self.cfg)
        self.clock = clock
        self.say = say
        self._hub = None
        self._factory = transport_factory or self._default_transport
        self.conns: Dict[str, Connection] = {
            key: Connection(key, entry, self._factory(key, entry))
            for key, entry in self.cfg["daemons"].items()}
        self.running: Dict[str, Dict[str, Any]] = {}

    # ---- transport ------------------------------------------------------ #

    def _relay_hub(self):
        if self._hub is None:
            self._hub = wt.RelayHub(self.name)
            self._hub.backend_name = BACKEND_PREFIX + self.name
        return self._hub

    def _default_transport(self, key: str, entry: dict):
        return wt.transport_for(entry, self._relay_hub)

    def _secrets(self) -> List[str]:
        out = list(secret_env_values())
        for conn in self.conns.values():
            for k in tc.SECRET_KEYS:
                if conn.entry.get(k):
                    out.append(conn.entry[k])
            relay = conn.entry.get("relay")
            if isinstance(relay, dict) and relay.get("token"):
                out.append(relay["token"])
        return out

    def _save_entry(self, key: str, **values) -> None:
        conn = self.conns[key]
        conn.entry.update(values)

        def change(cfg):
            entry = cfg["daemons"].get(key)
            if entry is None:
                return None
            entry.update(values)
            return cfg
        try:
            tc.update(change, self.cfg_file)
        except tc.ConfigError as exc:
            log.warning("terminal: could not save daemon %s: %s", key, exc)

    async def _call(self, conn: Connection, path: str, body: dict, *, auth: bool = True,
                    timeout: float = wt.CALL_TIMEOUT):
        body = dict(body, protocol=PROTOCOL)
        return await conn.transport.call(path, body, token=conn.token if auth else None,
                                         timeout=timeout)

    # ---- enrolment ------------------------------------------------------ #

    async def enroll(self, conn: Connection) -> bool:
        entry = conn.entry
        if entry.get("terminal_id") and entry.get("token") and conn.status == "approved":
            return True
        if not entry.get("terminal_id") or not entry.get("enroll_secret"):
            secret = secrets.token_urlsafe(32)
            status, answer = await self._call(conn, "/terminal/register", {
                "name": self.name, "platform": platform_doc(), "version": __version__,
                "enroll_secret": secret, "hostname": socket.gethostname()}, auth=False)
            if status != 202:
                conn.status, conn.error = "error", f"register: HTTP {status} {answer.get('code') or ''}"
                return False
            self._save_entry(conn.key, terminal_id=answer["terminal_id"], enroll_secret=secret,
                             token=None, status="pending")
            conn.status = "pending"
            self.say(f"terminal: registered with {conn.key} as {answer['terminal_id']}; "
                     "waiting for a person to approve it on that daemon")
        status, answer = await self._call(conn, "/terminal/register/status", {
            "terminal_id": conn.entry["terminal_id"],
            "enroll_secret": conn.entry["enroll_secret"]}, auth=False)
        if status == 404 or (status == 401 and answer.get("code") == "token_mismatch"):
            self._save_entry(conn.key, terminal_id=None, enroll_secret=None, token=None, status=None)
            conn.status = "new"
            return False
        if status != 200:
            conn.status, conn.error = "error", f"register/status: HTTP {status}"
            return False
        verdict = answer.get("status")
        if verdict == "approved" and answer.get("token"):
            self._save_entry(conn.key, token=answer["token"], status="approved")
            conn.status = "approved"
            self.say(f"terminal: {conn.key} approved this terminal")
            return True
        if verdict == "approved" and conn.token:
            conn.status = "approved"
            return True
        if verdict == "approved":
            self._save_entry(conn.key, terminal_id=None, enroll_secret=None, status=None)
            conn.status = "new"
            return False
        if verdict in ("rejected", "revoked"):
            self._save_entry(conn.key, status=verdict)
            conn.status, conn.error = verdict, f"the daemon {verdict} this terminal"
            return False
        conn.status = "pending"
        return False

    def heartbeat_body(self, conn: Connection) -> dict:
        return {"platform": platform_doc(), "version": __version__,
                "home": str(Path.home()), **pool_facts(),
                "running": [jid for jid, r in self.running.items() if r["conn"] is conn]}

    async def heartbeat(self, conn: Connection) -> None:
        status, answer = await self._call(conn, "/terminal/heartbeat", self.heartbeat_body(conn))
        if status == 403 and answer.get("code") == "not_approved":
            # The person revoked this terminal: stop serving the daemon.
            self._save_entry(conn.key, status="revoked")
            conn.status, conn.error = "revoked", "the daemon revoked this terminal"
            return
        if status == 401:
            # The daemon no longer knows the token: enrol again.
            self._save_entry(conn.key, token=None, status=None, terminal_id=None,
                             enroll_secret=None)
            conn.status, conn.error = "new", "the daemon did not accept the token"
            return
        for jid in answer.get("cancel") or []:
            self.cancel(jid)

    # ---- jobs ----------------------------------------------------------- #

    def cancel(self, jid: str) -> None:
        run = self.running.get(jid)
        if run is not None:
            run["cancel"] = True
            self._kill(run)

    @staticmethod
    def _kill(run: dict) -> None:
        proc = run.get("proc")
        if proc is None or proc.returncode is not None:
            return
        from .test_exec import kill_tree

        try:
            kill_tree(proc)
        except Exception:  # noqa: BLE001
            log.warning("terminal: could not end job %s", run.get("job_id"), exc_info=True)

    async def run_job(self, conn: Connection, job: dict) -> None:
        from .test_exec import _proc_group_kwargs

        jid = job["job_id"]
        run: Dict[str, Any] = {"job_id": jid, "conn": conn, "proc": None, "cancel": False}
        self.running[jid] = run
        red = LineRedactor(self._secrets())
        exit_code: Optional[int] = None
        error: Optional[str] = None
        timed_out = False
        buffer: List[str] = []

        async def send(final: bool = False) -> None:
            text = "".join(buffer)
            buffer.clear()
            if final:
                text += red.flush()
            if not text:
                return
            try:
                status, answer = await self._call(conn, f"/terminal/job/{jid}/output", {"data": text})
            except wt.Unreachable as exc:
                log.warning("terminal: output of %s lost: %s", jid, exc)
                return
            if status == 200 and answer.get("cancel"):
                run["cancel"] = True
                self._kill(run)

        try:
            cwd = os.path.expanduser(job.get("cwd") or str(Path.home()))
            if not os.path.isdir(cwd):
                raise RuntimeError(f"cwd {cwd} is not a directory on this machine")
            argv = shell_argv(job.get("shell") or "", job["command"])
            spawn = dict(cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
                         stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                         **_proc_group_kwargs())
            if isinstance(argv, str):
                proc = await asyncio.create_subprocess_shell(argv, **spawn)
            else:
                proc = await asyncio.create_subprocess_exec(*argv, **spawn)
            run["proc"] = proc
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + float(job.get("timeout") or 600)
            last_send = loop.time()
            assert proc.stdout is not None
            while True:
                left = deadline - loop.time()
                if left <= 0:
                    timed_out = True
                    self._kill(run)
                    break
                try:
                    chunk = await asyncio.wait_for(proc.stdout.read(4096), min(left, SEND_EVERY))
                except asyncio.TimeoutError:
                    chunk = None
                if chunk == b"":
                    break
                if chunk:
                    buffer.append(red.feed(decoder.decode(chunk)))
                pending = sum(len(b) for b in buffer)
                if pending and (pending >= SEND_MAX or loop.time() - last_send >= SEND_EVERY):
                    await send()
                    last_send = loop.time()
            buffer.append(red.feed(decoder.decode(b"", final=True)))
            try:
                exit_code = await asyncio.wait_for(proc.wait(), 30)
            except asyncio.TimeoutError:
                self._kill(run)
                error = "the process did not end after its output closed"
        except Exception as exc:  # noqa: BLE001 -- reported as the job's failure
            error = str(exc) or type(exc).__name__
        finally:
            await send(final=True)
            body: Dict[str, Any] = {"exit_code": exit_code, "timed_out": timed_out}
            if error and not run["cancel"]:
                body["error"] = error
            try:
                await self._call(conn, f"/terminal/job/{jid}/done", body)
            except wt.Unreachable as exc:
                log.warning("terminal: the end of %s was not delivered: %s", jid, exc)
            self.running.pop(jid, None)

    # ---- the loop ------------------------------------------------------- #

    async def serve_daemon(self, conn: Connection) -> None:
        last_beat = 0.0
        tasks: set = set()
        while True:
            try:
                if not await self.enroll(conn):
                    if conn.status in ("rejected", "revoked"):
                        self.say(f"terminal: {conn.key}: {conn.error}; stopped serving it")
                        return
                    await asyncio.sleep(STATUS_EVERY if conn.status == "pending" else RETRY_AFTER)
                    continue
                now = self.clock()
                if now - last_beat >= HEARTBEAT_EVERY:
                    await self.heartbeat(conn)
                    last_beat = now
                    if conn.status != "approved":
                        continue
                if sum(1 for r in self.running.values() if r["conn"] is conn) >= MAX_JOBS:
                    await asyncio.sleep(1.0)
                    continue
                status, answer = await self._call(conn, "/terminal/poll", {"wait": POLL_WAIT},
                                                  timeout=POLL_WAIT + 5)
                if status == 200 and isinstance(answer.get("job"), dict):
                    task = asyncio.ensure_future(self.run_job(conn, answer["job"]))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
                elif status in (401, 403):
                    await self.heartbeat(conn)
                elif status not in (200, 204):
                    await asyncio.sleep(RETRY_AFTER)
            except wt.Unreachable as exc:
                conn.status, conn.error = "unreachable", str(exc)
                await asyncio.sleep(RETRY_AFTER)

    async def run(self) -> None:
        if not self.conns:
            raise RuntimeError("no daemon is configured: 'claunch terminal add-daemon URL' first")
        try:
            await asyncio.gather(*(self.serve_daemon(c) for c in self.conns.values()))
        finally:
            for run in list(self.running.values()):
                self._kill(run)
            for conn in self.conns.values():
                close = getattr(conn.transport, "close", None)
                if close is not None:
                    await close()
            if self._hub is not None:
                await self._hub.close()
