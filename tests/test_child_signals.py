"""claunch-0d6c2: parent-child signals -- one default implementation in
session_state, specialized by a workflow's ``to_parent`` / ``from_children``.

Covers the schema (cflow2 frontend/ir, update_definition), the declarations a
run reads from its snapshot (daemon/child_signals), the default threshold
(``session_stall_after`` with the declared ``stalled.after`` override), the
old ``cflow2_child_stall*`` keys (warned at boot, not read), ``notify_parent``
off (daemon config and spawn), suppression (labels and waiting nodes), the
one-line event delivered to a parent task, and the daemon-restart grouping
whose settle window never delays other signals.
"""

from __future__ import annotations

import asyncio
import textwrap
import time
from types import SimpleNamespace

import pytest

from claude_launcher import store
from claude_launcher.cflow2 import executors, frontend, ir, runtime
from claude_launcher.cflow2 import store as cstore
from claude_launcher.daemon import child_restart, child_signals
from claude_launcher.daemon import session_state as ss

T0 = 1_800_000_000.0

SIMPLE = """
cflow: 2
name: probe
{nodes}
body: a
"""

PARENT_RUN = """
cflow: 2
name: parent
from_children:
  signals: [stalled, error, gone, restarted]
  deliver: task
  task: woke
nodes:
  woke:
    prompt: wait for events
    standby: true
    returns: {ok: {event: str}}
  after: {prompt: A}
body: [woke, after]
"""


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    executors.register(None)
    ss._run_waits.clear()
    ss.forget_labels()
    yield
    executors.register(None)
    ss._run_waits.clear()
    ss.forget_labels()


def _compile(src: str) -> ir.Chart:
    return frontend.compile_text(textwrap.dedent(src))


def _start(cwd, src, scope="w1", inputs=None):
    chart = _compile(src)
    return runtime.start(chart, cwd=str(cwd), scope=scope, caps={}, now=T0,
                         inputs=inputs)


# --------------------------------------------------------------------------- #
# schema
# --------------------------------------------------------------------------- #
def test_to_parent_and_from_children_compile_into_the_chart():
    chart = _compile("""
        cflow: 2
        name: probe
        to_parent:
          signals: [stalled, error]
          stalled:
            after: 1200
            measure: run-wait
            deepest-call: true
            ignore-screen-only: true
            suppress:
              labels: [decision-wait, hold]
              nodes: [await-scope, report]
              on-waits: [assign]
        from_children:
          signals: [stalled, restarted]
          deliver: task
          task: woke
          group-restarts: true
        nodes: {a: {prompt: A}}
        body: a
    """)
    tp = chart.to_parent
    assert tp["signals"] == ["stalled", "error"]
    assert tp["stalled"]["after"] == 1200.0
    assert tp["stalled"]["suppress"] == {
        "labels": ["decision-wait", "hold"],
        "nodes": ["await-scope", "report"], "on_waits": ["assign"]}
    fc = chart.from_children
    assert fc == {"signals": ["stalled", "restarted"], "deliver": "task",
                  "task": "woke", "group_restarts": True}


def test_declaration_defaults_and_round_trip():
    chart = _compile("""
        cflow: 2
        name: probe
        to_parent: {signals: [stalled]}
        nodes: {a: {prompt: A}}
        body: a
    """)
    st = chart.to_parent["stalled"]
    assert st["after"] is None and st["measure"] == "run-wait"
    assert st["deepest_call"] is True and st["ignore_screen_only"] is True
    assert st["suppress"]["labels"] == ["decision-wait", "hold"]
    again = ir.Chart.from_json(chart.to_json())
    assert again.to_parent == chart.to_parent
    plain = _compile("cflow: 2\nname: p\nnodes: {a: {prompt: A}}\nbody: a")
    assert "to_parent" not in plain.to_dict() and "from_children" not in plain.to_dict()


@pytest.mark.parametrize("src, word", [
    ("to_parent: {signals: [bogus]}", "unknown signal"),
    ("to_parent: {bogus: 1}", "unknown key"),
    ("to_parent: {stalled: {after: -1}}", "stalled.after"),
    ("to_parent: {stalled: {measure: wall}}", "stalled.measure"),
    ("to_parent: {stalled: {deepest-call: yes}}", "true or false"),
    ("from_children: {deliver: task}", "names the task"),
    ("from_children: {deliver: web}", "deliver must be one of"),
    ("from_children: {deliver: terminal, task: woke}", "deliver: task only"),
    ("from_children: {group-restarts: 1}", "true or false"),
])
def test_bad_declarations_are_refused(src, word):
    with pytest.raises(frontend.FrontendError) as exc:
        _compile("cflow: 2\nname: probe\n" + src + "\nnodes: {a: {prompt: A}}\nbody: a")
    assert word in str(exc.value)


def test_an_included_document_may_not_declare_parent_signals(tmp_path):
    v2 = tmp_path / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "base.yaml").write_text(
        "cflow: 2\nname: base\nto_parent: {signals: [stalled]}\n",
        encoding="utf-8")
    with pytest.raises(frontend.FrontendError) as exc:
        frontend.compile_text(
            "cflow: 2\nname: probe\ninclude: [base]\nnodes: {a: {prompt: A}}\nbody: a",
            source=str(v2 / "probe.yaml"),
            resolve_include=lambda n: v2 / f"{n}.yaml")
    assert "entry definition only" in str(exc.value)


