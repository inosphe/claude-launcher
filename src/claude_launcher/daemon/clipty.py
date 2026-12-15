"""The daemon's raw, unmanaged shell PTYs.

A session is a managed agent: named, arranged, restored. These are the
opposite end of the same pipe, and there are two kinds of them:

* :class:`ShellPty` — the dashboard's CLI tab. One per daemon, for the user
  alone: a plain interactive shell with no record, no harness and no
  lifecycle beyond the daemon's own. Spawned lazily on the first viewer, then
  left running — its state (directory, history, exports) is meant to outlive
  whichever browser tab is looking at it.
* :class:`SessionShell` — one per agent session, shown in that session's
  ``cli`` split pane. Same PTY, plus the proposal queue: the session's agent
  may read its output and propose input, and only the user accepts. A
  session's shell dies with the session (``daemon/session_shells.py``).

Concurrency model is borrowed from :class:`~claude_launcher.daemon.session
.Session`'s: all mutable state lives on the event loop; a dedicated daemon
reader thread pumps blocking PTY reads in via ``call_soon_threadsafe``. There
is less to observe, so no screen, no sampler, no log — just output relayed to
viewers and a bounded ring of it kept in memory, so a viewer that attaches
after output was produced (with nobody else watching) still sees what
happened. The wheel on the web side browses xterm's own scrollback, which is
why the browser gets a scrollback where the session terminal has none.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import secrets
import sys
import threading
import time
from collections import deque
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .. import store
from . import instance_manifest, pty_backend

log = logging.getLogger(__name__)

#: How much of the shell's output is kept for a late-joining viewer, raw.
#: No screen is rendered server-side, so this ring IS the scrollback — the
#: bytes a new viewer is replayed before they switch to live. Bounded so a
#: crashed command that floods the shell cannot balloon the daemon's memory.
SHELL_BUFFER_MAX = 256 * 1024

#: The most output one read returns, so a caller cannot ask the daemon to
#: copy the whole ring into one response and a slow reader stays cheap.
READ_MAX = 64 * 1024

#: How long :meth:`ShellPty.restart` waits for the retired child's reader
#: thread to come out of its blocking ``read()``. The child is killed and its
#: master fd closed before the wait starts, so the read ends at once on both
#: backends; the bound is there so a backend that does not come back cannot
#: hold the event loop -- the reader's own callbacks name the pty they read
#: and are inert once it is retired either way.
READER_RETIRE_TIMEOUT = 1.0

#: Set for the CLI tab's shell only. The shell is a session leader that the
#: daemon terminates as part of its own shutdown (``api._close_cli_shell``),
#: so a ``claunch daemon restart`` typed into this tab is SIGHUPed between its
#: stop and its start and never brings the successor up (claunch-k9fpi).
#: ``cli_sessions._cmd_daemon`` reads the marker and, on POSIX, hands that
#: restart to a process in a session of its own. On Windows the daemon's job
#: object allows no breakaway, so the hand-off would not leave it and the
#: start is still lost there (claunch-k9fpi: unresolved on win32). Nothing
#: else in the tree sets the marker, and a session's shell is not marked
#: because a session survives a keep restart.
CLI_TAB_ENV = "CLAUNCH_CLI_TAB"

#: A proposed line's own limits: long enough for a compound command or a
#: short script, short enough that the pane stays readable. The per-session
#: cap keeps one agent from filling the user's strip; the total cap bounds
#: the memory the daemon spends on proposals nobody has decided. Per-shell,
#: since every session has one.
SUGGESTION_MAX_TEXT = 4096
SUGGESTION_MAX_WHY = 1000
SUGGESTION_PENDING_PER_SESSION = 10
SUGGESTION_PENDING_MAX = 50
SUGGESTION_KEEP_DECIDED = 200

#: A nudge's note: what the user attaches when telling a session to look at
#: its shell. Long enough for a sentence about what changed, short enough
#: that the block stays a line in the session's terminal.
NUDGE_MAX_TEXT = 2000

#: The lines every nudge ends with (claunch-e9lb2): what the session does when
#: what it read in the shell calls for a command only the user may run. The
#: nudge itself types nothing into the shell; the one route in is a proposal
#: the user accepts, and the shell_* tools' guidance is the mcp-shell pack.
SUGGEST_HINT = (
    "If a command has to run in this shell (the user's privileges), ask the "
    "user with shell_suggest(text=<the exact input>, why=<one sentence>): it "
    "runs only when the user accepts it in the CLI pane. The pane may be "
    "closed: thread_shell_request posts the proposal as a thread card the "
    "user can accept. shell_suggestions "
    "shows whether it was accepted; then shell_read reads its output. Do not "
    "say it ran until that output shows it.",
    "Guide: prompt pack 'mcp-shell' -- load it with rebrief(pack=\"mcp-shell\") "
    "if your context does not hold it.",
)


def _now() -> str:
    """UTC seconds, the timestamp shape the daemon's records use."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def default_shell_argv() -> List[str]:
    """The platform's own interactive shell, spoken plainly.

    ``$SHELL`` on Unix can point at a login shell (a stray ``~/.profile``
    echo is noise the tab survives); ``/bin/sh`` is the fallback that always
    exists. ``COMSPEC`` on Windows is the console host configured by the
    system (``cmd.exe`` in practice); a user who wants PowerShell sets
    ``daemon.shell`` in the config instead.
    """
    if sys.platform == "win32":
        return [os.environ.get("COMSPEC") or "cmd.exe"]
    return [os.environ.get("SHELL") or "/bin/sh"]


