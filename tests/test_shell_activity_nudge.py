"""Automatic nudges from a session shell's activity (claunch-2v5cp).

* the schedule (daemon/shell_nudge.py): the first event sends at once, events
  inside the cooldown are held and go out as one nudge when it ends, and that
  nudge opens the next cooldown;
* the shell (daemon/clipty.py SessionShell): typed input and the child's
  output both count, output before a child's first input does not;
* the registry (daemon/session_shells.py) hands the block to the session's
  terminal through ``queue_delivery`` and honours the config switch.
"""

from __future__ import annotations

import asyncio
import sys
import time
from types import SimpleNamespace

from claude_launcher import store
from claude_launcher.daemon import clipty, session_shells, shell_nudge

REPL = [sys.executable, "-i", "-u", "-q"]


class Clock:
    def __init__(self):
        self.now = 100.0
        self.timers = []  # [due, callback, cancelled-flag holder]

    def __call__(self):
        return self.now

    def call_later(self, delay, cb):
        handle = SimpleNamespace(due=self.now + delay, cb=cb, cancelled=False)
        handle.cancel = lambda h=handle: setattr(h, "cancelled", True)
        self.timers.append(handle)
        return handle

    def advance(self, seconds):
        self.now += seconds
        for h in list(self.timers):
            if not h.cancelled and h.due <= self.now:
                self.timers.remove(h)
                h.cb()


def make(cooldown=15.0, result=True):
    clock = Clock()
    sent = []

    def send(counts):
        sent.append(counts)
        return result

    n = shell_nudge.ActivityNudger(send, cooldown=cooldown, clock=clock,
                                   call_later=clock.call_later)
    return n, clock, sent


def test_the_first_event_sends_at_once_and_opens_a_cooldown():
    n, clock, sent = make()
    n.event("output")
    assert sent == [{"input": 0, "output": 1}]
    clock.advance(5)
    n.event("input")
    assert len(sent) == 1 and n.pending


def test_events_inside_the_cooldown_are_held_and_sent_once_when_it_ends():
    n, clock, sent = make()
    n.event("input")
    for _ in range(3):
        clock.advance(2)
        n.event("output")
    n.event("input")
    assert n.held == {"input": 1, "output": 3}
    clock.advance(15 - 6 - 0.01)
    assert len(sent) == 1
    clock.advance(0.02)
    assert sent[1] == {"input": 1, "output": 3}
    assert n.held == {"input": 0, "output": 0} and not n.pending
    # The held send opened the next cooldown: a new event is held again.
    clock.advance(1)
    n.event("output")
    assert len(sent) == 2 and n.pending
    clock.advance(15)
    assert sent[2] == {"input": 0, "output": 1}


def test_an_event_after_the_cooldown_sends_at_once():
    n, clock, sent = make()
    n.event("input")
    clock.advance(15)
    n.event("output")
    assert sent == [{"input": 1, "output": 0}, {"input": 0, "output": 1}]
    assert not n.pending


def test_a_send_that_said_nothing_opens_no_cooldown():
    n, clock, sent = make(result=False)
    n.event("output")
    clock.advance(1)
    n.event("output")
    assert len(sent) == 2 and not n.pending


def test_close_drops_the_held_events():
    n, clock, sent = make()
    n.event("input")
    n.event("output")
    n.close()
    clock.advance(30)
    n.event("input")
    assert sent == [{"input": 1, "output": 0}]


def test_the_cooldown_is_read_at_each_send():
    value = {"c": 15.0}
    n, clock, sent = make(cooldown=lambda: value["c"])
    n.event("input")
    value["c"] = 3.0
    clock.advance(15)
    n.event("input")
    clock.advance(3)
    n.event("input")
    assert len(sent) == 3
    value["c"] = "bogus"
    assert n.cooldown() == shell_nudge.DEFAULT_COOLDOWN


def test_the_defaults_are_on_with_a_fifteen_second_cooldown():
    assert store.DAEMON_DEFAULTS["shell_activity_nudge"] is True
    assert store.DAEMON_DEFAULTS["shell_activity_nudge_cooldown"] == 15.0


# --------------------------------------------------------------------- #
# the shell and the registry
# --------------------------------------------------------------------- #
class Manager:
    def __init__(self, name):
        self.queued = []

        def queue_delivery(text, **_kw):
            self.queued.append(text)
            return True

        self.session = SimpleNamespace(
            sdef=SimpleNamespace(name=name, cwd=None), exited=False,
            queue_delivery=queue_delivery,
        )
        self.exit_hooks = []

    def get(self, name):
        return self.session


async def _until(pred, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition never held")


def test_the_shell_reports_input_and_output_but_not_its_start_up(tmp_path):
    async def go():
        shell = clipty.SessionShell(argv=REPL, cwd=str(tmp_path))
        seen = []
        shell.on_activity = seen.append
        await shell.start_once()
        await _until(lambda: ">>>" in shell.read_output(0)["text"])
        assert seen == []  # the prompt is start-up, not activity
        await shell.write_bytes(b"print('ab' + 'cd')\r")
        await _until(lambda: "abcd" in shell.read_output(0)["text"])
        assert seen[0] == "input"
        assert "output" in seen[1:]
        await shell.shutdown()

    asyncio.run(go())


def test_the_registry_queues_a_block_at_the_sessions_terminal(tmp_path):
    async def go():
        manager = Manager("s1")
        registry = session_shells.SessionShells(
            manager, factory=lambda name: clipty.SessionShell(argv=REPL, cwd=str(tmp_path))
        )
        shell = registry.get_or_create("s1")
        await shell.start_once()
        await _until(lambda: shell.total > 0)
        await shell.write_bytes(b"1+1\r")
        await _until(lambda: manager.queued)
        assert len(manager.queued) == 1  # the rest are held by the cooldown
        block = manager.queued[0]()
        assert block.startswith("[claunch nudge] shell activity (1 input")
        assert "shell_read with no offset" in block
        assert block.endswith("\n".join(clipty.SUGGEST_HINT))
        registry.drop("s1")
        assert registry.nudger("s1") is None
        await shell.shutdown()

    asyncio.run(go())


def test_output_the_session_already_read_sends_nothing(tmp_path):
    async def go():
        shell = clipty.SessionShell(argv=REPL, cwd=str(tmp_path))
        await shell.start_once()
        await _until(lambda: shell.total > 0)
        shell.read_from_last()
        assert shell.activity_nudge_text({"input": 0, "output": 2}) == ""
        assert shell.activity_nudge_text({"input": 1, "output": 0}).startswith("[claunch nudge]")
        await shell.shutdown()

    asyncio.run(go())


def test_the_switch_turns_it_off(tmp_path, monkeypatch):
    monkeypatch.setattr(session_shells, "_config_enabled", lambda: False)
    manager = Manager("s1")
    registry = session_shells.SessionShells(manager)
    shell = SimpleNamespace(activity_nudge_text=lambda counts: "[claunch nudge] x")
    assert registry._send_activity_nudge("s1", shell, {"input": 1, "output": 0}) is False  # noqa: SLF001
    assert manager.queued == []