def test_the_bundled_milestone_declarations():
    from claude_launcher.cflow2 import layers

    worker = layers.load("milestone-worker-v2", ".")
    assert set(worker.to_parent["signals"]) >= {"stalled", "error", "gone", "restarted",
                                                "result-ready", "window-reclaimed"}
    assert "awaiting-integrate" in worker.to_parent["stalled"]["suppress"]["labels"]
    assert worker.to_parent["stalled"]["after"] == 1200.0
    assert set(worker.to_parent["stalled"]["suppress"]["nodes"]) == {
        "await-scope", "scope", "report"}
    scope = layers.load("milestone-scope-v2", ".")
    assert scope.to_parent["stalled"]["after"] == 1200.0
    assert "hold" in scope.to_parent["stalled"]["suppress"]["labels"]
    assert scope.to_parent["stalled"]["suppress"]["nodes"] == []
    assert set(scope.to_parent["stalled"]["suppress"]["labels"]) == {
        "decision-wait", "hold", "awaiting-integrate"}
    sched = layers.load("milestone-scheduler-v2", ".")
    assert sched.from_children["deliver"] == "task"
    assert sched.from_children["task"] == "woke"
    assert sched.from_children["group_restarts"] is True
    assert "restarted" in sched.from_children["signals"]


def test_update_definition_replaces_the_declaration_a_live_run_reads(tmp_path):
    v2 = tmp_path / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    wf = v2 / "evolving.yaml"
    wf.write_text("cflow: 2\nname: evolving\nnodes: {a: {prompt: A}}\nbody: a\n",
                  encoding="utf-8")
    _start(tmp_path, "cflow: 2\nname: evolving\nnodes: {a: {prompt: A}}\nbody: a\n",
           scope="w1")
    assert child_signals.snapshot_decl(str(tmp_path), "w1")[:2] == ({}, {})
    # the definition changes its to_parent in the layers; an update carries it
    # into the live run's snapshot and the next read sees it
    wf.write_text(
        "cflow: 2\nname: evolving\n"
        "to_parent:\n  signals: [stalled]\n  stalled: {after: 60}\n"
        "nodes: {a: {prompt: A}}\nbody: a\n", encoding="utf-8")
    out = runtime.update_definition(cwd=str(tmp_path), scope="w1", now=T0 + 1)
    assert out["applied"] is True
    tp, _, _ = child_signals.snapshot_decl(str(tmp_path), "w1")
    assert tp["signals"] == ["stalled"] and tp["stalled"]["after"] == 60.0
    assert child_signals.sender_policy(child_signals.to_parent_of(str(tmp_path), "w1"))["after"] == 60.0


# --------------------------------------------------------------------------- #
# policies and reading the snapshot
# --------------------------------------------------------------------------- #
def test_defaults_and_declaration_policy():
    assert child_signals.sender_policy({})["signals"] == [
        "error", "gone", "stalled", "restarted"]
    assert child_signals.sender_policy({})["suppress"]["labels"] == [
        "decision-wait", "hold"]
    assert child_signals.receiver_policy({})["deliver"] == "terminal"
    # a child declaring [stalled] does not send error
    sender = {"signals": ["stalled"]}
    assert child_signals.allowed("stalled", sender, {})
    assert not child_signals.allowed("error", sender, {})
    # a parent declaring [restarted] hears only that
    receiver = {"signals": ["restarted"], "deliver": "task", "task": "woke"}
    assert child_signals.allowed("restarted", {}, receiver)
    assert not child_signals.allowed("stalled", {}, receiver)
    assert child_signals.receiver_policy(receiver)["task"] == "woke"


def test_issue_of_reads_a_called_runs_param_then_the_main_inputs(tmp_path):
    v2 = tmp_path / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "probe.yaml").write_text(
        "cflow: 2\nname: probe\nkind: procedure\n"
        "params: {issue: {type: str, required: true}}\nreturns: {ok: {}}\n"
        "nodes: {look: {prompt: L}}\nbody: [look, {return: ok, value: {}}]\n",
        encoding="utf-8")
    _start(tmp_path, """
        cflow: 2
        name: main
        inputs: {issue: {type: string}}
        nodes: {scope: {prompt: S, calls: [probe]}}
        body: scope
    """, inputs={"issue": "m-1.2"})
    called = runtime.call("probe", "scope", {"issue": "m-1.3"},
                          cwd=str(tmp_path), scope="w1", now=T0)
    assert child_signals.issue_of(str(tmp_path), "w1") == "m-1.2"
    assert child_signals.issue_of(str(tmp_path), called["called"]["scope"]) == "m-1.3"


# --------------------------------------------------------------------------- #
# session_state: one default implementation, declaration overrides
# --------------------------------------------------------------------------- #
class _Sess:
    def __init__(self, name, *, cwd="", parent="", quiet=0.0, busy=False,
                 failed=False, notify_parent=True):
        self.sdef = SimpleNamespace(name=name, cwd=cwd, parent=parent,
                                    notify_parent=notify_parent)
        self.exited = False
        self.failed_at = "2026-12-15T00:00:00Z" if failed else None
        self.held_at = None
        self._busy = busy
        self._quiet = quiet
        self.delivered = []

    def status(self):
        return "busy" if self._busy else "idle"

    def fault(self):
        return None

    def quiet_for(self):
        return self._quiet

    async def deliver(self, text):
        self.delivered.append(text)
        return True


class _Manager:
    def __init__(self, **sessions):
        self.sessions = sessions

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]

    def state_lists(self):
        names = list(self.sessions)
        return SimpleNamespace(names_for=lambda cats: names)


