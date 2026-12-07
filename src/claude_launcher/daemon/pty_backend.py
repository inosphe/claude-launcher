"""Cross-platform PTY spawning: ConPTY (pywinpty) on Windows, ``pty`` on Unix.

Both backends expose the same tiny blocking interface — ``read`` (blocks, empty
bytes on EOF), ``write``, ``resize``, liveness and exit code — and the session
layer pumps ``read`` from a dedicated thread on every platform, so there is a
single concurrency model regardless of OS.
"""

from __future__ import annotations

import codecs
from collections import OrderedDict
import functools
import os
import shutil
import subprocess
import sys
from typing import Dict, Optional, Sequence



#: Seconds :meth:`PtyHandle.reap` waits for a child that has closed its
#: terminal to be collected.
REAP_TIMEOUT = 0.5

#: Seconds a POSIX spawn through ``setsid -c`` waits for the PTY to become
#: the child's controlling terminal before it kills the child and fails.
#: Measured wait over 200 spawns: median 0.60 ms, max 1.21 ms; it polls
#: every 0.5 ms (claunch-lrt95.17).
CTTY_TIMEOUT = 2.0

class PtyError(Exception):
    """Raised when a PTY child cannot be spawned."""


class PtyHandle:
    """Interface both platform backends implement."""

    pid: Optional[int] = None

    def read(self) -> bytes:  # blocking; b"" signals EOF
        raise NotImplementedError

    def write(self, data: bytes, writer: object = None) -> None:
        """Write ``data``, on behalf of ``writer``.

        ``writer`` identifies who is writing. A backend that has to decode
        (Windows) carries a partial character between calls, and a partial
        character belongs to the writer that sent its leading bytes -- see
        :meth:`_WinPty.write`. Backends that pass bytes through ignore it.
        """
        raise NotImplementedError

    def forget_writer(self, writer: object) -> None:
        """Drop whatever was being held for ``writer``; it will write no more."""
        return None

    def resize(self, cols: int, rows: int) -> None:
        raise NotImplementedError

    def isalive(self) -> bool:
        raise NotImplementedError

    def exit_code(self) -> Optional[int]:
        raise NotImplementedError

    def reap(self, timeout: float = REAP_TIMEOUT) -> Optional[int]:
        """The exit code, read once the output has ended (EOF).

        :meth:`exit_code` is a poll; this is the reading for the end of the
        session, where a backend may have to wait a moment for the child to
        be collected. The default has nothing to wait for."""
        return self.exit_code()

    def terminate(self, force: bool = False) -> None:
        raise NotImplementedError

    def hangup(self) -> None:
        """Tell the child its terminal went away.

        An interactive shell ignores SIGTERM, so a soft stop by
        :meth:`terminate` waited out every grace period it was given
        (claunch-t9z1o: 2.0 s per shell hook at each daemon shutdown).
        SIGHUP is what a closed terminal sends: the shell exits and passes it
        on to its jobs. A backend without that signal stops softly instead."""
        self.terminate(force=False)

    def close(self) -> None:
        raise NotImplementedError


#: The PTY host client (``ptyhost.client.HostClient``) when the daemon runs its
#: sessions in a PTY host (daemon setting ``pty_host``, claunch-xnnct); None
#: spawns in this process. Set once at daemon start by :func:`use_host`.
_host = None


def use_host(client) -> None:
    """Route :func:`spawn` through a PTY host client, or back here (None)."""
    global _host
    _host = client


#: The pid of a PTY host this daemon could neither use nor end
#: (claunch-xnnct.1). Its sessions still run there, so restore_all must not
#: relaunch them: the same conversation would run twice.
_stranded: Optional[int] = None


def mark_stranded(pid: Optional[int]) -> None:
    global _stranded
    _stranded = pid


def stranded_host() -> Optional[int]:
    return _stranded


def installed_host():
    """The installed PTY host client, open or not (None when the daemon
    spawns its sessions itself)."""
    return _host


def current_host():
    """The installed PTY host client while its connection is open, else None."""
    host = _host
    if host is not None and not host.closed.is_set():
        return host
    return None


def spawn(
    argv: Sequence[str],
    *,
    env: Dict[str, str],
    cwd: str,
    cols: int,
    rows: int,
    name: str = "",
) -> PtyHandle:
    """Spawn ``argv`` under a new PTY sized ``cols`` x ``rows``.

    In the PTY host when one is installed (:func:`use_host`) and its
    connection is open; here otherwise. ``name`` is the session's, which the
    host keeps beside the session: the next daemon matches it to adopt the
    session after a restart (claunch-xnnct.1)."""
    host = _host
    if host is not None and not host.closed.is_set():
        return host.spawn(argv, env=env, cwd=cwd, cols=cols, rows=rows, name=name)
    return spawn_local(argv, env=env, cwd=cwd, cols=cols, rows=rows)


