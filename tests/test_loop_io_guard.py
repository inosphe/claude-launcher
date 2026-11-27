"""The loop-thread I/O guard (tests/_loop_io_guard.py) pins itself (claunch-0ephi.7).

Each test enters the block around code that runs on an asyncio loop thread, or
on a thread the loop does not own, and checks the guard's verdict.
"""
from __future__ import annotations

import asyncio
import builtins
import http.client
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import urllib.request

import pytest

from _loop_io_guard import DEFAULT_TARGETS, SUBPROCESS_TRANSPORT_MODULE, LoopIOError

MODULE = __name__
# A command that exits 0 on every platform; Windows has no ``true`` executable.
NOOP = [sys.executable, "-c", "pass"]
WINDOWS = sys.platform == "win32"
# The name the guard reports for an asyncio subprocess. On Windows the transport calls
# asyncio.windows_utils.Popen, a subclass of subprocess.Popen made when asyncio is imported,
# so the guard patches that module attribute separately (claunch-b7xml.1.1).
ASYNCIO_SPAWN_TARGET = "asyncio.windows_utils.Popen" if WINDOWS else "subprocess.Popen"


def run_on_loop(call):
    """Run ``call()`` on an asyncio loop thread and return its value."""

    async def main():
        return call()

    return asyncio.run(main())


class Sink:
    """A Python-level class used as an extension target."""

    def emit(self, msg):
        return msg


@pytest.fixture
def prepared(tmp_path):
    """Files and descriptors made before any block is entered."""
    data = tmp_path / "data.txt"
    data.write_text("x")
    other = tmp_path / "other.txt"
    other.write_text("y")
    db = tmp_path / "db.sqlite"
    sqlite3.connect(db).close()
    fd = os.open(data, os.O_RDONLY)
    yield {"data": data, "other": other, "db": db, "fd": fd, "dir": tmp_path}
    os.close(fd)


def loop_calls(p):
    """One loop-thread call per guarded target, by its dotted name."""
    data, other, db, fd = p["data"], p["other"], p["db"], p["fd"]
    return {
        "builtins.open": lambda: open(data, "w").close(),
        "pathlib.Path.open": lambda: data.open("r").close(),
        "pathlib.Path.read_text": lambda: data.read_text(),
        "pathlib.Path.write_text": lambda: data.write_text("z"),
        "subprocess.run": lambda: subprocess.run(NOOP, check=True),
        "subprocess.Popen": lambda: subprocess.Popen(NOOP),
        "sqlite3.connect": lambda: sqlite3.connect(db).close(),
        "os.replace": lambda: os.replace(other, p["dir"] / "moved.txt"),
        "os.rename": lambda: os.rename(other, p["dir"] / "renamed.txt"),
        "os.fsync": lambda: os.fsync(fd),
        "urllib.request.urlopen": lambda: urllib.request.urlopen("http://127.0.0.1:9/"),
        "http.client.HTTPConnection.request":
            lambda: http.client.HTTPConnection("127.0.0.1", 9).request("GET", "/"),
    }


DEFAULT_NAMES = [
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
]


def test_the_default_targets_are_the_pinned_names_plus_the_platform_spawn():
    # asyncio.windows_utils.Popen is guarded on Windows only: the module does not exist elsewhere.
    expected = DEFAULT_NAMES + (["asyncio.windows_utils.Popen"] if WINDOWS else [])
    assert list(DEFAULT_TARGETS) == expected


def test_the_subprocess_transport_module_is_the_one_for_this_platform():
    assert SUBPROCESS_TRANSPORT_MODULE == ("asyncio.windows_events" if WINDOWS else "asyncio.unix_events")


@pytest.mark.parametrize("name", DEFAULT_NAMES)
def test_a_default_target_raises_on_the_loop_thread(loop_io_guard, prepared, name):
    call = loop_calls(prepared)[name]
    with loop_io_guard():
        with pytest.raises(LoopIOError, match=name.replace(".", r"\.")):
            run_on_loop(call)


def test_to_thread_passes(loop_io_guard, prepared):
    data = prepared["data"]

    async def main():
        return await asyncio.to_thread(data.read_text)

    with loop_io_guard():
        assert asyncio.run(main()) == "x"


def test_a_worker_thread_passes(loop_io_guard, prepared):
    data = prepared["data"]
    box = {}

    def work():
        box["text"] = data.read_text()

    with loop_io_guard():
        worker = threading.Thread(target=work)
        worker.start()
        worker.join()
    assert box == {"text": "x"}