def _none_run(name, cwd):
    return {}


def _row(app, name, rw=None, **kw):
    if rw is not None:
        ss.set_run_wait(name, rw)
    return ss.summarize(app, name, run=_none_run, **kw)


def _rw(scope, names, idle_for, *, nodes=None, issue=""):
    return {"cwd": "", "scope": scope, "driver": scope, "wait": list(names),
            "wait_names": list(names), "wait_nodes": list(nodes or names),
            "since": 0.0, "idle_for": idle_for, "restarted": False, "issue": issue}


def test_a_run_wait_uses_the_one_threshold_and_ignores_screen_quiet(home):
    app = {"manager": _Manager(w1=_Sess("w1", parent="lead", quiet=5000.0))}
    assert _row(app, "w1", _rw("w1", ["build"], 899.0))["state"] == "working"
    row = _row(app, "w1", _rw("w1", ["build"], 901.0))
    assert row["state"] == "stalled"
    assert row["on"] == {"kind": "run", "id": "build", "scope": "w1"}
    assert "run wait build" in row["why"]


def test_a_declared_stalled_after_overrides_the_config(home, tmp_path):
    _start(tmp_path, """
        cflow: 2
        name: probe
        to_parent: {signals: [stalled], stalled: {after: 1200}}
        nodes: {build: {prompt: B}}
        body: build
    """)
    app = {"manager": _Manager(w1=_Sess("w1", cwd=str(tmp_path), parent="lead"))}
    assert _row(app, "w1", _rw("w1", ["build"], 1000.0))["state"] == "working"
    assert _row(app, "w1", _rw("w1", ["build"], 1300.0))["state"] == "stalled"


def test_a_declared_waiting_node_suppresses_stalled(home, tmp_path):
    _start(tmp_path, """
        cflow: 2
        name: probe
        to_parent:
          signals: [stalled]
          stalled: {suppress: {nodes: [await-scope, report]}}
        nodes:
          await-scope: {prompt: A}
          report: {prompt: R}
        body: [await-scope, report]
    """)
    app = {"manager": _Manager(w1=_Sess("w1", cwd=str(tmp_path), parent="lead"))}
    row = _row(app, "w1", _rw("w1", ["배정 대기"], 5000.0, nodes=["await-scope"]))
    assert row["state"] == "stalled" and row.get("suppressed") is True
    assert ss.transition({"state": "working"}, row) is None
    # a wait on another node is not suppressed
    row = _row(app, "w1", _rw("w1", ["design"], 5000.0, nodes=["design"]))
    assert row["state"] == "stalled" and not row.get("suppressed")
    assert ss.transition({"state": "working"}, row) == "stalled"


def test_a_milestone_worker_at_report_or_scope_is_not_told_stalled(home, tmp_path):
    from claude_launcher.cflow2 import layers

    chart = layers.load("milestone-worker-v2", str(tmp_path))
    runtime.start(chart, cwd=str(tmp_path), scope="w1", caps={}, now=T0, inputs={})
    app = {"manager": _Manager(w1=_Sess("w1", cwd=str(tmp_path), parent="lead",
                                        quiet=5000.0))}
    for node, label in (("await-scope", "배정 대기"), ("scope", "범위 런"),
                        ("report", "완료 보고와 병합 결과 대기")):
        row = _row(app, "w1", _rw("w1", [label], 5000.0, nodes=[node]))
        assert row["state"] == "stalled" and row.get("suppressed") is True, node
    row = _row(app, "w1", _rw("w1", ["build"], 5000.0, nodes=["build"]))
    assert row["state"] == "stalled" and not row.get("suppressed")


# (the real two-chart case: test_a_callee_at_build_is_told_while_main_waits_on_its_call)


def test_a_default_label_suppresses_stalled(home, monkeypatch):
    from claude_launcher import milestone

    labels = {"m-1.2": ["scope", milestone.LABEL_DECISION]}

    class Board:
        def __init__(self, cwd=None):
            self.cwd = cwd

        def show(self, issue):
            return {"id": issue, "labels": labels.get(issue, [])}

    monkeypatch.setattr(milestone, "CliBoard", Board)
    app = {"manager": _Manager(w1=_Sess("w1", cwd="/x", parent="lead"))}
    row = _row(app, "w1", _rw("w1", ["build"], 5000.0, issue="m-1.2"))
    assert row.get("suppressed") is True
    assert ss.transition({"state": "working"}, row) is None
    labels["m-1.2"] = ["scope"]
    ss.forget_labels()
    row = _row(app, "w1", _rw("w1", ["build"], 5000.0, issue="m-1.2"))
    assert not row.get("suppressed")
    assert ss.transition({"state": "working"}, row) == "stalled"


def test_signal_sets_come_from_both_declarations(home, tmp_path):
    _start(tmp_path, """
        cflow: 2
        name: child
        to_parent: {signals: [stalled]}
        nodes: {a: {prompt: A}}
        body: a
    """)
    w1 = _Sess("w1", cwd=str(tmp_path), parent="lead", busy=False)
    lead = _Sess("lead", cwd=str(tmp_path))
    app = {"manager": _Manager(lead=lead, w1=w1)}
    clock = ss.StateClock(app, summarize_fn=lambda a, n: ss.summarize(a, n, run=_none_run))
    assert clock.scan() == []
    w1.failed_at = "2026-12-15T00:00:00Z"
    assert clock.scan() == []          # the child declares [stalled] only
    w1.failed_at = None
    ss.set_run_wait("w1", _rw("w1", ["a"], 5000.0))
    due = clock.scan()
    assert [(d[0], d[1], d[2]) for d in due] == [("lead", "w1", "stalled")]


