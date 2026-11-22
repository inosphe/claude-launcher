"""claunch-2ybw3.15: a time move applied outside the clock still tells the driver.

Observed 2026-11-23 19:45:23Z (s7073-t): another session's ``claunch cflow2
status -t s7073-t`` fired a due timeout (runtime.status(tick=True) ->
_tick_time), the run entered an agent task, and the clock's next wait_tick
found nothing left to move (``ticked`` 0) -- so no moved notice went out and
the driver stayed idle. The run now records such moves (``unseen_moves``) and
the clock announces them once.
"""

from __future__ import annotations

import argparse
import textwrap
from types import SimpleNamespace

import pytest

from claude_launcher import cli_cflow2
from claude_launcher.cflow2 import executors, frontend, mcp, runtime
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import cflow2_clock

T0 = 1_000_000.0

# A timed wait, then the driver's task.
WAIT_RUN = """
    nodes:
      a: {prompt: A}
    body:
      seq:
        - wait: {seconds: 60}
        - a
"""

# Two timed waits back to back, then the driver's task: the first can be fired
# by somebody else and the second by the clock in the same pass.
TWO_WAITS_RUN = """
    nodes:
      a: {prompt: A}
    body:
      seq:
        - wait: {seconds: 60}
        - wait: {seconds: 5}
        - a
"""


class FakeSession:
    def __init__(self, name, cwd):
        self.sdef = SimpleNamespace(name=name, cwd=cwd)
        self.exited = False
        self.delivered = []

    def queue_delivery(self, text):
        self.delivered.append(text)
        return True

    def status(self, threshold=None):
        return "idle"


class FakeManager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def list(self):
        return list(self.sessions.values())

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]


@pytest.fixture(autouse=True)
def _no_dispatcher(monkeypatch):
    executors.register(None)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    yield
    executors.register(None)


def _start(cwd, src=WAIT_RUN):
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))
    return runtime.start(chart, cwd=str(cwd), scope="own", caps={}, now=T0, driver="own")


def _clock(tmp_path):
    return cflow2_clock.Cflow2Clock(FakeManager(FakeSession("own", str(tmp_path))), poll=5,
                                    probe_runner=None, threaded=False, heartbeat=False,
                                    renudge_interval=600.0)


def _state(tmp_path):
    return RunStore(str(tmp_path), "own").load_state()


def _labels(tmp_path):
    st = runtime.status(cwd=str(tmp_path), scope="own", tick=False)
    return [t["label"] for t in st["tasks"]]


def _moved(notices):
    return [n for n in notices if cflow2_clock.WHY_CLOCK in n[2]]


def test_another_sessions_status_firing_a_timeout_is_announced_once(tmp_path):
    """The s7073-t case: a CLI status from another session fires the wait."""
    _start(tmp_path)
    clock = _clock(tmp_path)
    assert clock.scan(now=T0 + 1) == []
    with runtime.acting_as("s7388"):          # not the driver
        runtime.status(cwd=str(tmp_path), scope="own", now=T0 + 61)
    assert _labels(tmp_path) == ["a"]           # the run moved ...
    assert _state(tmp_path)[runtime.UNSEEN_MOVES]["count"] == 1
    notices = clock.scan(now=T0 + 62)           # ... and the clock tells the driver
    assert len(notices) == 1
    cwd, name, text = notices[0]
    assert name == "own" and "waiting on you: a" in text
    assert runtime.UNSEEN_MOVES not in _state(tmp_path)
    assert clock.scan(now=T0 + 63) == []        # told once


def test_the_drivers_own_call_firing_it_sends_no_extra_notice(tmp_path):
    _start(tmp_path)
    clock = _clock(tmp_path)
    assert clock.scan(now=T0 + 1) == []
    with runtime.acting_as("own"):              # the driver itself
        runtime.status(cwd=str(tmp_path), scope="own", now=T0 + 61)
    assert _labels(tmp_path) == ["a"]
    assert runtime.UNSEEN_MOVES not in _state(tmp_path)
    assert _moved(clock.scan(now=T0 + 62)) == []


def test_a_parents_mutation_firing_it_is_announced(tmp_path):
    """Every flow_* call ticks time first (_mutate): a parent's flow_select on
    the child's scope is one."""
    _start(tmp_path)
    clock = _clock(tmp_path)
    assert clock.scan(now=T0 + 1) == []
    with runtime.acting_as("parent"):
        runtime._mutate(str(tmp_path), "own", T0 + 61, lambda r: None)
    assert _labels(tmp_path) == ["a"]
    notices = clock.scan(now=T0 + 62)
    assert len(notices) == 1 and "waiting on you: a" in notices[0][2]