def spawn_local(
    argv: Sequence[str],
    *,
    env: Dict[str, str],
    cwd: str,
    cols: int,
    rows: int,
) -> PtyHandle:
    """Spawn ``argv`` under a new PTY in this process (the host uses this)."""
    if sys.platform == "win32":
        return _WinPty(argv, env=env, cwd=cwd, cols=cols, rows=rows)
    return _UnixPty(argv, env=env, cwd=cwd, cols=cols, rows=rows)


#: ``FORCE_COLOR`` values that mean "off". The variable is the one member of
#: this family whose presence can also mean *on*, so only the negative
#: readings are dropped -- an operator who exported ``FORCE_COLOR=1`` is
#: answering for the child, not about a pipe they own.
_FORCE_COLOR_OFF = ("", "0", "false")

#: ``TERM`` values that say "there is no terminal here".
_TERM_NOT_A_TERMINAL = ("", "dumb")


def strip_inherited_color_answers(env: Dict[str, str]) -> Dict[str, str]:
    """``env`` minus the "do not colour your output" answers it inherited.

    The daemon is routinely started from inside an agent session's tool shell
    (that is where ``claunch daemon start``, ``claunch web`` and every command
    that autostarts the daemon get run), and such a shell exports
    ``NO_COLOR=1`` / ``FORCE_COLOR=0`` / ``TERM=dumb`` so that *its own*
    subprocess prints plain text for a transcript. The daemon then hands its
    environment to every PTY child it spawns, and those answers are wrong
    there: a session's child draws a TUI into a real PTY that a terminal
    renders -- xterm.js in the web UI, or the terminal behind ``claunch
    attach``. Claude Code honours ``NO_COLOR`` and ``TERM=dumb`` (each alone
    is enough, measured), so an inherited pair turns the whole interface
    monochrome for the life of the daemon, while a harness that consults
    neither (codex) keeps its colours -- which is what the split looks like
    from the outside.

    Dropped rather than replaced, so nothing is asserted that the operator did
    not ask for: on Unix the caller's ``TERM`` default fills the hole, and a
    session that really wants plain output still sets ``NO_COLOR`` through its
    own ``--env`` or its profile's, both of which are applied after this.
    """
    out = dict(env)
    out.pop("NO_COLOR", None)
    if out.get("FORCE_COLOR", "").strip().lower() in _FORCE_COLOR_OFF:
        out.pop("FORCE_COLOR", None)
    if out.get("TERM", "").strip().lower() in _TERM_NOT_A_TERMINAL:
        out.pop("TERM", None)
    return out