def test_notify_parent_off_at_spawn_and_in_the_daemon_config(home, monkeypatch):
    lead = _Sess("lead", busy=True)
    w1 = _Sess("w1", parent="lead", failed=True, notify_parent=False)
    app = {"manager": _Manager(lead=lead, w1=w1)}
    clock = ss.StateClock(app, summarize_fn=lambda a, n: ss.summarize(a, n, run=_none_run))
    assert clock.scan() == []
    # the daemon-wide switch
    w2 = _Sess("w2", parent="lead", failed=True)
    monkeypatch.setattr(store, "daemon_config", lambda: {"notify_parent": False})
    assert ss.notify_enabled(w2.sdef) is False
    app2 = {"manager": _Manager(lead=lead, w1=w1, w2=w2)}
    clock2 = ss.StateClock(app2, summarize_fn=lambda a, n: ss.summarize(a, n, run=_none_run))
    assert clock2.scan() == []


def test_legacy_stall_keys_warn_and_do_not_switch_notices_off(home, monkeypatch, caplog):
    monkeypatch.setattr(store, "daemon_config",
                        lambda: {"cflow2_child_stall": False,
                                 "cflow2_child_stall_after": 1200})
    with caplog.at_level("WARNING", logger=ss.__name__):
        found = ss.warn_legacy_stall_config()
    assert set(found) == {"cflow2_child_stall", "cflow2_child_stall_after"}
    assert "cflow2_child_stall" in caplog.text and "notify_parent" in caplog.text
    assert ss.notify_enabled(_Sess("w1").sdef) is True
    # the one threshold is session_stall_after, not the old key
    monkeypatch.setattr(store, "daemon_config",
                        lambda: {"cflow2_child_stall_after": 10, "session_stall_after": 900})
    assert ss._stall_after() == 900.0


def test_the_daemon_warns_about_legacy_keys_at_boot():
    import inspect

    from claude_launcher.daemon import __main__ as main

    assert "warn_legacy_stall_config()" in inspect.getsource(main)


def test_spawn_notify_parent_off_reaches_the_session_def(home):
    from claude_launcher import spawn
    from claude_launcher.daemon.harness import SessionDef

    assert SessionDef(name="w1", harness="claude", cwd=".").notify_parent is True
    off = SessionDef(name="w1", harness="claude", cwd=".", notify_parent=False)
    assert off.to_dict()["notify_parent"] is False
    assert SessionDef.from_dict(off.to_dict()).notify_parent is False
    assert "notify_parent" not in SessionDef(name="w2", harness="claude", cwd=".").to_dict()
    assert spawn._notify_parent({"notify_parent": "off"}) is False
    assert spawn._notify_parent({"notify_parent": "on"}) is True
    with pytest.raises(ValueError):
        spawn._notify_parent({"notify_parent": "maybe"})


# --------------------------------------------------------------------------- #
# delivery: one line to a task (from_children deliver: task)
# --------------------------------------------------------------------------- #
def test_deliver_task_ends_the_named_task_with_the_one_line(tmp_path):
    _start(tmp_path, PARENT_RUN, scope="boss")
    app = {"manager": _Manager(boss=_Sess("boss", cwd=str(tmp_path)),
                               w1=_Sess("w1", cwd=str(tmp_path), parent="boss"))}
    row = {"state": "error", "on": None, "why": "harness fault",
           "run_scope": "w1", "run_issue": "m-1.2"}
    decl = child_signals.from_children_of(str(tmp_path), "boss")
    clock = ss.StateClock(app, summarize_fn=lambda a, n: ss.summarize(a, n, run=_none_run))
    asyncio.run(clock._deliver("boss", "w1", "error", row, {"state": "working"}, str(tmp_path), decl))
    assert app["manager"].get("boss").delivered == []
    st = runtime.status(cwd=str(tmp_path), scope="boss", tick=False)
    event = st["result"]["woke"]["value"]["event"]
    assert event == "signal: error · issue: m-1.2 · child: w1 · on: -"
    notes = [e for e in runtime.journal(cwd=str(tmp_path), scope="boss")
             if e.get("event") == "children_signal"]
    assert notes and notes[-1]["line"] == event and notes[-1]["child"] == "w1"
    assert notes[-1]["signal"] == "error" and notes[-1]["issue"] == "m-1.2"


def test_deliver_task_falls_back_to_the_terminal_when_the_task_is_not_open(tmp_path):
    _start(tmp_path, "cflow: 2\nname: busy\nnodes: {a: {prompt: A}}\nbody: a\n",
           scope="boss")
    boss = _Sess("boss", cwd=str(tmp_path))
    app = {"manager": _Manager(boss=boss)}
    row = {"state": "error", "on": None, "why": "harness fault",
           "run_scope": "w1", "run_issue": ""}
    decl = {"signals": ["error"], "deliver": "task", "task": "woke"}
    clock = ss.StateClock(app, summarize_fn=lambda a, n: None)
    asyncio.run(clock._deliver("boss", "w1", "error", row, None, str(tmp_path), decl))
    (text,) = boss.delivered
    assert "event: child-error" in text and "child: w1" in text


