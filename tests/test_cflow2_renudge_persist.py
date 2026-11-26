"""claunch-trh9f.5: the cflow2 re-nudge records outlive a daemon restart, and
a ``standby`` task (a standing intake loop) is never re-nudged.

Before: ``_driver_nudged`` / ``_driver_nudge_done`` / ``_renudge_step`` lived
in memory, so every restart forgot which wait had already had its one nudge
and told the same wait again (24 h of run-moved nudges: nc 537M tokens).
A restart is simulated by building a second clock on the same store file.
"""

from __future__ import annotations

import json
import logging
import textwrap
import time
from types import SimpleNamespace

import pytest

from claude_launcher.cflow2 import executors, frontend, runtime
from claude_launcher.cflow2.frontend import FrontendError as CompileError
from claude_launcher.daemon import cflow2_clock

#: Wall-clock now: the store drops records older than its TTL against the
#: real clock when it is read, so a fixed epoch-1970 stamp would read as stale.
T0 = float(int(time.time()))

CHOOSE_RUN = """
    nodes:
      a: {prompt: A}
      b: {prompt: B}
    body:
      choose:
        prompt: pick
        options:
          go: {then: a}
          stay: {then: b}
"""

STANDBY_RUN = """
    nodes:
      listen: {prompt: wait for events, standby: true}
    body:
      - listen
"""


class Driver:
    def __init__(self, name, cwd, status="idle"):
        self.sdef = SimpleNamespace(name=name, cwd=cwd)
        self.exited = False
        self.delivered = []
        self._status = status

    def queue_delivery(self, text):
        self.delivered.append(text)
        return True

    def status(self, threshold=None):
        return self._status


class Manager:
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
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    executors.register(None)
    yield
    executors.register(None)


def _start(cwd, src, scope="own", now=T0):
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))
    return runtime.start(chart, cwd=str(cwd), scope=scope, caps={}, now=now)


def _clock(cwd, store=None, **kw):
    kw.setdefault("probe_runner", None)
    kw.setdefault("threaded", False)
    kw.setdefault("renudge_interval", 600.0)
    return cflow2_clock.Cflow2Clock(Manager(Driver("own", str(cwd))), poll=5,
                                    renudge_store=store, **kw)


def test_a_restart_does_not_retell_a_wait_that_had_its_nudge(tmp_path):
    store = tmp_path / "home" / cflow2_clock.RENUDGE_STORE
    _start(tmp_path, CHOOSE_RUN)
    first = _clock(tmp_path, store)
    assert first.scan(now=T0) == []
    assert len(first.scan(now=T0 + 601)) == 1          # the one nudge
    assert store.is_file()
    # the daemon restarts: a new clock reads the same file
    second = _clock(tmp_path, store)
    assert second.scan(now=T0 + 700) == []
    assert second.scan(now=T0 + 7200) == []            # still the same wait


def test_without_a_store_a_restart_retells_the_wait(tmp_path):
    """The control: the in-memory clock (no store) forgets and nudges again --
    the behaviour the store removes."""
    _start(tmp_path, CHOOSE_RUN)
    first = _clock(tmp_path)
    first.scan(now=T0)
    assert len(first.scan(now=T0 + 601)) == 1
    second = _clock(tmp_path)
    assert second.scan(now=T0 + 700) == []             # baseline again
    assert len(second.scan(now=T0 + 1301)) == 1        # and the same wait again


def test_a_restart_keeps_the_interval_already_counted(tmp_path):
    """The wait began before the restart: its interval counts from then, not
    from the new clock's first pass."""
    store = tmp_path / cflow2_clock.RENUDGE_STORE
    _start(tmp_path, CHOOSE_RUN)
    _clock(tmp_path, store).scan(now=T0)
    second = _clock(tmp_path, store)
    assert len(second.scan(now=T0 + 601)) == 1


@pytest.mark.parametrize("body", ["{not json", '{"v": 1, "slots": [1, 2]}',
                                  '{"v": 1, "slots": {"x": {"nudged": "no"}}}'])
