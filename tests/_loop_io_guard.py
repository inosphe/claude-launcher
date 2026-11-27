"""Fail a test when the event loop thread does synchronous I/O.

The daemon serves every request on one asyncio loop. A synchronous call on that
thread (a disk read, a subprocess, a SQLite statement, an HTTP request) stops
every other request until it returns. This module lets a test state, for one
path, "nothing on the loop thread may reach the disk, a subprocess, SQLite or
the network", and makes the test fail when a call does.

Detection is at call time: a call is on the loop thread when
``asyncio._get_running_loop()`` returns a loop. A call made inside
``asyncio.to_thread`` or a worker thread sees no running loop and passes. A call
from a module named in ``allow_modules`` passes too, and so does everything that
call makes (test infrastructure such as aiohttp or logging may do I/O on the
loop legitimately).

What is guarded by default (``DEFAULT_TARGETS``): ``builtins.open``,
``pathlib.Path.open``, ``pathlib.Path.read_text``, ``pathlib.Path.write_text``,
``subprocess.run``, ``subprocess.Popen``, ``sqlite3.connect``, ``os.replace``,
``os.rename``, ``os.fsync``, ``urllib.request.urlopen`` and
``http.client.HTTPConnection.request``, plus ``asyncio.windows_utils.Popen`` on
Windows only. A caller adds more with ``forbid_loop_io("module.Class.method")`` or
``forbid_loop_io("module.func")``.

``asyncio.create_subprocess_exec`` is reported as well, on both platforms. The
loop's subprocess transport starts the child on the loop thread, and the fork and
exec (``CreateProcess`` on Windows) block the loop until the child has started.
On POSIX the transport (module ``asyncio.unix_events``) calls
``subprocess.Popen``. On Windows the transport (module ``asyncio.windows_events``)
calls ``asyncio.windows_utils.Popen``, a subclass of ``subprocess.Popen`` made
when asyncio is imported: replacing ``subprocess.Popen`` never reaches it, but the
transport looks the name up in ``asyncio.windows_utils`` at call time, so that
module attribute is guarded too. A caller that needs a subprocess on the loop
passes ``allow_modules={SUBPROCESS_TRANSPORT_MODULE}`` (the module above for the
running platform) or moves the call to ``asyncio.to_thread``. ``io.open`` is the
same object as ``builtins.open`` but is not patched; pass ``"io.open"`` when a path
reaches it.

Limits:

* Only calls made while the block is active are checked. A connection or a
  file stream opened before the block is not guarded: ``sqlite3.Connection``
  and the C file types cannot have their methods replaced. The way to guard
  such a path is to pass the path's own entry function to ``forbid_loop_io``.
  For SQLite the entry is the writer function, for logging it is
  ``logging.FileHandler.emit``. ``sqlite3.Connection.<method>`` is the one C
  method that can be guarded: a connection opened inside the block is an
  instance of a subclass that checks the method.
* The check is on the loop thread. A call from a worker thread is not reported
  even when the worker was started by the loop.
* ``os.fsync`` may already be a no-op (``tests/_no_disk_sync.py``). The guard
  wraps whatever ``os.fsync`` is at the moment the block is entered, so a loop
  thread call still raises. Enter the block after the autouse fixtures have run
  (the test body is always after them).

Usage::

    def test_the_loop_does_no_disk_io(loop_io_guard, tmp_path):
        async def handler():
            return await asyncio.to_thread(write_the_file, tmp_path / "x")

        with loop_io_guard(allow_modules={"tests.some_fixture_module"}):
            asyncio.run(handler())  # passes: the write runs in a worker thread

        with loop_io_guard():
            with pytest.raises(LoopIOError):
                asyncio.run(sync_handler())  # open() on the loop thread

    def test_a_writer_is_guarded(loop_io_guard, tmp_path):
        from mypkg.records import write_record
        with loop_io_guard("mypkg.records.write_record"):
            with pytest.raises(LoopIOError):
                asyncio.run(call_write_record_on_loop())
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import importlib
import sqlite3
import sys
from typing import Callable, Iterable, Iterator, List, Tuple

__all__ = ["DEFAULT_TARGETS", "LoopIOError", "SUBPROCESS_TRANSPORT_MODULE", "forbid_loop_io"]

#: The module whose asyncio subprocess transport starts a child on the loop thread
#: (the ``__name__`` of the calling frame, for ``allow_modules``).
SUBPROCESS_TRANSPORT_MODULE = "asyncio.windows_events" if sys.platform == "win32" else "asyncio.unix_events"

#: The dotted names guarded in every block, in the order they are applied.
DEFAULT_TARGETS: Tuple[str, ...] = (
    "builtins.open",
    "pathlib.Path.open",
    "pathlib.Path.read_text",
    "pathlib.Path.write_text",
    "subprocess.run",
    "subprocess.Popen",
    "sqlite3.connect",
    "os.replace",
    "os.rename",
    "os.fsync",
    "urllib.request.urlopen",
    "http.client.HTTPConnection.request",
)
if sys.platform == "win32":
    # asyncio.windows_events._WindowsSubprocessTransport._start calls windows_utils.Popen, a
    # subclass of subprocess.Popen, so the subprocess.Popen entry above never sees it.
    DEFAULT_TARGETS += ("asyncio.windows_utils.Popen",)

# True while an allowed loop-thread call runs: the calls it makes are inside it
# and are not checked again (subprocess.run calls Popen, for one).
_BYPASS: contextvars.ContextVar[bool] = contextvars.ContextVar("loop_io_bypass", default=False)


class LoopIOError(RuntimeError):
    """A synchronous I/O call was made on the event loop thread."""


def _run_checked(label: str, allow: frozenset, call: Callable[[], object], caller_depth: int):
    """Run ``call`` unless it is a synchronous call on the loop thread.

    ``caller_depth`` is the frame depth of the code that made the guarded call,
    counted from this function's caller.
    """
    if _BYPASS.get() or asyncio._get_running_loop() is None:
        return call()
    caller = sys._getframe(caller_depth + 1).f_globals.get("__name__", "?")
    if caller not in allow:
        raise LoopIOError(f"{label} on the event loop thread (called from {caller})")
    token = _BYPASS.set(True)
    try:
        return call()
    finally:
        _BYPASS.reset(token)


def _guard(label: str, original: Callable, allow: frozenset) -> Callable:
    @functools.wraps(original)
    def guarded(*args, **kwargs):
        return _run_checked(label, allow, lambda: original(*args, **kwargs), 1)

    return guarded


def _resolve(dotted: str) -> Tuple[object, str]:
    """``(owner, attribute)`` for a dotted name; the owner is the longest importable prefix."""
    parts = dotted.split(".")
    for i in range(len(parts) - 1, 0, -1):
        try:
            owner = importlib.import_module(".".join(parts[:i]))
        except ImportError:
            continue
        for part in parts[i:-1]:
            owner = getattr(owner, part)
        return owner, parts[-1]
    raise LookupError(f"cannot resolve {dotted!r}")


def _connection_subclass(base: type, methods: Iterable[str], allow: frozenset) -> type:
    """A subclass of ``base`` whose named methods check the loop thread first."""
    namespace = {}
    for name in methods:
        parent_method = getattr(base, name)

        def make(parent_method=parent_method, name=name):
            def method(self, *args, **kwargs):
                return _run_checked(
                    f"sqlite3.Connection.{name}", allow,
                    lambda: parent_method(self, *args, **kwargs), 1,
                )
            method.__name__ = name
            return method

        namespace[name] = make()
    return type(f"LoopGuard{base.__name__}", (base,), namespace)


@contextlib.contextmanager
def forbid_loop_io(*targets: str, allow_modules: Iterable[str] = ()) -> Iterator[None]:
    """Guard ``DEFAULT_TARGETS`` and ``targets`` for the duration of the block.

    ``targets`` are dotted names (``"package.module.Class.method"``). A
    ``sqlite3.Connection.<method>`` name guards that method on connections the
    block opens. Every patch is undone when the block exits, in reverse order.
    ``allow_modules`` lists calling modules (``frame.f_globals["__name__"]``)
    whose loop-thread calls pass.
    """
    allow = frozenset(allow_modules)
    undo: List[Tuple[object, str, object]] = []
    conn_methods: List[str] = []
    try:
        for dotted in (*DEFAULT_TARGETS, *targets):
            if dotted.startswith("sqlite3.Connection."):
                conn_methods.append(dotted.rsplit(".", 1)[1])
                continue
            owner, attr = _resolve(dotted)
            original = getattr(owner, attr)
            try:
                setattr(owner, attr, _guard(dotted, original, allow))
            except (TypeError, AttributeError) as exc:
                raise TypeError(
                    f"{dotted} cannot be guarded (a C type or a read-only attribute); "
                    f"pass the Python function that performs the call instead"
                ) from exc
            undo.append((owner, attr, original))
        if conn_methods:
            _install_connection_guard(conn_methods, allow, undo)
        yield
    finally:
        for owner, attr, original in reversed(undo):
            setattr(owner, attr, original)


def _install_connection_guard(methods: List[str], allow: frozenset, undo: list) -> None:
    """Wrap the guarded ``sqlite3.connect`` so connections it opens check ``methods``.

    ``undo`` already holds the original ``sqlite3.connect``; the guarded one is
    appended after it, so the reverse restore puts the original back last.
    """
    guarded_connect = sqlite3.connect

    def connect(*args, **kwargs):
        if len(args) > 5:  # factory given positionally: keep the call as the caller wrote it
            return guarded_connect(*args, **kwargs)
        base = kwargs.get("factory") or sqlite3.Connection
        if isinstance(base, type) and issubclass(base, sqlite3.Connection):
            kwargs["factory"] = _connection_subclass(base, methods, allow)
        return guarded_connect(*args, **kwargs)

    undo.append((sqlite3, "connect", guarded_connect))
    sqlite3.connect = connect