def _config_argv(shell: object) -> Optional[List[str]]:
    """A ``daemon.shell`` config value, normalized to an argv or ``None``."""
    if shell is None:
        return None
    if isinstance(shell, list):
        return [str(s) for s in shell]
    if isinstance(shell, str):
        return shell.split() or None   # a bare "powershell" should just work
    return None


class ShellPty:
    """Owns one persistent shell child; the CLI tab's shell.

    The user's own terminal and nothing else: no proposal queue, no agent
    routes (those are :class:`SessionShell`). Spawned lazily: the first
    WebSocket viewer calls :meth:`start_once`, which starts the child and
    leaves it running until the shell exits on its own or the daemon shuts
    down. ``start_once`` only ever starts a child that never was started — a
    shell stopped mid-daemon (the user typed ``exit``) stays stopped until a
    viewer's ``restart`` control revives it. An asymmetry that is the point:
    after a daemon restart there is no old shell to miss and the tab comes up
    fresh; while the daemon lives, an exited shell is a deliberate stop, and
    only a person may undo it.
    """

    def __init__(
        self,
        *,
        argv: Optional[Sequence[str]] = None,
        cwd: Optional[str] = None,
        cols: int = 100,
        rows: int = 30,
        config: Optional[dict] = None,
        cli_tab: bool = True,
    ) -> None:
        cfg = config if config is not None else store.daemon_config()
        self._argv = (
            list(argv)
            if argv is not None
            else (_config_argv(cfg.get("shell")) or default_shell_argv())
        )
        self._cwd = cwd if cwd is not None else (cfg.get("shell_cwd") or None)
        #: Whether this child carries the CLI tab marker (see CLI_TAB_ENV).
        #: The tab's shell does; a session's shell does not — the marker is
        #: read by ``claunch daemon restart`` and only that tab's shell was
        #: ever intended to hand the restart off.
        self._cli_tab = cli_tab
        self._cols, self._rows = cols, rows
        #: Whether a child was ever spawned for this daemon incarnation.
        self._ever_started = False
        self.exited = True
        self.exit_code: Optional[int] = None
        self.pid: Optional[int] = None
        self._pty = None
        self._reader: Optional[threading.Thread] = None
        #: The wait for an exit status that EOF outran (see :meth:`_on_eof`).
        self._eof_task: Optional[asyncio.Task] = None
        self._buffer: deque = deque()          # raw output chunks, oldest last
        self._buffered = 0                     # their total length
        #: Bytes ever read from the child in this incarnation. The ring keeps
        #: only its tail, so this is the cursor a reader resumes from: the
        #: buffer covers ``[_total - _buffered, _total)``.
        self._total = 0
        self._subscribers = set()
        self._loop = asyncio.get_running_loop()
        #: One writer into the PTY at a time; see :meth:`write_bytes`.
        self._write_lock = asyncio.Lock()
        #: One start, restart or shutdown at a time (see :meth:`_serial`).
        #: Made on first use, on the loop that uses it (claunch-iwx08).
        self._start_lock: Optional[asyncio.Lock] = None

    @property
    def cols(self) -> int:
        return self._cols

    @property
    def rows(self) -> int:
        return self._rows

    @property
    def total(self) -> int:
        """Bytes read from this incarnation — the cursor a later read uses."""
        return self._total

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    def _session_env(self) -> Dict[str, str]:
        """Env layered over the daemon's own for this shell's child.

        The CLI tab's shell is the user's own terminal and nothing else: it
        layers nothing. :class:`SessionShell` layers the template's common
        env instead.
        """
        return {}

    async def _serial(self, work):
        """Run ``work()`` under the start lock, as a task of this shell.

        Spawning blocks (the fork, the reader join), so it runs on a worker
        thread (:meth:`_restart_locked`) and the loop awaits it; the lock
        keeps two viewers that arrive together from both starting a child.
        The task is shielded: a caller cancelled mid-spawn (its socket went)
        does not cancel the spawn, whose child would then belong to no one.
        """
        if self._start_lock is None:
            self._start_lock = asyncio.Lock()
        lock = self._start_lock

        async def locked():
            async with lock:
                return await work()

        return await asyncio.shield(asyncio.ensure_future(locked()))

    async def start_once(self) -> bool:
        """Spawn the child if this daemon never had one; report whether it
        is running now."""

        async def work():
            if not self.exited:
                return True
            if self._ever_started:
                return False   # an exited shell stays exited until restart
            return await self._restart_locked()

        return await self._serial(work)

    async def restart(self, *, only_if_exited: bool = False) -> Optional[bool]:
        """Replace the child with a fresh shell (see :meth:`_restart_locked`).

        ``only_if_exited`` is the pane's restart control: decided under the
        lock, so a second frame that raced the first finds the shell the
        first one started alive and returns None instead of killing it.
        """

        async def work():
            if only_if_exited and not self.exited:
                return None
            return await self._restart_locked()

        return await self._serial(work)

    def _detach_child(self):
        """Take the current child and its reader off this shell.

        Clearing ``self._pty`` before the spawn is what makes the two
        callbacks an old reader posts harmless: they compare the pty they
        carry against ``self._pty``, and a retired one matches nothing.
        """
        pty, reader = self._pty, self._reader
        self._pty = None
        self._reader = None
        return pty, reader

    @staticmethod
    def _retire_child(pty, reader) -> None:
        """Kill and close a detached child, then wait for its reader.

        Runs on a worker thread. The join is bounded
        (:data:`READER_RETIRE_TIMEOUT`) — the pty is closed first, which is
        what ends the ``read()`` it is waiting in.
        """
        if pty is None:
            return
        try:
            pty.terminate(force=True)
        except Exception:  # noqa: BLE001 — best-effort teardown
            pass
        try:
            pty.close()
        except Exception:  # noqa: BLE001 — best-effort teardown
            pass
        if reader is not None and reader is not threading.current_thread():
            reader.join(READER_RETIRE_TIMEOUT)
            if reader.is_alive():
                log.warning("the retired shell's reader is still reading")

    async def _restart_locked(self) -> bool:
        """Replace the child with a fresh shell, clearing its ring buffer.

        Called under the start lock. The predecessor's teardown and the
        spawn run on a worker thread, in that order: neither may hold the
        loop (the spawn stopped it for 2.77 s, claunch-lrt95.17).

        The predecessor goes first, reader included (:meth:`_retire_child`):
        its reader would otherwise post an EOF after the successor is up, and
        that callback closed the *new* child -- a restart frame that arrived
        for a live shell killed the one it started (claunch-742jf.1). The
        callbacks carry the pty they read, so this holds whether or not the
        reader got out in time.

        New viewers are told and so are attached ones: a ``init`` broadcast
        announces the new pid, and the fresh child's first bytes follow it.
        """
        old_pty, old_reader = self._detach_child()
        self._buffer.clear()
        self._buffered = 0
        self._total = 0
        self.exited = False
        self.exit_code = None
        # The daemon's own environment is the base, corrected the way a PTY
        # child needs: the colour-answer family a parent leaves behind is
        # wrong for a terminal (``pty_backend.strip_inherited_color_answers``),
        # and the daemon's interpreter settings come out so a ``claunch``
        # typed into this tab cannot start with ``PYTHON_GIL=0`` (see
        # ``instance_manifest.INTERPRETER_ONLY_ENV``, claunch-t9xko). What the
        # session harness adds on top of the same base -- the template's
        # common env -- a SessionShell also layers here (``_session_env``);
        # the CLI tab's shell layers nothing.
        env = pty_backend.strip_inherited_color_answers(dict(os.environ))
        for var in instance_manifest.INTERPRETER_ONLY_ENV:
            env.pop(var, None)
        env.update(self._session_env())
        if sys.platform != "win32":   # cmd.exe has no termios to service
            env.setdefault("TERM", "xterm-256color")
            env.setdefault("COLORTERM", "truecolor")
        # The CLI tab's shell dies with the daemon; anything it must outlive
        # has to know it was started there (see CLI_TAB_ENV).
        if self._cli_tab:
            env[CLI_TAB_ENV] = "1"
        argv, cwd = self._argv, self._cwd or os.getcwd()
        cols, rows = self._cols, self._rows

        def replace():
            self._retire_child(old_pty, old_reader)
            # In this process even with the PTY host on (claunch-xnnct.1):
            # the shell has no record for a successor to adopt it by, so it
            # ends with the daemon, as the module docstring says.
            return pty_backend.spawn_local(
                argv, env=env, cwd=cwd, cols=cols, rows=rows,
            )

        try:
            self._pty = await self._loop.run_in_executor(None, replace)
        except pty_backend.PtyError as exc:
            log.warning("cannot spawn the CLI shell %r: %s", self._argv, exc)
            self.exited = True
            self._ever_started = True
            return False
        self._ever_started = True
        self.pid = self._pty.pid
        self._reader = threading.Thread(
            target=self._read_pump,
            args=(self._pty,),
            name="pty-read-cli",
            daemon=True,
        )
        self._reader.start()
        self._broadcast(("init", (self._cols, self._rows, self.pid)))
        return True

    async def shutdown(self, grace: float = 2.0) -> None:
        """Hang up the child and wait briefly; force-kill stragglers.

        Under the start lock, so a spawn in flight lands first and is the
        child this hangs up."""
        await self._serial(lambda: self._shutdown_locked(grace))

    async def _shutdown_locked(self, grace: float) -> None:
        if self.exited or self._pty is None:
            return
        try:
            self._pty.hangup()
        except Exception:  # noqa: BLE001 — best-effort teardown
            pass
        deadline = time.monotonic() + grace
        while not self.exited and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if not self.exited and self._pty is not None:
            try:
                self._pty.terminate(force=True)
            except Exception:  # noqa: BLE001 — best-effort teardown
                pass

    # ------------------------------------------------------------------ #
    # output pipeline (reader thread -> loop)
    # ------------------------------------------------------------------ #
    def _read_pump(self, pty) -> None:  # runs on the reader thread
        # ``pty`` is this thread's own incarnation, taken once: reading
        # ``self._pty`` on each pass made a retired reader follow the
        # successor -- two readers on one child (claunch-742jf.1).
        try:
            while True:
                chunk = pty.read()
                if not chunk:
                    break
                self._loop.call_soon_threadsafe(self._on_output, pty, chunk)
            self._loop.call_soon_threadsafe(self._on_eof, pty)
        except RuntimeError:
            pass  # event loop already closed (daemon teardown)

    def _on_output(self, pty, chunk: bytes) -> None:
        if self.exited or pty is not self._pty:
            return
        self._buffer.append(chunk)
        self._buffered += len(chunk)
        self._total += len(chunk)
        while self._buffered > SHELL_BUFFER_MAX:
            self._buffered -= len(self._buffer[0])
            self._buffer.popleft()
        self._broadcast(("data", chunk))

    def _on_eof(self, pty) -> None:
        # A retired incarnation ends quietly: restart() already killed and
        # closed it, and its exit code belongs to a child nobody is reading.
        if pty is not self._pty:
            return
        if self.exited:
            return
        self.exited = True
        code = pty.exit_code()
        if code is None:
            # EOF can reach the loop before the child's exit status is
            # collectable (claunch-0j6gb.1): read once, a shell that exited 0
            # was reported as None (claunch-gqmdj). Wait for it off the loop's
            # critical path, bounded like the session's own wait
            # (Session._await_missing_exit_code).
            self._eof_task = self._loop.create_task(self._await_eof_exit_code(pty))
            return
        self._finish_eof(pty, code)

    async def _await_eof_exit_code(self, pty) -> None:
        """Re-poll ``pty``'s exit status for up to ``pty_backend.REAP_TIMEOUT``.

        A restart while this waits retires ``pty`` and installs a successor;
        the result then belongs to a child nobody is reading, and the shell's
        state -- the successor's -- is left alone.
        """
        deadline = time.monotonic() + pty_backend.REAP_TIMEOUT
        code = None
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            await asyncio.sleep(min(0.02, left))
            if pty is not self._pty:
                return
            code = pty.exit_code()
            if code is not None:
                break
        if pty is not self._pty:
            return
        if code is None:
            log.warning("exit code of the shell unknown: the child was not "
                        "collected within %.1fs", pty_backend.REAP_TIMEOUT)
        self._finish_eof(pty, code)

    def _finish_eof(self, pty, code: Optional[int]) -> None:
        self.exit_code = code
        try:
            pty.close()
        except Exception:  # noqa: BLE001 — best-effort teardown
            pass
        self._broadcast(("exit", code))

    # ------------------------------------------------------------------ #
    # commands
    # ------------------------------------------------------------------ #
    async def write_bytes(self, data: bytes, writer: object = None) -> None:
        """Keystrokes from a viewer. Dropped while the shell is dead.

        ``writer`` names the viewer, and a shell has as many as it has
        windows open on it. It is carried for the same reason a session
        carries it: the Windows backend holds a character split across two
        calls, and that fragment must not be finished off by somebody
        else's bytes (Session.write_bytes).
        """
        if self.exited or self._pty is None:
            return
        # One writer at a time, and off the loop: the same two rules a
        # session's writes follow, for the same reasons (Session.write_bytes).
        async with self._write_lock:
            await self._loop.run_in_executor(
                None, functools.partial(self._pty.write, data, writer)
            )

    def forget_writer(self, writer: object) -> None:
        """A viewer has gone; drop the partial character it never finished."""
        if self._pty is not None:
            self._pty.forget_writer(writer)

    # ------------------------------------------------------------------ #
    # shared reading (agents)
    # ------------------------------------------------------------------ #
    def read_output(self, after: Optional[int] = None, limit: int = READ_MAX) -> dict:
        """A slice of the output ring, for a reader that is not a terminal.

        ``after`` is the ``offset`` a previous read returned; without one the
        caller gets the tail. Offsets are absolute byte positions in this
        incarnation, so they survive the ring dropping old bytes: a reader
        that fell behind is told how much it missed (``dropped``) and
        resumes at ``retained_from`` instead of silently skipping it.
        """
        limit = max(1, min(int(limit), READ_MAX))
        blob = b"".join(self._buffer)
        retained_from = self._total - len(blob)
        if after is None:
            start = max(retained_from, self._total - limit)
            dropped = 0
        else:
            start = max(int(after), retained_from)
            dropped = max(0, retained_from - int(after)) if int(after) < self._total else 0
            start = min(start, self._total)
        end = min(self._total, start + limit)
        chunk = blob[start - retained_from:end - retained_from]
        return {
            "offset": end,
            "start": start,
            "end": end,
            "total": self._total,
            "pid": self.pid,
            "retained_from": retained_from,
            "dropped": dropped,
            # The cursor is from an earlier incarnation (the shell was
            # restarted); its numbering began again at 0.
            "reset": after is not None and int(after) > self._total,
            "text": chunk.decode("utf-8", "replace"),
            "exited": self.exited,
            "exit_code": self.exit_code,
        }

    def resize(self, cols: int, rows: int) -> None:
        """The viewer's grid. Remembered for the next child, applied and
        announced to every attached viewer when one is alive."""
        if cols == self._cols and rows == self._rows:
            return
        self._cols, self._rows = cols, rows
        if not self.exited and self._pty is not None:
            try:
                self._pty.resize(cols, rows)
            except Exception:  # noqa: BLE001 — racing child exit
                pass
        self._broadcast(("resize", (cols, rows)))

    # ------------------------------------------------------------------ #
    # subscribers (WebSocket viewers)
    # ------------------------------------------------------------------ #
    def attach(self) -> Tuple[asyncio.Queue, bytes]:
        """Subscribe a viewer and hand it the output ring in one step.

        Both halves run synchronously on the loop, so the snapshot covers
        exactly the bytes published before this viewer subscribed and the
        queue carries everything after — no gap and no duplicate.
        """
        q: asyncio.Queue = asyncio.Queue(maxsize=1024)
        self._subscribers.add(q)
        return q, b"".join(self._buffer)

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def _broadcast(self, item: Tuple[str, object]) -> None:
        dead = []
        for q in self._subscribers:
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                dead.append(q)  # slow consumer: drop it, it can reattach
        for q in dead:
            self._subscribers.discard(q)