# --------------------------------------------------------------------------- #
# restarts: grouped per parent, settle window delays only the restart notices
# --------------------------------------------------------------------------- #
class _RSess:
    def __init__(self, name, cwd, parent="", exited=False):
        self.sdef = SimpleNamespace(name=name, cwd=cwd, parent=parent)
        self.exited = exited
        self.held_at = None
        self.pid = 1
        self.delivered = []

    def queue_delivery(self, text):
        self.delivered.append(text)
        return True

    async def deliver(self, text):
        self.delivered.append(text)
        return True


class _RManager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]

    def state_lists(self):
        names = list(self.sessions)
        return SimpleNamespace(names_for=lambda cats: names)


@pytest.fixture(autouse=True)
def _clean_group():
    child_restart._PENDING.clear()
    child_restart._GROUP_TIMER = None
    child_restart._GROUP_LOOP = None
    yield
    child_restart._PENDING.clear()
    child_restart._GROUP_TIMER = None
    child_restart._GROUP_LOOP = None


def test_a_daemon_restart_groups_each_parent_s_children_in_one_block(tmp_path, monkeypatch):
    for n in ("w1", "w2", "w3", "x1"):
        _start(tmp_path, "cflow: 2\nname: t\nnodes: {a: {prompt: A}}\nbody: a\n", scope=n)
    mgr = _RManager(
        _RSess("boss", str(tmp_path)),
        _RSess("other", str(tmp_path)),
        *[_RSess(n, str(tmp_path), parent="boss", exited=False) for n in ("w1", "w2", "w3")],
        _RSess("x1", str(tmp_path), parent="other"))
    monkeypatch.setattr(child_restart, "_group_window", lambda: 0.05)

    async def boot():
        names = ["w1", "w2", "w3", "x1"]
        n = await child_restart.announce(mgr, names, child_restart.WHY_DAEMON_RESTART)
        assert n == 4
        assert mgr.get("boss").delivered == []          # still in the settle window
        await asyncio.sleep(0.15)
        return n

    asyncio.run(boot())
    (block,) = mgr.get("boss").delivered
    assert block.count("event: child-restarted") == 1
    assert "children: 3" in block
    assert all(f"signal: restarted · issue: - · child: {n} · on: run:a" in block
               for n in ("w1", "w2", "w3"))
    (single,) = mgr.get("other").delivered
    assert "children:" not in single and "child: x1" in single


def test_a_respawn_is_told_at_once_not_queued_in_the_settle_window(tmp_path, monkeypatch):
    """s1433-bl review (2): only a daemon restart groups; a person's respawn
    (or resume) goes to the parent now even while a settle window is open."""
    _start(tmp_path, "cflow: 2\nname: t\nnodes: {a: {prompt: A}}\nbody: a\n", scope="w1")
    _start(tmp_path, "cflow: 2\nname: t\nnodes: {a: {prompt: A}}\nbody: a\n", scope="w2")
    boss = _RSess("boss", str(tmp_path))
    w1 = _RSess("w1", str(tmp_path), parent="boss")
    w1.relaunch_kind = "respawn"
    w2 = _RSess("w2", str(tmp_path), parent="boss")
    rmgr = _RManager(boss, w1, w2)
    monkeypatch.setattr(child_restart, "_group_window", lambda: 30.0)
    hook = child_restart.respawn_hook(rmgr)

    async def scenario():
        # a daemon-restart notice of another child opens the settle window
        assert child_restart.tell(rmgr, "w2", child_restart.WHY_DAEMON_RESTART)
        assert boss.delivered == [] and len(child_restart._PENDING) == 1
        hook(w1)
        # the respawn is delivered now while the restart sits in the window
        assert len(boss.delivered) == 1
        assert "event: child-restarted" in boss.delivered[0]
        assert "child: w1" in boss.delivered[0] and "why: respawn" in boss.delivered[0]
        assert len(child_restart._PENDING) == 1
        assert all(it["name"] == "w2" for it in child_restart._PENDING)

    asyncio.run(scenario())


def test_the_settle_window_delays_no_other_signal(tmp_path, monkeypatch):
    for n in ("w1", "w2"):
        _start(tmp_path, "cflow: 2\nname: t\nnodes: {a: {prompt: A}}\nbody: a\n", scope=n)
    boss = _RSess("boss", str(tmp_path))
    w1 = _Sess("w1", cwd=str(tmp_path), parent="boss", busy=True)
    w2 = _Sess("w2", cwd=str(tmp_path), parent="boss", failed=True)
    rmgr = _RManager(boss, _RSess("w1", str(tmp_path), parent="boss"),
                     _RSess("w2", str(tmp_path), parent="boss"))
    app = {"manager": _Manager(boss=boss, w2=w2)}
    monkeypatch.setattr(child_restart, "_group_window", lambda: 30.0)
    clock = ss.StateClock(app, summarize_fn=lambda a, n: ss.summarize(a, n, run=_none_run))

    async def scenario():
        assert child_restart.tell(rmgr, "w1", child_restart.WHY_DAEMON_RESTART)
        # the restart notice sits in the 30 s settle window ...
        assert boss.delivered == []
        # ... and the error signal of another child is told at once
        due = clock.scan()
        assert [(d[0], d[1], d[2]) for d in due] == [("boss", "w2", "error")]
        for item in due:
            await clock._deliver(*item)
        assert len(boss.delivered) == 1
        assert "event: child-error" in boss.delivered[0]
        assert "child: w2" in boss.delivered[0]
        # the pending restart is still there, not swallowed
        assert len(child_restart._PENDING) == 1

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# memory guard: window-reclaimed goes to the parent only when declared
# --------------------------------------------------------------------------- #
class _WSess:
    def __init__(self, name, cwd, parent="", exited=False):
        self.sdef = SimpleNamespace(name=name, cwd=cwd, parent=parent)
        self.exited = exited
        self.delivered = []

    def queue_delivery(self, text):
        self.delivered.append(text)
        return True

    async def deliver(self, text):
        self.delivered.append(text)
        return True


