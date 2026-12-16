"""claunch-tb1ux: a session that drives a cflow v2 run and comes back from a
restart -- the daemon's boot, a delayed restore, a person's respawn or
resume -- has its parent told once (``child-restarted``). A held session
woken for a notice is the same work continuing and is not reported.
"""

from __future__ import annotations

import asyncio
import textwrap
import time
from types import SimpleNamespace

import pytest

from claude_launcher.cflow2 import executors, frontend, runtime
from claude_launcher.daemon import child_restart

T0 = float(int(time.time()))

PROC = """
cflow: 2
name: probe
kind: procedure
params:
  issue: {type: str, required: true}
returns:
  ok: {}
nodes:
  look: {prompt: "look at ${params.issue}"}
body:
  - look
  - {return: ok, value: {}}
"""


class Sess:
    def __init__(self, name, cwd, parent="", exited=False, held_at=None):
        self.sdef = SimpleNamespace(name=name, cwd=cwd, parent=parent)
        self.exited = exited
        self.held_at = held_at
        self.delivered = []

    def queue_delivery(self, text):
        self.delivered.append(text)
        return True


class Manager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}
        self.woken = []

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]

    def wake_soon(self, name, *, by="", deliver=None):
        self.woken.append((name, by, deliver))


@pytest.fixture(autouse=True)
def _no_dispatcher(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    executors.register(None)
    child_restart._PENDING.clear()
    child_restart._GROUP_TIMER = None
    child_restart._GROUP_LOOP = None
    yield
    executors.register(None)
    child_restart._PENDING.clear()
    child_restart._GROUP_TIMER = None
    child_restart._GROUP_LOOP = None


def _start(cwd, src, scope="w1"):
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))
    return runtime.start(chart, cwd=str(cwd), scope=scope, caps={}, now=T0)


def _fleet(tmp_path, **parent_kw):
    child = Sess("w1", str(tmp_path), parent="boss")
    boss = Sess("boss", str(tmp_path), **parent_kw)
    return Manager(child, boss), child, boss


def test_a_respawned_child_with_a_run_tells_its_parent(tmp_path):
    _start(tmp_path, "nodes: {a: {prompt: A}}\nbody: a\n")
    mgr, child, boss = _fleet(tmp_path)
    assert child_restart.tell(mgr, "w1", child_restart.WHY_RESPAWN)
    (text,) = boss.delivered
    assert "event: child-restarted" in text
    assert "child: w1" in text and "why: respawn" in text and "wait: a" in text
    assert child.delivered == []


def test_the_notice_follows_an_open_call_to_the_task_that_waits(tmp_path):
    v2 = tmp_path / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "probe.yaml").write_text(PROC, encoding="utf-8")
    _start(tmp_path, "nodes:\n  scope: {prompt: S, calls: [probe]}\nbody: scope\n")
    called = runtime.call("probe", "scope", {"issue": "m-1.3"},
                          cwd=str(tmp_path), scope="w1", now=T0)
    mgr, _child, boss = _fleet(tmp_path)
    child_restart.tell(mgr, "w1", child_restart.WHY_DAEMON_RESTART)
    (text,) = boss.delivered
    assert f"called: {called['called']['scope']} (probe)" in text
    assert "wait: look" in text and "why: daemon_restart" in text


def test_no_run_or_no_parent_tells_nobody(tmp_path):
    mgr, _child, boss = _fleet(tmp_path)
    assert not child_restart.tell(mgr, "w1", child_restart.WHY_RESPAWN)   # no run
    _start(tmp_path, "nodes: {a: {prompt: A}}\nbody: a\n")
    orphan = Manager(Sess("w1", str(tmp_path)))
    assert not child_restart.tell(orphan, "w1", child_restart.WHY_RESPAWN)
    assert boss.delivered == []


def test_a_held_parent_is_woken_with_the_notice(tmp_path):
    _start(tmp_path, "nodes: {a: {prompt: A}}\nbody: a\n")
    mgr, _child, boss = _fleet(tmp_path, exited=True, held_at="2026-12-10T00:00:00+00:00")
    assert child_restart.tell(mgr, "w1", child_restart.WHY_RESPAWN)
    ((name, by, text),) = mgr.woken
    assert name == "boss" and "event: child-restarted" in text


@pytest.mark.parametrize("kind, told", [("respawn", True), ("resume", True),
                                        ("held", False), ("delayed", False), (None, False)])
def test_the_respawn_hook_reports_a_person_s_relaunch_only(tmp_path, kind, told):
    _start(tmp_path, "nodes: {a: {prompt: A}}\nbody: a\n")
    mgr, child, boss = _fleet(tmp_path)
    child.relaunch_kind = kind
    child_restart.respawn_hook(mgr)(child)
    assert len(boss.delivered) == (1 if told else 0)


def test_a_delayed_start_is_a_daemon_restart(tmp_path):
    _start(tmp_path, "nodes: {a: {prompt: A}}\nbody: a\n")
    mgr, child, boss = _fleet(tmp_path)
    child_restart.delayed_hook(mgr)(child)
    (text,) = boss.delivered
    assert "why: daemon_restart" in text


def test_announce_tells_each_restored_child_once(tmp_path):
    _start(tmp_path, "nodes: {a: {prompt: A}}\nbody: a\n")
    mgr, _child, boss = _fleet(tmp_path)
    sent = asyncio.run(child_restart.announce(
        mgr, ["w1", "w1", "boss", "gone"], child_restart.WHY_DAEMON_RESTART))
    assert sent == 1
    assert child_restart._flush(mgr) == 1 and len(boss.delivered) == 1


