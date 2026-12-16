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
    yield
    executors.register(None)
    ss._run_waits.clear()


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
    assert worker.to_parent["stalled"]["after"] == 1200.0
    assert set(worker.to_parent["stalled"]["suppress"]["nodes"]) == {
        "await-scope", "scope", "report"}
    scope = layers.load("milestone-scope-v2", ".")
    assert scope.to_parent["stalled"]["after"] == 1200.0
    assert "hold" in scope.to_parent["stalled"]["suppress"]["labels"]
    assert scope.to_parent["stalled"]["suppress"]["nodes"] == ["build"]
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


def test_a_scope_run_at_build_is_not_told_stalled(home, tmp_path):
    _start(tmp_path, """
        cflow: 2
        name: scope-probe
        to_parent:
          signals: [stalled]
          stalled: {after: 1200, suppress: {nodes: [build]}}
        nodes:
          build: {prompt: B}
          design: {prompt: D}
        body: [design, build]
    """)
    app = {"manager": _Manager(w1=_Sess("w1", cwd=str(tmp_path), parent="lead",
                                        quiet=5000.0))}
    row = _row(app, "w1", _rw("w1", ["build"], 5000.0, nodes=["build"]))
    assert row["state"] == "stalled" and row.get("suppressed") is True
    row = _row(app, "w1", _rw("w1", ["design"], 5000.0, nodes=["design"]))
    assert row["state"] == "stalled" and not row.get("suppressed")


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