class _WWindow:
    def __init__(self, holder, views=()):
        self.holder = holder
        self.views = list(views)
        self.evicted = []

    def memory_victims(self):
        return [self.holder]

    def evict(self, grant_id, **kw):
        self.evicted.append((grant_id, kw))

    def leftovers(self):
        return list(self.views)


def _tick_reclaim(tmp_path, parent_chart, child_chart, monkeypatch):
    from claude_launcher.daemon import memory_guard

    _start(tmp_path, parent_chart, scope="boss")
    _start(tmp_path, child_chart, scope="w1")
    boss = _WSess("boss", str(tmp_path))
    child = _WSess("w1", str(tmp_path), parent="boss")
    mgr = _Manager(boss=boss, w1=child)
    holder = {"grant_id": "g1", "cls": "heavy", "session": "w1", "pid": 123,
              "label": "tests"}
    window = _WWindow(holder)
    monkeypatch.setattr(memory_guard, "used_pct", lambda **kw: 95.0)
    clock = memory_guard.MemoryGuardClock(window, mgr, ender=lambda pid: (1, []))
    asyncio.run(clock.tick())
    return window, boss, child


child_decl = """
    cflow: 2
    name: child
    to_parent: {signals: [window-reclaimed]}
    nodes: {a: {prompt: A}}
    body: a
"""
parent_terminal = """
    cflow: 2
    name: parent
    from_children: {signals: [window-reclaimed], deliver: terminal}
    nodes: {a: {prompt: A}}
    body: a
"""


def test_window_reclaimed_reaches_a_parent_that_declares_it(tmp_path, monkeypatch):
    window, boss, child = _tick_reclaim(tmp_path, parent_terminal, child_decl, monkeypatch)
    assert window.evicted and window.evicted[0][0] == "g1"
    assert child.delivered and "window: test run ended" in child.delivered[0]
    (text,) = boss.delivered
    assert "event: child-window-reclaimed" in text
    assert "signal: window-reclaimed · issue: - · child: w1 · on: run:a" in text
    assert "grant: g1 (heavy)" in text
    assert ss.take_run_wait_reset("w1") is not None


def test_window_reclaimed_is_not_sent_to_a_parent_without_the_declaration(tmp_path, monkeypatch):
    plain = "cflow: 2\nname: p\nnodes: {a: {prompt: A}}\nbody: a\n"
    window, boss, child = _tick_reclaim(tmp_path, plain, plain, monkeypatch)
    assert child.delivered
    assert boss.delivered == []
    assert ss.take_run_wait_reset("w1") is None


def test_window_reclaimed_carries_the_leftover_processes_by_pid_and_name(tmp_path, monkeypatch):
    """claunch-brdp5: the window's leftover record (pid, image name now) is
    what the parent's window-reclaimed signal names."""
    from claude_launcher.daemon import memory_guard

    _start(tmp_path, parent_terminal, scope="boss")
    _start(tmp_path, child_decl, scope="w1")
    boss = _WSess("boss", str(tmp_path))
    child = _WSess("w1", str(tmp_path), parent="boss")
    mgr = _Manager(boss=boss, w1=child)
    holder = {"grant_id": "g1", "cls": "heavy", "session": "w1", "pid": 123,
              "label": "tests"}
    views = [{"grant_id": "g1", "cls": "heavy",
              "processes": [{"pid": 4321, "name": "gtest.exe", "cmdline": "gtest.exe --gtest_filter=*"}]}]
    window = _WWindow(holder, views)
    monkeypatch.setattr(memory_guard, "used_pct", lambda **kw: 95.0)
    clock = memory_guard.MemoryGuardClock(window, mgr, ender=lambda pid: (1, [4321]))
    asyncio.run(clock.tick())
    (text,) = boss.delivered
    assert "leftover: pid 4321 gtest.exe (gtest.exe --gtest_filter=*)" in text
    assert "자식 남음" not in text
    # command lines are cut and the number of named processes is bounded
    from claude_launcher.daemon import memory_guard as mg

    long_cmd = "gtest.exe " + "--gtest_filter=" + "x" * 400
    many = [{"pid": i, "name": f"p{i}.exe", "cmdline": long_cmd} for i in range(1, 6)]
    line = mg.leftover_processes_line(many)
    assert "pid 1 p1.exe (gtest.exe --gtest_filter=" in line
    assert "x" * 300 not in line and "…" in line
    assert "pid 4" not in line and "+2 more" in line
    # without a leftover record the plain pid line stays
    child2 = _WSess("w1", str(tmp_path), parent="boss")
    boss2 = _WSess("boss", str(tmp_path))
    window2 = _WWindow(holder, [])
    clock2 = memory_guard.MemoryGuardClock(window2, _Manager(boss=boss2, w1=child2),
                                          ender=lambda pid: (1, [4321]))
    asyncio.run(clock2.tick())
    (text2,) = boss2.delivered
    assert "자식 남음: pid 4321" in text2