class SessionShell(ShellPty):
    """One agent session's own shell — the session's ``cli`` split pane.

    The same PTY the CLI tab has, with one thing added: the agent driving
    that session may **read** its output and **propose** input, and only the
    user accepts. There is no path from a proposal to the child except
    :meth:`accept`, which the user's side (the pane's run button, or
    ``claunch shell accept``) calls — the MCP tools have no accept tool and
    the route refuses a session-shaped accept (``daemon/shell_api.py``).

    Where that agent read to is kept here (``last_read``), so "show me only
    what is new" survives the agent's context: a reader that lost its offset
    reads forward from the cursor instead of starting over at the tail, and
    a nudge (:meth:`nudge_text`) can say where to read.

    Every shell here belongs to exactly one session and dies with it
    (``daemon/session_shells.py``), which is what makes the boundary
    legible: a proposal can only be made to the shell of the session that
    made it, so there is nothing to authorize across sessions.
    """

    def __init__(self, **kwargs) -> None:
        kwargs.setdefault("cli_tab", False)
        super().__init__(**kwargs)
        #: Input proposed by this session's agent, by suggestion id. A
        #: proposal is text and a reason; only the user's accept writes it.
        self._suggestions: Dict[str, dict] = {}
        #: How many proposals this shell has ever taken, counted up and never
        #: cleared (claunch-z7uo8). The queue's own length cannot carry that:
        #: a decided row falls off the ring (``_prune_suggestions``), so the
        #: count would fall and a reader watching it for "something new came
        #: in" would see the arrival and its own decision cancel out. The
        #: rail reads this beside ``total`` for the same question about
        #: output — has anything happened here since the user last looked.
        self.suggested_total = 0
        #: Where this session's agent last read to, and the pid of the child
        #: that numbering belongs to. The daemon keeps it because the offset
        #: a read returns otherwise lives only in the reader's own context,
        #: and a compacted context loses it — after which every read is a
        #: tail again and the output in between is never looked at. The pid
        #: is part of the cursor: a restarted shell numbers its bytes from 0
        #: again, so an offset from the previous child points into the new
        #: one's middle.
        self.last_read = 0
        self.last_read_pid: Optional[int] = None
        #: Called with ``"input"`` or ``"output"`` on shell activity
        #: (``daemon/shell_nudge.py``, claunch-2v5cp); the registry sets it.
        self.on_activity: Optional[Callable[[str], None]] = None
        #: The child that has had input -- output before a child's first
        #: input is its own start-up (prompt, banner), not activity.
        self._input_pid: Optional[int] = None

    # ------------------------------------------------------------------ #
    # the session's read cursor (the daemon's memory of it)
    # ------------------------------------------------------------------ #
    @property
    def read_cursor(self) -> int:
        """Where this session's next default read starts.

        ``0`` when the cursor belongs to a previous child (the shell was
        restarted): its numbering began again, so nothing of the current
        output has been read.
        """
        return self.last_read if self.last_read_pid == self.pid else 0

    @property
    def unread_bytes(self) -> int:
        """Output this session's agent has not been handed yet."""
        return max(0, self.total - self.read_cursor)

    def read_output(self, after: Optional[int] = None, limit: int = READ_MAX) -> dict:
        """:meth:`ShellPty.read_output`, and the read moves the cursor.

        Every read by this session advances ``last_read`` to where the
        returned slice ended, so the next default read continues from there
        instead of asking the agent to carry an offset across turns.
        """
        out = super().read_output(after, limit)
        self.last_read = int(out["offset"])
        self.last_read_pid = out["pid"]
        return out

    def read_from_last(self, limit: int = READ_MAX) -> dict:
        """Read forward from where this session last read.

        The pane's and the MCP tool's default read (``daemon/shell_api.py``
        passes no ``after`` when the request names no offset). An offset
        from a restarted shell is not usable, so that case reads the new
        child from its first byte.
        """
        return self.read_output(self.read_cursor, limit)

    # ------------------------------------------------------------------ #
    # activity (the automatic nudge's input, claunch-2v5cp)
    # ------------------------------------------------------------------ #
    def _activity(self, kind: str) -> None:
        hook = self.on_activity
        if hook is None:
            return
        try:
            hook(kind)
        except Exception:  # noqa: BLE001 -- a nudge must never cost output
            log.warning("session shell activity hook failed", exc_info=True)

    def _on_output(self, pty, chunk: bytes) -> None:
        before = self.total
        super()._on_output(pty, chunk)
        if self.total != before and self._input_pid is not None and self._input_pid == self.pid:
            self._activity("output")

    async def write_bytes(self, data: bytes, writer: object = None) -> None:
        """:meth:`ShellPty.write_bytes`, and the input counts as activity."""
        if not data or self.exited or self._pty is None:
            return await super().write_bytes(data, writer)
        self._input_pid = self.pid
        self._activity("input")
        await super().write_bytes(data, writer)

    def nudge_text(self, text: str = "") -> str:
        """The block the user's nudge types into this session's terminal.

        The user's note (optional) and the one fact worth carrying: where
        the unread output starts. ``shell_read`` with no offset reads from
        exactly there, so the session does not have to remember a number.
        """
        # One line for the note: a block the session reads at a glance beats
        # a paragraph that no longer looks like a nudge.
        note = " ".join((text or "").split())
        if "\x00" in note:
            raise ValueError("text must not contain NUL")
        if len(note) > NUDGE_MAX_TEXT:
            raise ValueError(f"text is longer than {NUDGE_MAX_TEXT} characters")
        after = self.read_cursor
        unread = self.unread_bytes
        lines = ["[claunch nudge]" + (f" {note}" if note else "")]
        lines.append(
            f"Your session's shell has {unread} unread bytes from offset "
            f"{after}; shell_read with no offset reads from there."
        )
        lines.extend(SUGGEST_HINT)
        return "\n".join(lines)

    def activity_nudge_text(self, counts: dict) -> str:
        """The block the automatic nudge types (``daemon/shell_nudge.py``).

        Empty -- send nothing -- when only output happened and the session
        has already read all of it: there is nothing new to point at.
        """
        inputs = int(counts.get("input") or 0)
        outputs = int(counts.get("output") or 0)
        if not inputs and not self.unread_bytes:
            return ""
        parts = []
        if inputs:
            parts.append(f"{inputs} input")
        if outputs:
            parts.append(f"{outputs} output")
        return self.nudge_text(
            "shell activity (" + ", ".join(parts) + " event(s)) -- check the shell"
        )

    def _session_env(self) -> Dict[str, str]:
        """The template's common env (``template.env``), re-read per spawn.

        The lowest layer :func:`claude_launcher.runner.child_env` applies to
        the session's own harness child; this pane is where the user runs git
        by hand, and it needs the same GIT_CONFIG_GLOBAL for the same
        identity (claunch-ol3w0). A config the store cannot read must not
        cost the session its shell.
        """
        try:
            return store.template_env()
        except Exception:  # noqa: BLE001 -- a broken config, not a lost shell
            log.warning("cannot read the template env for the session shell", exc_info=True)
            return {}

    # ------------------------------------------------------------------ #
    # input proposals (the agent proposes, the user decides)
    # ------------------------------------------------------------------ #
    def suggestions(self, state: Optional[str] = None) -> List[dict]:
        """The proposal queue, oldest first; ``state`` filters it."""
        rows = [dict(r) for r in self._suggestions.values()]
        if state:
            rows = [r for r in rows if r["state"] == state]
        return rows

    def suggest(self, session: str, text: str, why: str = "") -> dict:
        """Queue text this session's agent proposes the user run.

        Nothing here reaches the child: a proposal is a row the session's
        ``cli`` pane shows beside its accept control.
        """
        session = (session or "").strip()
        if not session:
            raise ValueError("session is required")
        text = (text or "").strip()
        if not text:
            raise ValueError("text is required")
        if "\x00" in text:
            raise ValueError("text must not contain NUL")
        if len(text) > SUGGESTION_MAX_TEXT:
            raise ValueError(f"text is longer than {SUGGESTION_MAX_TEXT} characters")
        if len(why or "") > SUGGESTION_MAX_WHY:
            raise ValueError(f"why is longer than {SUGGESTION_MAX_WHY} characters")
        pending = [r for r in self._suggestions.values() if r["state"] == "pending"]
        if len(pending) >= SUGGESTION_PENDING_MAX:
            raise ValueError("the shell already has the maximum number of pending suggestions")
        if sum(1 for r in pending if r["session"] == session) >= SUGGESTION_PENDING_PER_SESSION:
            raise ValueError(f"{session} already has {SUGGESTION_PENDING_PER_SESSION} pending suggestions")
        row = {
            "id": "sh-" + secrets.token_hex(3),
            "session": session,
            "text": text,
            "why": why or "",
            "state": "pending",
            "created_at": _now(),
            "decided_at": None,
            "decided_by": None,
        }
        self._suggestions[row["id"]] = row
        self.suggested_total += 1
        self._prune_suggestions()
        self._broadcast_suggestions()
        return dict(row)

    def decide(self, sid: str, state: str, by: str) -> dict:
        """Move a pending proposal to ``state`` (``accepted``/``rejected``).

        Deciding does not write anything; :meth:`accept` does that after it.
        """
        row = self._suggestions.get(sid)
        if row is None:
            raise KeyError(sid)
        if row["state"] != "pending":
            raise ValueError(f"suggestion {sid} was already {row['state']}")
        row["state"] = state
        row["decided_at"] = _now()
        row["decided_by"] = by
        self._prune_suggestions()
        self._broadcast_suggestions()
        return dict(row)

    def withdraw(self, sid: str, session: str) -> dict:
        """The proposing session takes its own pending suggestion back."""
        row = self._suggestions.get(sid)
        if row is None:
            raise KeyError(sid)
        if row["session"] != session:
            raise PermissionError("only the session that proposed it may withdraw a suggestion")
        return self.decide(sid, "withdrawn", session)

    async def accept(self, sid: str, by: str = "user") -> dict:
        """The user accepts: type the text (and Enter) into the child."""
        row = self._suggestions.get(sid)
        if row is None:
            raise KeyError(sid)
        if row["state"] != "pending":
            raise ValueError(f"suggestion {sid} was already {row['state']}")
        if self.exited or self._pty is None:
            raise RuntimeError("the shell is not running; restart it in the session's CLI pane first")
        row = self.decide(sid, "accepted", by)
        await self.write_bytes(row["text"].encode("utf-8") + b"\r", "suggestion")
        return row

    def _broadcast_suggestions(self) -> None:
        self._broadcast(("suggestions", self.suggestions("pending")))

    def _prune_suggestions(self) -> None:
        """Keep the queue bounded: decided rows fall off oldest first."""
        decided = [r for r in self._suggestions.values() if r["state"] != "pending"]
        if len(decided) <= SUGGESTION_KEEP_DECIDED:
            return
        decided.sort(key=lambda r: r["created_at"])
        for row in decided[: len(decided) - SUGGESTION_KEEP_DECIDED]:
            self._suggestions.pop(row["id"], None)
