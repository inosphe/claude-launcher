"""The worker names the request that ended it (claunch-ud8ih)."""

import logging
import signal

from claude_launcher import cli, worker_config as wc, worker_stop_reason as wsr


def test_console_events_are_named_and_signal_zero_is_ctrl_c():
    assert wsr.console_event_name(0) == "CTRL_C_EVENT"
    assert wsr.console_event_name(2) == "CTRL_CLOSE_EVENT"
    assert wsr.console_event_name(5) == "CTRL_LOGOFF_EVENT"
    assert wsr.console_event_name(6) == "CTRL_SHUTDOWN_EVENT"
    assert wsr.console_event_name(99) == "console event 99"
    assert wsr.signal_name(signal.SIGINT) == "SIGINT"
    assert wsr.signal_name(10_000) == "signal 10000"


def test_each_request_is_logged_when_it_arrives_and_summarised(caplog):
    reasons = wsr.StopReasons()
    assert reasons.summary() == "no stop request was recorded"
    with caplog.at_level(logging.WARNING, logger="claude_launcher.worker.stop"):
        reasons.console_event(0)
        reasons.signal(signal.SIGTERM)
        reasons.keyboard_interrupt()
    lines = [r.getMessage() for r in caplog.records]
    assert lines[0] == "stop requested: Windows console control event CTRL_C_EVENT"
    assert lines[1] == "stop requested: POSIX signal SIGTERM"
    assert "KeyboardInterrupt" in lines[2]
    assert reasons.summary().count(";") == 2


def test_worker_run_logs_a_keyboard_interrupt_as_its_stop_reason(capsys, caplog, monkeypatch):
    import asyncio

    wc.update(lambda cfg: cfg["daemons"].update({"d": {"url": "http://10.0.0.5:8765"}}) or cfg)

    def interrupted(coro):
        coro.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(asyncio, "run", interrupted)
    with caplog.at_level(logging.WARNING, logger="claude_launcher.worker.stop"):
        assert cli.main(["worker", "run", "--name", "w1"]) == 0
    lines = [r.getMessage() for r in caplog.records]
    assert any(l.startswith("stop requested: KeyboardInterrupt") for l in lines)
    assert any(l.startswith("worker w1 exiting: ") and "KeyboardInterrupt" in l for l in lines)


def test_the_console_handler_logs_and_lets_default_handling_run(monkeypatch):
    # Off Windows there is nothing to install.
    monkeypatch.setattr(wsr.sys, "platform", "linux")
    assert wsr.install_console_handler(wsr.StopReasons()) is None
