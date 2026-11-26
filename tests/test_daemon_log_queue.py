"""The daemon logs through one queue: the loop thread never writes a file (claunch-0ephi.5)."""
from __future__ import annotations

import asyncio
import logging
import threading
import time

import pytest

from claude_launcher.daemon import __main__ as daemon_main

daemon_main._drain_abandoned_real = daemon_main._drain_abandoned

LOGGER = logging.getLogger("claunch.daemon.test_log_queue")


@pytest.fixture
def daemon_log(home, monkeypatch):
    """_setup_logging pointed at a tmp file; the root logger is put back after."""
    from claude_launcher.daemon import paths

    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    path = home / "daemon-test.log"
    monkeypatch.setattr(paths, "log_file", lambda: path)
    monkeypatch.setattr(paths, "daemon_dir", lambda: home)
    daemon_main._setup_logging(False)
    try:
        yield path
    finally:
        daemon_main._stop_logging()
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in saved[0]:
            root.addHandler(handler)
        root.setLevel(saved[1])


def _drain():
    queue_handler, _listener, _real = daemon_main._log_pipeline
    queue_handler.queue.join()


def _lines(path):
    return [line.split(" ", 4)[-1] for line in path.read_text().splitlines()]


def test_the_loop_thread_writes_no_file_and_levels_keep_their_order(loop_io_guard, daemon_log):
    async def serve():
        for i in range(30):
            LOGGER.info("info %d", i)
            if i % 10 == 9:
                LOGGER.warning("warn %d", i)
        LOGGER.error("boom", exc_info=ValueError("x"))
        await asyncio.sleep(0)

    with loop_io_guard("logging.FileHandler.emit", "logging.StreamHandler.emit",
                       allow_modules={"_pytest.logging"}):
        asyncio.run(serve())
    _drain()
    lines = _lines(daemon_log)
    expect = []
    for i in range(30):
        expect.append(f"info {i}")
        if i % 10 == 9:
            expect.append(f"warn {i}")
    assert lines[: len(expect)] == expect
    assert "boom" in lines[len(expect)]
    assert "ValueError: x" in daemon_log.read_text()


def test_without_the_queue_the_same_guard_catches_a_loop_write(loop_io_guard, tmp_path):
    """Control: a plain FileHandler on the loop thread trips the guard."""
    import _loop_io_guard

    logger = logging.getLogger("claunch.daemon.test_log_queue.control")
    handler = logging.FileHandler(tmp_path / "plain.log")
    logger.addHandler(handler)
    logger.propagate = False
    logger.setLevel(logging.INFO)
    try:
        async def serve():
            logger.info("x")

        with loop_io_guard("logging.FileHandler.emit"):
            with pytest.raises(_loop_io_guard.LoopIOError):
                asyncio.run(serve())
    finally:
        logger.removeHandler(handler)
        handler.close()


def test_a_warning_is_in_the_file_soon_after_the_call(daemon_log):
    LOGGER.warning("urgent")
    deadline = time.time() + 5
    while "urgent" not in daemon_log.read_text() and time.time() < deadline:
        time.sleep(0.01)
    assert "urgent" in daemon_log.read_text()


def test_stop_writes_everything_queued_and_later_records_go_direct(daemon_log):
    for i in range(500):
        LOGGER.info("queued %d", i)
    daemon_main._stop_logging()
    lines = _lines(daemon_log)
    assert [l for l in lines if l.startswith("queued")] == [f"queued {i}" for i in range(500)]
    LOGGER.warning("after stop")
    assert _lines(daemon_log)[-1] == "after stop"
    assert daemon_main._log_pipeline is None
    daemon_main._stop_logging()  # twice is fine


def _stuck_pipeline(home, monkeypatch, handler_factory):
    from claude_launcher.daemon import paths

    monkeypatch.setattr(paths, "log_file", lambda: home / "x.log")
    monkeypatch.setattr(paths, "daemon_dir", lambda: home)
    monkeypatch.setattr(logging, "FileHandler", lambda *a, **k: handler_factory())
    daemon_main._setup_logging(False)


@pytest.fixture
def restore_root():
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in saved[0]:
        root.addHandler(handler)
    root.setLevel(saved[1])


def test_a_listener_stuck_before_the_write_leaves_no_record_behind(home, monkeypatch, restore_root):
    """Past the grace the stopper writes the queued records itself, in order."""
    gate = threading.Event()
    written = []

    class Record(logging.Handler):
        def emit(self, record):
            written.append(record.getMessage())

    class Hold(logging.Filter):
        def filter(self, record):
            if record.getMessage() == "first":
                gate.wait(10)  # the listener thread is stuck before it reaches emit
            return True

    def factory():
        handler = Record()
        handler.addFilter(Hold())
        return handler

    try:
        _stuck_pipeline(home, monkeypatch, factory)
        LOGGER.info("first")
        time.sleep(0.2)
        for i in range(5):
            LOGGER.info("later %d", i)
        daemon_main._stop_logging(grace=0.2)
        # Only the stopper reads the queue now: the five land in order, once.
        assert written == [f"later {i}" for i in range(5)]
        assert not any(isinstance(h, logging.handlers.QueueHandler) for h in logging.getLogger().handlers)
    finally:
        gate.set()


def test_a_listener_stuck_in_the_write_does_not_hang_the_exit(home, monkeypatch, restore_root, capsys):
    gate = threading.Event()

    class Stuck(logging.Handler):
        def emit(self, record):
            gate.wait(10)

    try:
        _stuck_pipeline(home, monkeypatch, Stuck)
        LOGGER.info("first")
        time.sleep(0.2)
        LOGGER.info("second")
        started = time.monotonic()
        monkeypatch.setattr(daemon_main, "_drain_abandoned",
                            lambda q, real: daemon_main.__dict__["_drain_abandoned_real"](q, real, 0.2))
        daemon_main._stop_logging(grace=0.2)
        assert time.monotonic() - started < 3
        assert "dropped" in capsys.readouterr().err
    finally:
        gate.set()