def test_a_damaged_store_starts_empty_with_one_log_line(tmp_path, caplog, body):
    store = tmp_path / cflow2_clock.RENUDGE_STORE
    store.write_text(body, encoding="utf-8")
    _start(tmp_path, CHOOSE_RUN)
    with caplog.at_level(logging.WARNING, logger=cflow2_clock.log.name):
        clock = _clock(tmp_path, store)
    assert [r for r in caplog.records if "re-nudge records" in r.getMessage()]
    assert clock._driver_nudged == {} and clock._driver_nudge_done == {}
    # and the clock works on: baseline, then the one nudge, then a valid file
    assert clock.scan(now=T0) == []
    assert len(clock.scan(now=T0 + 601)) == 1
    assert json.loads(store.read_text(encoding="utf-8"))["v"] == 1


def test_an_ended_run_leaves_the_store_at_once(tmp_path):
    store = tmp_path / cflow2_clock.RENUDGE_STORE
    _start(tmp_path, CHOOSE_RUN)
    clock = _clock(tmp_path, store)
    clock.scan(now=T0)
    clock.scan(now=T0 + 601)
    assert json.loads(store.read_text(encoding="utf-8"))["slots"]
    runtime.abort("test", cwd=str(tmp_path), scope="own", now=T0 + 610)
    clock.scan(now=T0 + 620)
    assert json.loads(store.read_text(encoding="utf-8"))["slots"] == {}


def test_records_older_than_the_ttl_are_dropped_on_read(tmp_path):
    store = tmp_path / cflow2_clock.RENUDGE_STORE
    key = json.dumps([str(tmp_path / "gone"), "own"])
    store.write_text(json.dumps({"v": 1, "slots": {
        key: {"nudged": T0, "done": ["x@1"], "step": None}}}), encoding="utf-8")
    clock = _clock(tmp_path, None)
    clock.renudge_store = store
    clock._load_renudge(now=T0 + cflow2_clock.RENUDGE_STORE_TTL + 1)
    assert clock._driver_nudged == {}
    fresh = _clock(tmp_path, None)
    fresh.renudge_store = store
    fresh._load_renudge(now=T0 + 60)
    assert list(fresh._driver_nudged) == [(str(tmp_path / "gone"), "own")]


def test_a_standby_task_is_never_renudged(tmp_path):
    _start(tmp_path, STANDBY_RUN)
    clock = _clock(tmp_path)
    assert clock.scan(now=T0) == []
    assert clock.scan(now=T0 + 601) == []
    assert clock.scan(now=T0 + 7200) == []
    assert clock._driver_nudged == {}


def test_a_standby_task_still_counts_for_a_busy_resume_and_flow_status(tmp_path):
    _start(tmp_path, STANDBY_RUN)
    st = runtime.status(cwd=str(tmp_path), scope="own", tick=False)
    assert st["tasks"][0]["standby"] is True
    assert cflow2_clock._waits_on_driver(st) is True
    assert cflow2_clock._waits_on_driver(st, standby=False) is False


def test_standby_must_be_a_bool():
    with pytest.raises(CompileError, match="standby must be true or false"):
        frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent("""
            nodes:
              listen: {prompt: x, standby: "yes"}
            body:
              - listen
        """))


def test_the_coordinator_intake_task_is_standby():
    from importlib import resources

    src = (resources.files("claude_launcher") / "workflows" / "v2"
           / "improv-coordinator-v2.yaml").read_text(encoding="utf-8")
    chart = frontend.compile_text(src)
    standby = sorted(n.id for n in chart.nodes.values() if (n.props or {}).get("standby"))
    assert standby and all(i.split("/")[-1].split("#")[0] == "coordinate" for i in standby)


def test_an_idle_sessions_resume_does_not_count_a_standby_wait(tmp_path):
    """resume.gate: a busy session at a standby task is still resumed (its
    turn was cut off); an idle one is not (the run always waits there)."""
    from claude_launcher.daemon import resume

    _start(tmp_path, STANDBY_RUN)
    assert resume.gate(str(tmp_path), "own") is True
    assert resume.gate(str(tmp_path), "own", require_run=True) is False
    _start(tmp_path, CHOOSE_RUN, scope="other")
    assert resume.gate(str(tmp_path), "other", require_run=True) is True