def test_window_reclaimed_ends_the_parent_task_with_the_one_line(tmp_path, monkeypatch):
    parent_task = """
        cflow: 2
        name: parent
        from_children:
          signals: [window-reclaimed]
          deliver: task
          task: woke
        nodes:
          woke:
            prompt: wait
            standby: true
            returns: {ok: {event: str}}
          after: {prompt: A}
        body: [woke, after]
    """
    window, boss, child = _tick_reclaim(tmp_path, parent_task, child_decl, monkeypatch)
    assert boss.delivered == []
    st = runtime.status(cwd=str(tmp_path), scope="boss", tick=False)
    assert st["result"]["woke"]["value"]["event"] == \
        "signal: window-reclaimed · issue: - · child: w1 · on: run:a"


# --------------------------------------------------------------------------- #
# real charts: main at scope (call open) + callee at build (구현·시험) idle
# --------------------------------------------------------------------------- #
class _LiveSess(_Sess):
    def queue_delivery(self, text):
        self.delivered.append(text)
        return True


class _LiveManager(_Manager):
    def list(self):
        return list(self.sessions.values())


def _no_labels(monkeypatch):
    from claude_launcher import milestone

    class Board:
        def __init__(self, cwd=None):
            self.cwd = cwd

        def show(self, issue):
            return {"id": issue, "labels": []}

    monkeypatch.setattr(milestone, "CliBoard", Board)


def _milestone_worker_at_scope(tmp_path):
    """Start the real milestone-worker-v2, report await-scope, open the real
    milestone-scope-v2 call from the ``scope`` task and advance it to ``build``.
    Returns ``(worker manager, callee scope)``."""
    from claude_launcher.cflow2 import layers

    worker = layers.load("milestone-worker-v2", str(tmp_path))
    runtime.start(worker, cwd=str(tmp_path), scope="w1", caps={}, now=T0,
                  inputs={"issue": "m-1.1", "spec": "s"})
    runtime.report("await-scope", "ok",
                   {"issue": "m-1.3", "spec": "s", "branch": "b", "head": "", "repo": ""},
                   cwd=str(tmp_path), scope="w1", now=T0 + 1)
    called = runtime.call("milestone-scope-v2", "scope",
                          {"issue": "m-1.3", "spec": "s", "branch": "b",
                           "head": "", "repo": ""},
                          cwd=str(tmp_path), scope="w1", now=T0 + 2)
    callee = called["called"]["scope"]
    runtime.report("rebase", "ok", {"base_sha": "a", "started": "t",
                                    "workdir": str(tmp_path), "direct": False},
                   cwd=str(tmp_path), scope=callee, now=T0 + 3)
    runtime.report("design", "ok", {"design": "d", "design_base": "b", "base_line": "l"},
                   cwd=str(tmp_path), scope=callee, now=T0 + 4)
    return callee


def test_a_callee_at_build_is_told_while_main_waits_on_its_call(tmp_path, monkeypatch):
    """sched th-e8db67: with the worker main run at ``scope`` (call open)
    and the scope-v2 callee idle at ``build`` (the GTest stage, tb1ux's
    original case), the signal is sent -- judged by the callee run's own
    to_parent (scope-v2 declares no node suppression), not main's."""
    from claude_launcher.daemon import cflow2_clock

    _no_labels(monkeypatch)
    callee = _milestone_worker_at_scope(tmp_path)
    assert any(t["node"] == "build"
               for t in runtime.status(cwd=str(tmp_path), scope=callee, tick=False)["tasks"])
    lead = _LiveSess("lead", cwd=str(tmp_path), busy=True)
    w1 = _LiveSess("w1", cwd=str(tmp_path), parent="lead", quiet=0.0)
    mgr = _LiveManager(lead=lead, w1=w1)
    clock = cflow2_clock.Cflow2Clock(mgr, poll=5, probe_runner=None, threaded=False,
                                     renudge_interval=0.0, child_stall_after=1200.0)
    clock.scan(now=T0 + 10)
    clock.scan(now=T0 + 10 + 1200)
    rw = ss.run_wait("w1", ttl=1e9)
    assert rw is not None and rw["scope"] == callee and rw["wait_nodes"] == ["build"]
    assert rw["issue"] == "m-1.3"
    sclock = ss.StateClock({"manager": mgr},
                           summarize_fn=lambda a, n: ss.summarize(a, n,
                                                                  run=lambda name, c: {}))
    try:
        # first scan caches the working row (quiet_for 0, elapsed < 1200 at
        # that point is not needed: publish the wait past the threshold)
        ss.set_run_wait("w1", {**rw, "idle_for": 1300.0})
        due = sclock.scan()
        assert [(d[0], d[1], d[2]) for d in due] == [("lead", "w1", "stalled")]
        row = due[0][3]
        assert not row.get("suppressed")
        assert row["on"]["id"] == "build"
        assert row["run_issue"] == "m-1.3"
    finally:
        ss.clear_run_wait("w1")


def test_the_worker_main_at_scope_or_report_is_suppressed_on_real_charts(tmp_path, monkeypatch):
    _no_labels(monkeypatch)
    from claude_launcher.cflow2 import layers

    _milestone_worker_at_scope(tmp_path)
    # main at await-scope is the first task; scope (after await-scope reports
    # and the call returned) and report are suppressed by the worker to_parent;
    # here the main run's own wait is published as the clock does for main.
    app = {"manager": _Manager(w1=_LiveSess("w1", cwd=str(tmp_path), parent="lead",
                                            quiet=5000.0))}
    try:
        for node, label in (("scope", "scope"), ("report", "report")):
            row = _row(app, "w1", {"cwd": str(tmp_path), "scope": "w1", "driver": "w1",
                                   "wait": ["x@1"], "wait_names": [label],
                                   "wait_nodes": [node], "since": 0.0,
                                   "idle_for": 5000.0, "restarted": False,
                                   "issue": "m-1.3"})
            assert row["state"] == "stalled" and row.get("suppressed") is True, node
    finally:
        ss.clear_run_wait("w1")