@pytest.mark.parametrize("old, kind", [
    (dict(paused_at=None, delayed_at=None, held_at=None), "respawn"),
    (dict(paused_at="t", delayed_at=None, held_at=None), "resume"),
    (dict(paused_at=None, delayed_at=None, held_at="t"), "held"),
    (dict(paused_at=None, delayed_at="t", held_at="t"), "delayed"),
])
def test_respawned_marks_the_kind_before_its_hooks(old, kind):
    from claude_launcher.daemon.manager import SessionManager

    seen = []
    mgr = SessionManager.__new__(SessionManager)
    mgr.events = SimpleNamespace(record=lambda *a, **k: None)
    mgr.respawn_hooks = [lambda s: seen.append(s.relaunch_kind)]
    relaunched = SimpleNamespace(sdef=SimpleNamespace(name="w1"))
    mgr._respawned(SimpleNamespace(**old), relaunched)
    assert seen == [kind]


# -- claunch-6l6v2: one notice per incarnation -------------------------------


def _announce(mgr, *names):
    """A boot's announce, then the settle window's flush (what the daemon's
    timer does after ``child_restart_group_window`` seconds)."""
    sent = asyncio.run(child_restart.announce(
        mgr, list(names), child_restart.WHY_DAEMON_RESTART))
    flushed = child_restart._flush(mgr)
    return sent or flushed


def _started(mgr, name, pid):
    """The delayed record ``name`` started: a new running session object."""
    old = mgr.sessions[name]
    new = Sess(name, old.sdef.cwd, parent=old.sdef.parent)
    new.pid = pid
    mgr.sessions[name] = new
    return new


@pytest.mark.parametrize("announce_first", [True, False])
def test_announce_and_the_delayed_hook_tell_one_incarnation_once(tmp_path, announce_first):
    # The boot's announce read the session after the restore queue had
    # already started it (or before the hook ran): both paths see the same
    # running incarnation and the parent hears of it once.
    _start(tmp_path, "nodes: {a: {prompt: A}}\nbody: a\n")
    mgr, child, boss = _fleet(tmp_path)
    child.pid = 101
    if announce_first:
        assert _announce(mgr, "w1") == 1
        child_restart.delayed_hook(mgr)(child)
    else:
        child_restart.delayed_hook(mgr)(child)
        assert _announce(mgr, "w1") == 0
    assert len(boss.delivered) == 1


def test_a_respawn_after_the_restart_is_a_new_incarnation(tmp_path):
    _start(tmp_path, "nodes: {a: {prompt: A}}\nbody: a\n")
    mgr, child, boss = _fleet(tmp_path)
    child.pid = 101
    _announce(mgr, "w1")
    child_restart.delayed_hook(mgr)(child)
    assert len(boss.delivered) == 1
    again = _started(mgr, "w1", 202)
    again.relaunch_kind = "respawn"
    child_restart.respawn_hook(mgr)(again)
    assert len(boss.delivered) == 2 and "why: respawn" in boss.delivered[-1]
    child_restart.respawn_hook(mgr)(again)      # the same incarnation again
    assert len(boss.delivered) == 2


def test_a_delayed_record_is_told_exactly_once_when_it_starts(tmp_path):
    # The boot files a delayed record in its resume lists while it is still
    # a dead record: the announce skips it, and its start tells the parent.
    _start(tmp_path, "nodes: {a: {prompt: A}}\nbody: a\n")
    mgr, child, boss = _fleet(tmp_path)
    child.exited = True
    assert _announce(mgr, "w1") == 0
    assert boss.delivered == []
    started = _started(mgr, "w1", 303)
    child_restart.delayed_hook(mgr)(started)
    (text,) = boss.delivered
    assert "why: daemon_restart" in text and "wait: a" in text


def test_a_failed_delivery_leaves_the_incarnation_untold(tmp_path):
    _start(tmp_path, "nodes: {a: {prompt: A}}\nbody: a\n")
    mgr, child, boss = _fleet(tmp_path, exited=True)    # parent not running
    assert not child_restart.tell(mgr, "w1", child_restart.WHY_DAEMON_RESTART)
    mgr.sessions["boss"] = Sess("boss", str(tmp_path))
    assert child_restart.tell(mgr, "w1", child_restart.WHY_DAEMON_RESTART)
    assert len(mgr.sessions["boss"].delivered) == 1


def test_announce_logs_what_it_tells(tmp_path, caplog):
    _start(tmp_path, "nodes: {a: {prompt: A}}\nbody: a\n")
    mgr, _child, _boss = _fleet(tmp_path)
    with caplog.at_level("INFO", logger=child_restart.__name__):
        _announce(mgr, "w1")
    assert "child-restarted: 'w1' (daemon_restart) -> parent 'boss'" in caplog.text


@pytest.mark.parametrize("key, entry, shown", [
    ("waits", {"instance": "w@3", "node": "body.2.cut-wait", "kind": "until"}, "cut-wait"),
    ("waits", {"instance": "w@4", "node": "body.2", "label": "tests-wait"}, "tests-wait"),
    ("asks", {"instance": "landing-review-leader@9", "node": "body.5",
              "label": "landing-review-leader"}, "landing-review-leader"),
    ("asks", {"instance": "ask@7"}, "ask@7"),
])
def test_a_run_parked_on_a_wait_or_an_ask_names_it(tmp_path, monkeypatch, key, entry, shown):
    # A run on a wait node or an ask has no task; the notice named only
    # tasks and choices and printed 'wait: -' for it.
    payload = {"status": next(iter(runtime.LIVE_STATUSES)), "scope": "w1",
               "workflow": "t", "run": "r1", "tasks": [], "choices": [], key: [entry]}
    monkeypatch.setattr(child_restart.runtime, "status", lambda **_kw: payload)
    text = child_restart.compose("w1", str(tmp_path), child_restart.WHY_DAEMON_RESTART)
    assert f"wait: {shown}" in text