class _WinPty(PtyHandle):
    """ConPTY via pywinpty's ptyprocess-style ``PtyProcess``.

    pywinpty's ``read`` returns *decoded text*; it is re-encoded to UTF-8 here
    so the rest of the pipeline is bytes-only like the Unix backend. Writes
    go the other way, and that direction has to remember what it has seen:
    see :meth:`write`.
    """

    def __init__(self, argv, *, env, cwd, cols, rows):
        try:
            import winpty
        except ImportError as exc:  # pragma: no cover - dependency marker
            raise PtyError("pywinpty is required on Windows") from exc
        try:
            self._pty = winpty.PtyProcess.spawn(
                list(argv), cwd=cwd, env=env, dimensions=(rows, cols)
            )
        except Exception as exc:
            raise PtyError(f"could not spawn {argv[0]!r}: {exc}") from exc
        self.pid = self._pty.pid
        # The Unix backend ends the child's whole process group; on Windows
        # the equivalent is a kill-on-close job. pywinpty's terminate only
        # ever reaches the one pid it spawned, and the MCP server, the bash
        # tool's children and any background script the harness left running
        # would otherwise survive the session that started them.
        from . import win_job

        self._job = win_job.ProcessJob.for_pid(self.pid)
        self._open_decoder()

    def read(self) -> bytes:
        try:
            data = self._pty.read(65536)
        except (EOFError, OSError):
            return b""
        if not data:
            return b""
        return data.encode("utf-8", errors="replace") if isinstance(data, str) else data

    #: A session's writers are its viewers plus its own delivery, send-keys
    #: and paste paths, so the count is small and bounded by the people
    #: looking at one terminal. The cap is a backstop against a caller that
    #: invents a key per write rather than per writer: past it the oldest is
    #: dropped, which costs that writer a partial character and nothing else.
    MAX_WRITERS = 64

    def _open_decoder(self) -> None:
        """The decoders :meth:`write` carries between calls, one per writer."""
        self._in: "OrderedDict[object, codecs.IncrementalDecoder]" = OrderedDict()

    def _decoder_for(self, writer: object) -> codecs.IncrementalDecoder:
        dec = self._in.get(writer)
        if dec is None:
            if len(self._in) >= self.MAX_WRITERS:
                self._in.popitem(last=False)
            dec = codecs.getincrementaldecoder("utf-8")("replace")
            self._in[writer] = dec
        else:
            self._in.move_to_end(writer)
        return dec

    def forget_writer(self, writer: object) -> None:
        self._in.pop(writer, None)

    def write(self, data: bytes, writer: object = None) -> None:
        """Bytes in, text out, with a sequence split across two calls kept.

        ConPTY takes text, so what a viewer typed is decoded here. Decoding
        each call on its own destroyed any character whose bytes were split
        between two of them: the leading bytes became U+FFFD at the end of
        one call and the trailing bytes became U+FFFD at the start of the
        next, so one character typed reached the child as two replacement
        characters. ASCII cannot show it -- one byte per character -- and
        Hangul is three bytes per syllable, which is where it was reported
        (s586, 2026-09-20: syllables going missing while typing quickly).

        Splits are ordinary. Every writer into a PTY chunks by something
        that is not a character boundary: a socket frame, a pipe read, a
        buffer that filled. So a decoder is kept and fed, and a trailing
        fragment waits here for the rest of its character. Bytes that can
        begin no sequence are still replaced, so rubbish cannot stall what
        follows it.

        One decoder per writer, because a partial character belongs to the
        writer that sent its leading bytes. A single decoder was enough only
        as long as nobody wrote between those two calls, and a session has
        several writers: each viewer, the delivery queue, send-keys. The
        lock in Session.write_bytes keeps two of them out of one decoder at
        the same moment; it does not keep a delivery from landing in the gap
        between a viewer's two frames, and then the delivery's first bytes
        were read as the end of the viewer's character. Measured on the two
        syllables of a Hangul word split over two frames with one delivery
        between them, four of the five split points lost a syllable (s586,
        2026-09-22).
        """
        text = self._decoder_for(writer).decode(data)
        if text:
            self._pty.write(text)

    def resize(self, cols: int, rows: int) -> None:
        self._pty.setwinsize(rows, cols)

    def isalive(self) -> bool:
        try:
            return bool(self._pty.isalive())
        except Exception:
            return False

    def exit_code(self) -> Optional[int]:
        if self.isalive():
            return None
        return getattr(self._pty, "exitstatus", None)

    def terminate(self, force: bool = False) -> None:
        # The gentle path keeps going through pywinpty (a console interrupt
        # the harness may handle); the forced one ends the tree as a unit so
        # that nothing under the child gets to outlive it.
        try:
            self._pty.terminate(force=force)
        except Exception:
            pass
        if force and self._job is not None:
            self._job.terminate()

    def close(self) -> None:
        try:
            self._pty.close()
        except Exception:
            pass
        # Closing the last job handle is the kill for whatever the child
        # left behind -- the case where it exited on its own and _finish is
        # tidying up after it.
        if self._job is not None:
            self._job.close()