# --------------------------------------------------------------------------- #
# awaiting-integrate (sched th-e8db67 m-42746270): label read at the board
# --------------------------------------------------------------------------- #
def _board_labels(monkeypatch, table, *, fail=False):
    from claude_launcher import milestone

    seen = []

    class Board:
        def __init__(self, cwd=None):
            self.cwd = cwd

        def show(self, issue):
            seen.append(issue)
            if fail:
                raise milestone.MilestoneError("board unreadable")
            return {"id": issue, "labels": list(table.get(issue, []))}

    monkeypatch.setattr(milestone, "CliBoard", Board)
    return seen


def test_a_label_on_the_issue_suppresses_only_when_declared_in_the_run(tmp_path, monkeypatch):
    ss.forget_labels()
    seen = _board_labels(monkeypatch, {"m-1.3": ["awaiting-integrate"]})
    _milestone_worker_at_scope(tmp_path)
    app = {"manager": _Manager(w1=_LiveSess("w1", cwd=str(tmp_path), parent="lead",
                                            quiet=5000.0))}
    try:
        rw = {"cwd": str(tmp_path), "scope": "w1", "driver": "w1", "wait": ["x@1"],
              "wait_names": ["build"], "wait_nodes": ["build"], "since": 0.0,
              "idle_for": 5000.0, "restarted": False, "issue": "m-1.3"}
        row = _row(app, "w1", rw)
        assert row["state"] == "stalled" and row.get("suppressed") is True
        assert seen == ["m-1.3"]
        # the labels are cached: a second summary does not ask the board again
        _row(app, "w1", rw)
        assert seen == ["m-1.3"]
        # the default (a run with no declaration) does not suppress this label
        plain = tmp_path / "plain"
        (plain / ".claunch" / "workflows" / "v2").mkdir(parents=True)
        _start(plain, "cflow: 2\nname: p\nnodes: {a: {prompt: A}}\nbody: a\n")
        app2 = {"manager": _Manager(w1=_LiveSess("w1", cwd=str(plain), parent="lead",
                                                 quiet=5000.0))}
        row2 = _row(app2, "w1", {**rw, "cwd": str(plain)})
        assert row2["state"] == "stalled" and not row2.get("suppressed")
    finally:
        ss.forget_labels()


def test_an_unreadable_board_does_not_suppress(tmp_path, monkeypatch):
    ss.forget_labels()
    _board_labels(monkeypatch, {}, fail=True)
    _milestone_worker_at_scope(tmp_path)
    app = {"manager": _Manager(w1=_LiveSess("w1", cwd=str(tmp_path), parent="lead",
                                            quiet=5000.0))}
    try:
        row = _row(app, "w1", {"cwd": str(tmp_path), "scope": "w1", "driver": "w1",
                               "wait": ["x@1"], "wait_names": ["build"],
                               "wait_nodes": ["build"], "since": 0.0, "idle_for": 5000.0,
                               "restarted": False, "issue": "m-1.3"})
        assert row["state"] == "stalled" and not row.get("suppressed")
    finally:
        ss.forget_labels()


def test_a_worker_waiting_at_build_with_the_label_is_not_told_and_without_it_is(
        tmp_path, monkeypatch):
    """The worker's main at scope (call open), the callee at build idle for
    20 minutes: with `awaiting-integrate` on the scope nothing is told; an
    integrate that fails removes the label and the next check with fresh
    labels tells."""
    from claude_launcher import milestone
    from claude_launcher.daemon import cflow2_clock

    ss.forget_labels()
    table = {"m-1.3": ["scope", "awaiting-integrate"]}
    _board_labels(monkeypatch, table)
    callee = _milestone_worker_at_scope(tmp_path)
    lead = _LiveSess("lead", cwd=str(tmp_path), busy=True)
    w1 = _LiveSess("w1", cwd=str(tmp_path), parent="lead", quiet=0.0)
    mgr = _LiveManager(lead=lead, w1=w1)
    clock = cflow2_clock.Cflow2Clock(mgr, poll=5, probe_runner=None, threaded=False,
                                     renudge_interval=0.0, child_stall_after=1200.0)
    clock.scan(now=T0 + 10)
    clock.scan(now=T0 + 10 + 1200)
    rw = ss.run_wait("w1", ttl=1e9)
    assert rw["scope"] == callee and rw["wait_nodes"] == ["build"]
    sclock = ss.StateClock({"manager": mgr},
                           summarize_fn=lambda a, n: ss.summarize(a, n,
                                                                  run=lambda name, c: {}))
    try:
        ss.set_run_wait("w1", {**rw, "idle_for": 1300.0})
        assert sclock.scan() == []               # labeled: no stalled notice
        # integrate ran and failed: the label is gone; after the cache TTL the
        # same wait tells
        table["m-1.3"] = ["scope"]
        ss.forget_labels()
        due = sclock.scan()
        assert [(d[0], d[1], d[2]) for d in due] == [("lead", "w1", "stalled")]
        assert due[0][3]["on"]["id"] == "build" and due[0][3]["run_issue"] == "m-1.3"
    finally:
        ss.forget_labels()
        ss.clear_run_wait("w1")