def test_the_originals_are_back_after_the_block(loop_io_guard):
    before = {
        "open": builtins.open,
        "connect": sqlite3.connect,
        "run": subprocess.run,
        "fsync": os.fsync,
    }
    with pytest.raises(RuntimeError):
        with loop_io_guard():
            raise RuntimeError("the block fails")
    assert builtins.open is before["open"]
    assert sqlite3.connect is before["connect"]
    assert subprocess.run is before["run"]
    assert os.fsync is before["fsync"]


def test_an_allowed_module_passes_and_the_calls_it_makes_pass(loop_io_guard, prepared):
    data = prepared["data"]
    with loop_io_guard(allow_modules={MODULE}):
        # subprocess.run calls Popen from its own module; the allowed caller covers it.
        assert run_on_loop(lambda: data.read_text()) == "x"
        run_on_loop(lambda: subprocess.run(NOOP, check=True))


def test_an_extension_target_is_caught(loop_io_guard):
    sink = Sink()
    with loop_io_guard(f"{MODULE}.Sink.emit"):
        assert sink.emit("off the loop") == "off the loop"
        with pytest.raises(LoopIOError, match=r"Sink\.emit"):
            run_on_loop(lambda: sink.emit("on the loop"))


def test_a_logging_handler_emit_is_caught(loop_io_guard, prepared):
    # The shape .5 needs: FileHandler opens its file once, so the guard sits on emit.
    handler = logging.FileHandler(prepared["dir"] / "log.txt")
    record = logging.makeLogRecord({"msg": "hello", "levelno": logging.INFO})
    try:
        with loop_io_guard("logging.FileHandler.emit"):
            with pytest.raises(LoopIOError, match="logging.FileHandler.emit"):
                run_on_loop(lambda: handler.emit(record))
    finally:
        handler.close()


def test_a_connection_opened_in_the_block_is_checked(loop_io_guard, prepared):
    db = prepared["db"]
    with loop_io_guard("sqlite3.Connection.execute"):
        conn = sqlite3.connect(db)  # opened off the loop, inside the block
        try:
            assert conn.execute("select 1").fetchone() == (1,)
            with pytest.raises(LoopIOError, match="sqlite3.Connection.execute"):
                run_on_loop(lambda: conn.execute("select 1"))
        finally:
            conn.close()


def test_an_asyncio_subprocess_on_the_loop_is_reported(loop_io_guard):
    # create_subprocess_exec starts the child on the loop thread: Popen called from
    # asyncio.unix_events on POSIX, asyncio.windows_utils.Popen from asyncio.windows_events on Windows.
    async def spawn():
        proc = await asyncio.create_subprocess_exec(*NOOP)
        await proc.wait()

    with loop_io_guard():
        with pytest.raises(LoopIOError, match=ASYNCIO_SPAWN_TARGET.replace(".", r"\.")) as info:
            asyncio.run(spawn())
    assert f"called from {SUBPROCESS_TRANSPORT_MODULE}" in str(info.value)


def test_an_asyncio_subprocess_passes_when_its_module_is_allowed(loop_io_guard):
    async def spawn():
        proc = await asyncio.create_subprocess_exec(*NOOP)
        return await proc.wait()

    with loop_io_guard(allow_modules={SUBPROCESS_TRANSPORT_MODULE}):
        assert asyncio.run(spawn()) == 0


@pytest.mark.skipif(not WINDOWS, reason="asyncio.windows_utils exists on Windows only")
def test_the_asyncio_popen_is_back_after_the_block(loop_io_guard):
    from asyncio import windows_utils

    before = windows_utils.Popen
    with loop_io_guard():
        assert windows_utils.Popen is not before
    assert windows_utils.Popen is before


def test_fsync_stays_guarded_after_the_no_disk_sync_no_op(loop_io_guard, prepared):
    # disk_sync_off has already made os.fsync a no-op for this test.
    fd = prepared["fd"]
    assert os.fsync(-1) is None  # the no-op: a real fsync of -1 would raise EBADF
    with loop_io_guard():
        assert os.fsync(-1) is None  # off the loop: still the no-op
        with pytest.raises(LoopIOError, match=r"os\.fsync"):
            run_on_loop(lambda: os.fsync(fd))