@functools.cache
def _setsid_ctty() -> Optional[str]:
    """``setsid`` if it can take a controlling terminal (``-c``), else None.

    Asked of the binary once, on a PTY of its own: a ``setsid`` without
    ``-c`` (or without the TIOCSCTTY it makes) fails the probe, and the
    spawn keeps its ``preexec_fn``.
    """
    import pty

    path = shutil.which("setsid")
    if path is None:
        return None
    master, slave = pty.openpty()
    try:
        done = subprocess.run(
            [path, "-c", "true"],
            stdin=slave, stdout=slave, stderr=slave,
            close_fds=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        os.close(slave)
        os.close(master)
    return path if done.returncode == 0 else None


class _UnixPty(PtyHandle):
    """A ``pty.openpty`` pair with the child re-parented onto it as its
    controlling terminal (so ``C-c`` and friends work through the line
    discipline, tmux-style)."""

    def __init__(self, argv, *, env, cwd, cols, rows):
        import fcntl
        import pty
        import struct
        import termios

        self._master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

        def _become_session_leader():  # pragma: no cover - child process
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        # The child must lead a new session with the PTY as its controlling
        # terminal. Doing that in ``preexec_fn`` costs CPython its vfork path:
        # the plain fork copies the parent's page tables, 380 ms at 8 GB RSS
        # and 2.77 s on the live daemon (claunch-lrt95.17), against 0.3 ms
        # without it. ``setsid -c`` does the same two calls in the child after
        # the exec; without it the hook stays.
        setsid = _setsid_ctty()
        if setsid is not None:
            # A program named with a directory part is looked up where the
            # exec will look: the child's ``cwd`` (claunch-lrt95.22). A bare
            # name is found on PATH; an absolute path ignores the join.
            program = argv[0]
            if os.path.dirname(program):
                program = os.path.join(cwd or "", program)
            if shutil.which(program, path=env.get("PATH", os.defpath)) is None:
                os.close(self._master)
                os.close(slave)
                raise PtyError(f"could not spawn {argv[0]!r}: not found")
            cmd, hook = [setsid, "-c", *argv], None
        else:
            cmd, hook = list(argv), _become_session_leader
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=env,
                cwd=cwd,
                close_fds=True,
                preexec_fn=hook,
            )
        except OSError as exc:
            os.close(self._master)
            os.close(slave)
            raise PtyError(f"could not spawn {argv[0]!r}: {exc}") from exc
        finally:
            try:
                os.close(slave)
            except OSError:
                pass
        self.pid = self._proc.pid
        if hook is None:
            self._await_terminal()

    def _await_terminal(self, timeout: Optional[float] = None) -> None:
        """Wait for ``setsid -c`` to have made the PTY the child's terminal.

        ``Popen`` returns once ``setsid`` is exec'd, before it has called
        setsid() and TIOCSCTTY: until then the child is still in the
        daemon's own session and process group, and a ``killpg`` meant for
        it (``resize``'s SIGWINCH, a teardown) would reach the daemon. The
        PTY's foreground group becomes the child's pid at the TIOCSCTTY,
        which is the last step before the exec of ``argv``.
        """
        import time

        if timeout is None:
            timeout = CTTY_TIMEOUT
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.tcgetpgrp(self._master) == self.pid:
                    return
            except OSError:
                pass
            if self._proc.poll() is not None:
                # It ended first (setsid failed, or ``argv`` exited at once):
                # nothing to wait for. The reader sees EOF and the code.
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.0005)
        try:
            self._proc.kill()
            self._proc.wait(1.0)
        except (OSError, subprocess.SubprocessError):
            pass
        os.close(self._master)
        raise PtyError(
            f"could not spawn {self._proc.args!r}: no controlling terminal "
            f"within {timeout:.1f}s"
        )

    def read(self) -> bytes:
        try:
            return os.read(self._master, 65536)
        except OSError:
            return b""  # EIO once every slave fd is gone == EOF

    def write(self, data: bytes, writer: object = None) -> None:
        # Bytes go to the master as they are; there is nothing to decode and
        # so nothing to hold between calls. ``writer`` is accepted for the
        # one signature and ignored.
        os.write(self._master, data)

    def resize(self, cols: int, rows: int) -> None:
        import fcntl
        import signal
        import struct
        import termios

        fcntl.ioctl(self._master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        try:
            group = os.getpgid(self._proc.pid)
            # Never the daemon's own group: a child not (yet, or any longer)
            # leading its own -- or a reaped pid taken by another process
            # of ours -- would put the SIGWINCH on the daemon.
            if group != os.getpgrp():
                os.killpg(group, signal.SIGWINCH)
        except (OSError, ProcessLookupError):
            pass

    def isalive(self) -> bool:
        return self._proc.poll() is None

    def exit_code(self) -> Optional[int]:
        return self._proc.poll()

    def reap(self, timeout: float = REAP_TIMEOUT) -> Optional[int]:
        # EOF on the master comes when the child closes its end of the PTY,
        # which is a moment before the kernel has a status to collect: a bare
        # poll() here read None for a child that exited 3 (claunch-0j6gb.1),
        # and an unknown code cannot tell a failure from a kill. Wait the
        # moment, bounded, for a child that closed its terminal and lives on.
        try:
            return self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def terminate(self, force: bool = False) -> None:
        try:
            if force:
                self._proc.kill()
            else:
                self._proc.terminate()
        except OSError:
            pass

    def hangup(self) -> None:
        import signal

        try:
            self._proc.send_signal(signal.SIGHUP)
        except OSError:
            pass

    def close(self) -> None:
        # Idempotent on purpose: a child whose end the reader reported is
        # closed once by that callback and again when the shell that owned it
        # is restarted, and closing a remembered fd *number* twice can close
        # whatever the process opened in between (claunch-742jf.1).
        master, self._master = self._master, -1
        if master < 0:
            return
        try:
            os.close(master)
        except OSError:
            pass