def test_the_drivers_call_clears_what_others_left_owed(tmp_path):
    _start(tmp_path)
    with runtime.acting_as("s7388"):
        runtime.status(cwd=str(tmp_path), scope="own", now=T0 + 61)
    assert runtime.UNSEEN_MOVES in _state(tmp_path)
    with runtime.acting_as("own"):
        runtime.wait_tick(T0 + 62, cwd=str(tmp_path), scope="own")   # flow_status
    assert runtime.UNSEEN_MOVES not in _state(tmp_path)
    assert _moved(_clock(tmp_path).scan(now=T0 + 63)) == []


def test_another_sessions_flow_status_firing_it_is_announced(tmp_path):
    """flow_status on a scope whose driver is another session runs wait_tick
    with that session acting: its moves are recorded (the clock's are not)."""
    _start(tmp_path)
    clock = _clock(tmp_path)
    assert clock.scan(now=T0 + 1) == []
    with runtime.acting_as("other"):
        assert runtime.wait_tick(T0 + 61, cwd=str(tmp_path), scope="own")["ticked"] == 1
    notices = clock.scan(now=T0 + 62)
    assert len(notices) == 1 and "waiting on you: a" in notices[0][2]


def test_a_clock_tick_firing_it_is_announced_exactly_once(tmp_path):
    _start(tmp_path)
    clock = _clock(tmp_path)
    assert clock.scan(now=T0 + 1) == []
    notices = clock.scan(now=T0 + 61)
    assert len(notices) == 1 and "waiting on you: a" in notices[0][2]
    assert runtime.UNSEEN_MOVES not in _state(tmp_path)
    assert clock.scan(now=T0 + 62) == []


def test_an_unseen_move_and_a_tick_in_one_pass_send_one_notice(tmp_path):
    _start(tmp_path, TWO_WAITS_RUN)
    clock = _clock(tmp_path)
    assert clock.scan(now=T0 + 1) == []
    with runtime.acting_as("s7388"):            # fires the first wait
        runtime.status(cwd=str(tmp_path), scope="own", now=T0 + 61)
    assert _state(tmp_path)[runtime.UNSEEN_MOVES]["count"] == 1
    notices = clock.scan(now=T0 + 70)           # the clock fires the second
    assert len(notices) == 1 and "waiting on you: a" in notices[0][2]
    assert clock.scan(now=T0 + 71) == []


def test_the_unseen_notice_starts_the_renudge_interval(tmp_path):
    """Sent with told=True: the renudge baseline is that notice, so no second
    reminder follows it at once (the interval runs from it)."""
    _start(tmp_path)
    clock = _clock(tmp_path)
    assert clock.scan(now=T0 + 1) == []
    with runtime.acting_as("s7388"):
        runtime.status(cwd=str(tmp_path), scope="own", now=T0 + 61)
    assert len(clock.scan(now=T0 + 62)) == 1
    # keyed by the qualified slot (``own@<daemon>``)
    assert list(clock._driver_nudged.values()) == [T0 + 62]
    assert clock.scan(now=T0 + 62 + 599) == []


def test_calls_inside_the_daemon_are_not_the_drivers(tmp_path, monkeypatch):
    """The daemon never sets acting_as: its web API, gate registry and the
    clock's own asks.tick read as "not the driver", even when the daemon's
    environment carries the driver's CLAUNCH_SESSION (a restart a session's
    workflow started)."""
    monkeypatch.setenv("CLAUNCH_SESSION", "own")
    _start(tmp_path)
    runtime.status(cwd=str(tmp_path), scope="own", now=T0 + 61)   # no acting_as
    assert _state(tmp_path)[runtime.UNSEEN_MOVES]["count"] == 1


def test_a_finished_run_keeps_no_record(tmp_path):
    _start(tmp_path)
    with runtime.acting_as("s7388"):
        runtime.status(cwd=str(tmp_path), scope="own", now=T0 + 61)
    assert runtime.UNSEEN_MOVES in _state(tmp_path)
    with runtime.acting_as("own"):
        runtime.abort("done here", cwd=str(tmp_path), scope="own", now=T0 + 62)
    assert runtime.UNSEEN_MOVES not in _state(tmp_path)
    assert runtime.take_unseen_moves(cwd=str(tmp_path), scope="own") == 0


def test_a_finished_run_owes_nothing_even_with_a_stale_record(tmp_path):
    _start(tmp_path)
    with runtime.acting_as("s7388"):
        runtime.abort("gone", cwd=str(tmp_path), scope="own", now=T0 + 1)
    st = RunStore(str(tmp_path), "own")
    state = st.load_state()
    assert runtime.UNSEEN_MOVES not in state


def test_the_mcp_server_and_the_cli_act_as_their_session(monkeypatch):
    seen = []
    monkeypatch.setenv("CLAUNCH_SESSION", "own")
    monkeypatch.setattr(mcp, "_call", lambda name, args: seen.append(runtime._ACTOR.get()) or {})
    mcp.call_tool("flow_status", {})
    run = cli_cflow2._guarded(lambda args: seen.append(runtime._ACTOR.get()) or 0)
    assert run(argparse.Namespace()) == 0
    assert seen == ["own", "own"]
    assert runtime._ACTOR.get() == ""            # reset after each call
