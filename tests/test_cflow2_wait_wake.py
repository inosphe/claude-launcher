"""A probing wait that a mesh message can end early (claunch-az237.16).

``wait.wake: {from: [...], types: [...]}`` lets a mesh message delivered to
the run's driver end a probing wait before its window does: the sender is one
of ``from`` (a handle, ``landing-owner`` -- the owner of the run's last routed
landing request -- or ``parent``) or the message type is one of ``types``. On
such a message the engine measures once more: the probe holding finishes the
wait ``ok`` as usual, otherwise it finishes ``woken``. Any other message
leaves the wait running -- no outcome, so no agent choice opens.

``wait.seconds`` on a probing wait takes the same fibonacci pace as ``poll``:
the window after n timeouts in a row is ``seconds x fib(n)`` up to ``max``,
and any other outcome starts it over. A ``do`` trigger takes ``when`` the way
a ``push`` trigger does, so a ``leave`` trigger can fire only on a timeout.
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import check, frontend, ir, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


def _compile(body: str):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(body))


FLOW = """
nodes:
  pick: {prompt: P}
body:
  - id: lp
    loop:
      while: "true"
      max: 4
      do:
        - id: watch
          wait:
            probe: 'check'
            poll: 60
            seconds: {seconds: 600, strategy: fibonacci, max: 1800}
            wake: {from: [landing-owner], types: [say, ask]}
            describe: landed?
          on:
            timeout:
              seq: [{continue: lp}]
              triggers: [{do: landing-nudge, at: enter}]
            woken: [pick, {break: lp}]
        - {break: lp}
"""


class Flow:
    def __init__(self, tmp_path, answers=lambda n: (1, "not yet")):
        self.kw = {"cwd": str(tmp_path), "scope": "w"}
        runtime.start(_compile(FLOW), caps={}, now=T0, **self.kw)
        self.answers = answers
        self.calls = []

    def runner(self, probe, cwd):
        self.calls.append(probe)
        return self.answers(len(self.calls))

    def tick(self, at):
        return runtime.wait_tick(at, self.runner, **self.kw)

    def state(self):
        return RunStore(**self.kw).load_state()

    def events(self, kind):
        return [e for e in RunStore(**self.kw).journal() if e.get("event") == kind]

    def owner(self, name):
        st = RunStore(**self.kw)
        with st.lock():
            state = st.load_state()
            state["landing_request"] = {"owner": name, "tip": "abc"}
            st.commit(state, [])


# --------------------------------------------------------------------------- #
# the declaration
# --------------------------------------------------------------------------- #
def test_wake_compiles_into_the_wait_and_adds_the_woken_outcome():
    chart = _compile(FLOW)
    node = next(n for n in chart.nodes.values() if n.label == "watch")
    assert node.get("wake") == {"from": ["landing-owner"], "types": ["say", "ask"]}
    assert node.get("seconds") == 600
    assert node.get("seconds_pace") == {"strategy": "fibonacci", "max": 1800}
    assert ir.OUTCOME_WOKEN in check._possible_outcomes(node)


@pytest.mark.parametrize("spec, message", [
    ("wait: {seconds: 10, wake: {types: [say]}}", "wait.wake applies to a probe"),
    ("wait: {probe: x, wake: {}}", "wait.wake needs from or types"),
    ("wait: {probe: x, wake: {to: [a]}}", "wake"),
    ("wait: {seconds: {seconds: 10, strategy: fibonacci, max: 20}}",
     "wait.seconds strategy: fibonacci applies to a probe"),
])
def test_a_bad_wake_or_paced_pause_is_refused(spec, message):
    with pytest.raises(frontend.FrontendError) as exc:
        _compile(f"body:\n  id: w\n  {spec}\n")
    assert message in str(exc.value)


def test_a_do_trigger_takes_when():
    chart = _compile("""
    nodes:
      a: {prompt: A, triggers: [{do: landing-nudge, at: leave, when: "$outcome == 'timeout'"}]}
    body: a
    """)
    assert chart.node("a").get("triggers") == [
        {"do": "landing-nudge", "at": "leave", "when": "$outcome == 'timeout'"}]


# --------------------------------------------------------------------------- #
# the run
# --------------------------------------------------------------------------- #
def test_with_no_message_the_window_times_out_paced_and_fires_the_trigger(tmp_path):
    f = Flow(tmp_path)
    ends = []
    at = T0
    for _ in range(4):
        st = f.tick(at)
        wait = (st.get("waits") or [None])[0]
        assert wait is not None and not st.get("tasks"), "no agent work while it waits"
        ends.append(wait["due"] - at)
        at = wait["due"]
        f.tick(at)  # the window ends: timeout -> trigger -> next iteration
    assert ends == [600, 600, 1200, 1800]
    queued = [t for t in f.state().get("triggers") or [] if t["do"] == "landing-nudge"]
    assert len(queued) >= 3
    assert not f.events("choose_opened") and not [
        e for e in RunStore(**f.kw).journal() if e.get("event") == "task_opened"]


def test_an_unrelated_fyi_leaves_the_wait_running(tmp_path):
    f = Flow(tmp_path)
    f.owner("s29")
    f.tick(T0)
    marked = runtime.mesh_wake([{"id": "m1", "from": "s7435", "type": "fyi"},
                                {"id": "m2", "from": "s9", "type": "ack"}],
                               T0 + 30, **f.kw)
    assert marked == []
    st = f.tick(T0 + 31)
    assert st.get("waits") and not st.get("tasks")
    assert not f.events("wait_woken")


@pytest.mark.parametrize("msg", [
    {"id": "m1", "from": "s29", "type": "fyi"},      # the landing owner, any type
    {"id": "m2", "from": "s7435", "type": "say"},    # anyone, a say
    {"id": "m3", "from": "s1", "type": "ask"},       # anyone, an ask
])
def test_a_matching_message_measures_once_more_then_opens_the_agent_branch(tmp_path, msg):
    f = Flow(tmp_path)
    f.owner("s29")
    f.tick(T0)
    polls = len(f.calls)
    marked = runtime.mesh_wake([msg], T0 + 30, **f.kw)
    assert len(marked) == 1
    st = f.tick(T0 + 30)  # the poll interval (60) has not passed: due by the wake
    assert len(f.calls) == polls + 1
    assert [t["node"] for t in st.get("tasks") or []] and not st.get("waits")
    woken = f.events("wait_woken")
    assert woken and woken[0]["from"] == msg["from"] and woken[0]["id"] == msg["id"]


def test_a_probe_that_holds_on_the_wake_finishes_ok(tmp_path):
    f = Flow(tmp_path, answers=lambda n: (1, "not yet") if n == 1 else (0, "landed"))
    f.owner("s29")
    f.tick(T0)
    runtime.mesh_wake([{"id": "m1", "from": "s29", "type": "say"}], T0 + 10, **f.kw)
    st = f.tick(T0 + 10)
    assert not st.get("tasks") and st["status"] == "done"
    res = f.state()["result"]["watch"]
    assert res["outcome"] == "ok" and res["value"]["woken"]["from"] == "s29"


def test_landing_owner_names_nobody_before_the_request_routed(tmp_path):
    f = Flow(tmp_path)
    f.tick(T0)
    assert runtime.mesh_wake([{"id": "m1", "from": "s29", "type": "fyi"}], T0 + 5, **f.kw) == []


def test_a_woken_window_starts_the_pace_over(tmp_path):
    f = Flow(tmp_path)
    f.owner("s29")
    at = T0
    for _ in range(2):  # two timeouts: the next window would be 1200
        st = f.tick(at)
        at = st["waits"][0]["due"]
        f.tick(at)
    assert f.state()[runtime.WAIT_SECONDS_STEPS]
    runtime.mesh_wake([{"id": "m1", "from": "s29", "type": "say"}], at + 1, **f.kw)
    f.tick(at + 1)
    assert not f.state().get(runtime.WAIT_SECONDS_STEPS)


# --------------------------------------------------------------------------- #
# the daemon: delivery -> wake, timeout -> reminder
# --------------------------------------------------------------------------- #
class _Manager:
    def list(self):
        return []

    def get(self, name):
        raise KeyError(name)


def _clock(monkeypatch):
    from claude_launcher.daemon import cflow2_clock

    clock = cflow2_clock.Cflow2Clock(_Manager(), poll=5, probe_runner=None, threaded=False)
    monkeypatch.setattr(clock, "owns", lambda scope: True)
    return clock


def test_the_clock_offers_a_delivery_to_the_runs_of_its_session(tmp_path, monkeypatch):
    f = Flow(tmp_path)
    f.owner("s29")
    f.tick(T0)
    clock = _clock(monkeypatch)
    clock.mesh_delivered("other", [{"id": "m0", "from": "s29", "type": "say"}])
    clock.mesh_delivered("w", [{"id": "m1", "from": "s7", "type": "fyi"}])
    assert clock.wake_waits([str(tmp_path)], T0 + 5) == []
    clock.mesh_delivered("w", [{"id": "m2", "from": "s29", "type": "fyi"}])
    marked = clock.wake_waits([str(tmp_path)], T0 + 6)
    assert len(marked) == 1 and marked[0].startswith("w@")
    assert clock.wake_waits([str(tmp_path)], T0 + 7) == []  # drained


def test_the_mesh_tells_its_hooks_what_it_typed_in():
    from claude_launcher.daemon import mesh as mesh_mod

    got = []
    mgr = mesh_mod.MeshManager.__new__(mesh_mod.MeshManager)
    mgr.delivered_hooks = [lambda s, msgs: got.append((s, msgs)),
                           lambda s, msgs: 1 / 0]  # a failing hook is logged

    class M:
        session, handle = "w", "w"
    mgr._note_delivered(M(), [{"id": "m1", "from": "s29", "type": "say", "body": "x"}])
    assert got == [("w", [{"id": "m1", "from": "s29", "type": "say"}])]


class _Mesh:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def send(self, name, sender, to, body, *, type="say", **kw):
        if self.fail:
            raise RuntimeError("member gone")
        self.sent.append((name, sender, to, body, type))
        return {"id": "msg-1"}


def _trig(**req):
    return {"do": "landing-nudge", "landing": {
        "request": {"owner": "s29", "tip": "abc123", "issues": ["claunch-x"], **req},
        "nudge": 2, "mesh": "claunch", "issue": "claunch-x"}}


def test_the_daemon_reminder_goes_to_the_owner_as_a_nudge():
    import asyncio

    from claude_launcher.daemon import cflow2_triggers as trig_mod

    mesh = _Mesh()
    ok, detail = asyncio.run(trig_mod.landing_nudge(mesh, "s7", _trig()))
    assert ok and "s29" in detail
    name, sender, to, body, kind = mesh.sent[0]
    assert (name, sender, to, kind) == ("claunch", "s7", "s29", "nudge")
    assert body.splitlines()[0] == \
        "s7 -> s29 [nudge] claunch-x in_review — LANDING REQUEST @ abc123."
    assert "2번째 재촉" in body.splitlines()[1]


@pytest.mark.parametrize("trig, mesh, why", [
    (_trig(failure="no merge target"), _Mesh(), "not queued"),
    ({"do": "landing-nudge", "landing": {"request": {}, "mesh": "claunch"}}, _Mesh(),
     "not routed"),
    (_trig(), None, "no mesh"),
    (_trig(), _Mesh(fail=True), "not sent"),
])
def test_the_daemon_reminder_says_why_it_was_not_sent(trig, mesh, why):
    import asyncio

    from claude_launcher.daemon import cflow2_triggers as trig_mod

    ok, detail = asyncio.run(trig_mod.landing_nudge(mesh, "s7", trig))
    assert not ok and why in detail


def test_a_landing_nudge_trigger_records_the_request_and_counts_reminders(tmp_path):
    f = Flow(tmp_path)
    st = RunStore(**f.kw)
    with st.lock():
        state = st.load_state()
        state["landing_request"] = {"owner": "s29", "tip": "abc", "trigger_id": "r/t1"}
        st.commit(state, [])
    at = T0
    for _ in range(2):
        s = f.tick(at)
        at = s["waits"][0]["due"]
        f.tick(at)
    recs = [t for t in f.state().get("triggers") or [] if t["do"] == "landing-nudge"]
    assert [r["landing"]["nudge"] for r in recs] == [1, 2]
    assert recs[0]["landing"]["request"]["owner"] == "s29"


# --------------------------------------------------------------------------- #
# the loop around it: the limit and its self-answer still stand
# --------------------------------------------------------------------------- #
LIMITED = FLOW.replace("      max: 4\n", "      max: 2\n      self_answer: {probe: 'landed', describe: is it landed}\n")


def test_the_limit_stands_after_the_paced_windows_and_self_answer_reopens_it(tmp_path):
    kw = {"cwd": str(tmp_path), "scope": "w"}
    runtime.start(_compile(LIMITED), caps={}, now=T0, **kw)
    probe = lambda p, cwd: (1, "not yet")  # noqa: E731
    at = T0
    for _ in range(2):
        st = runtime.wait_tick(at, probe, **kw)
        at = st["waits"][0]["due"]
        st = runtime.wait_tick(at, probe, **kw)
    assert not st.get("waits") and st.get("loop_limits"), st.get("status")
    # a message during the limit marks nothing: no wait stands to end
    assert runtime.mesh_wake([{"id": "m", "from": "s29", "type": "say"}], at + 1, **kw) == []
    # the driver, woken by that message, answers the limit with the machine's check
    with pytest.raises(runtime.FlowError):
        runtime.self_extend_loop(None, reason="merge notice", runner=probe, now=at + 2, **kw)
    st = runtime.self_extend_loop(None, reason="merge notice", now=at + 3,
                                  runner=lambda p, cwd: (0, "landed"), **kw)
    st = runtime.wait_tick(at + 3, probe, **kw)
    assert st.get("waits") and not st.get("loop_limits")


# --------------------------------------------------------------------------- #
# improv-worker-v2's await loop (the definition as packaged)
# --------------------------------------------------------------------------- #
def _worker_await(tmp_path):
    import json

    import yaml

    from test_cflow2_improv_worker import V2, _await_flow

    loop, _ = _await_flow()
    doc = yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)
    flow = json.loads(json.dumps({"cflow": 2, "name": "await-flow",
                                  "inputs": {"relation": doc["inputs"]["relation"]},
                                  "returns": {"ok": {}}, "body": [loop]}, ensure_ascii=False))
    nodes = {"landing-nudge": {k: v for k, v in doc["nodes"]["landing-nudge"].items()
                               if k in ("title", "prompt", "done_when", "effects", "returns")}}
    for name in loop["loop"]["do"]["choose"]["options"]:
        if name != "nudge":
            nodes[f"stub-{name}"] = {"prompt": name}
    nodes["stub-watch-landed"] = {"prompt": "landed"}
    flow["nodes"] = nodes
    kw = {"cwd": str(tmp_path), "scope": "m"}
    runtime.start(frontend.compile_text(json.dumps(flow, ensure_ascii=False)),
                  caps={}, now=T0, **kw)
    st = RunStore(**kw)
    with st.lock():
        state = st.load_state()
        state["landing_request"] = {"owner": "s29", "tip": "abc", "trigger_id": "r/t1"}
        st.commit(state, [])
    return kw


def _nudge_then(kw, route, now=T0):
    st = runtime.select(None, "nudge", "no answer yet", now=now, **kw)
    task = [t for t in st["tasks"] if t["label"] == "landing-nudge"]
    assert task, st
    return runtime.report(task[0]["instance"], value={"route": route}, now=now, **kw)


def test_a_queued_request_waits_with_no_agent_choice_and_the_daemon_reminds(tmp_path):
    kw = _worker_await(tmp_path)
    _nudge_then(kw, "queued")
    probe = lambda p, cwd: (1, "not yet")  # noqa: E731
    st = runtime.wait_tick(T0, probe, **kw)
    assert [w["node"] for w in st["waits"]] and not st["tasks"] and not st["choices"]
    assert st["waits"][0]["wake"] == {"from": ["landing-owner"], "types": ["say", "ask"]}
    due = st["waits"][0]["due"]
    assert due - T0 == 600
    st = runtime.wait_tick(due, probe, **kw)
    assert st["waits"] and not st["tasks"] and not st["choices"]
    trig = [t for t in RunStore(**kw).load_state().get("triggers") or []
            if t["do"] == "landing-nudge"]
    assert len(trig) == 1 and trig[0]["landing"]["request"]["owner"] == "s29"
    # an unrelated fyi: still nothing for the agent
    assert runtime.mesh_wake([{"id": "f", "from": "s7", "type": "fyi"}], due + 5, **kw) == []
    st = runtime.wait_tick(due + 5, probe, **kw)
    assert st["waits"] and not st["choices"]
    # the owner answers: measured once more, still not landed -> the five branches
    assert runtime.mesh_wake([{"id": "a", "from": "s29", "type": "fyi"}], due + 6, **kw)
    st = runtime.wait_tick(due + 6, probe, **kw)
    assert not st["waits"]
    assert [c["label"] for c in st["choices"]] == ["await-landing"]


def test_a_say_from_anyone_reopens_the_branches(tmp_path):
    kw = _worker_await(tmp_path)
    _nudge_then(kw, "queued")
    runtime.wait_tick(T0, lambda p, cwd: (1, "not yet"), **kw)
    assert runtime.mesh_wake([{"id": "s", "from": "s7435", "type": "say"}], T0 + 9, **kw)
    st = runtime.wait_tick(T0 + 9, lambda p, cwd: (1, "not yet"), **kw)
    assert [c["label"] for c in st["choices"]] == ["await-landing"]


def test_probe_exit_0_goes_to_the_landed_path_without_a_choice(tmp_path):
    kw = _worker_await(tmp_path)
    _nudge_then(kw, "queued")
    st = runtime.wait_tick(T0 + 1, lambda p, cwd: (0, "landed"), **kw)
    assert [t["label"] for t in st["tasks"]] == ["stub-watch-landed"] and not st["choices"]


def test_the_watch_hands_over_at_2400_s_with_its_self_answer(tmp_path):
    kw = _worker_await(tmp_path)
    _nudge_then(kw, "queued")
    probe = lambda p, cwd: (1, "not yet")  # noqa: E731
    at, windows = T0, []
    for _ in range(3):
        st = runtime.wait_tick(at, probe, **kw)
        windows.append(st["waits"][0]["due"] - at)
        at = st["waits"][0]["due"]
    st = runtime.wait_tick(at, probe, **kw)
    assert windows == [600, 600, 1200] and at - T0 == 2400
    limits = st.get("loop_limits") or []
    assert limits and limits[0].get("self_answer"), st.get("status")


@pytest.mark.parametrize("route", ["not_queued", "pending", "unsendable"])
def test_a_request_that_did_not_queue_keeps_the_agents_nudge_loop(tmp_path, route):
    kw = _worker_await(tmp_path)
    st = _nudge_then(kw, route)
    assert not st.get("waits")
    assert [c["label"] for c in st["choices"]] == ["await-landing"]


# --------------------------------------------------------------------------- #
# the reminder's number counts the agent's own queued nudge (claunch-az237.16.2)
# --------------------------------------------------------------------------- #
def _nudges(kw):
    return (RunStore(**kw).load_state().get(runtime.LANDING_NUDGES) or {}).get("r/t1")


def _daemon_numbers(kw):
    return [t["landing"]["nudge"] for t in RunStore(**kw).load_state().get("triggers") or []
            if t["do"] == "landing-nudge"]


def test_the_agents_queued_nudge_is_the_first_and_the_daemon_numbers_after_it(tmp_path):
    kw = _worker_await(tmp_path)
    _nudge_then(kw, "queued")
    assert _nudges(kw) == 1
    probe = lambda p, cwd: (1, "not yet")  # noqa: E731
    at = T0
    for _ in range(2):
        st = runtime.wait_tick(at, probe, **kw)
        at = st["waits"][0]["due"]
    runtime.wait_tick(at, probe, **kw)
    assert _daemon_numbers(kw) == [2, 3]


@pytest.mark.parametrize("route", ["not_queued", "pending", "unsendable"])
def test_a_nudge_that_did_not_queue_is_not_counted(tmp_path, route):
    kw = _worker_await(tmp_path)
    _nudge_then(kw, route)
    assert not _nudges(kw)


def test_a_second_agent_nudge_after_a_wake_counts_once_more(tmp_path):
    kw = _worker_await(tmp_path)
    _nudge_then(kw, "queued")
    probe = lambda p, cwd: (1, "not yet")  # noqa: E731
    st = runtime.wait_tick(T0, probe, **kw)
    due = st["waits"][0]["due"]
    runtime.wait_tick(due, probe, **kw)  # daemon reminder: the 2nd
    assert runtime.mesh_wake([{"id": "a", "from": "s29", "type": "say"}], due + 1, **kw)
    runtime.wait_tick(due + 1, probe, **kw)
    _nudge_then(kw, "queued", now=due + 2000)  # the agent's 3rd
    assert _nudges(kw) == 3
    st = runtime.wait_tick(due + 2000, probe, **kw)
    runtime.wait_tick(st["waits"][0]["due"], probe, **kw)
    assert _daemon_numbers(kw) == [2, 4]


def test_a_repeated_report_or_a_reload_does_not_count_twice(tmp_path):
    kw = _worker_await(tmp_path)
    st = runtime.select(None, "nudge", "no answer yet", now=T0, **kw)
    iid = [t for t in st["tasks"] if t["label"] == "landing-nudge"][0]["instance"]
    runtime.report(iid, value={"route": "queued"}, now=T0, **kw)
    with pytest.raises(runtime.FlowError):
        runtime.report(iid, value={"route": "queued"}, now=T0 + 1, **kw)
    # the run reloaded from disk (a daemon restart resumes from the stored
    # state): status and ticks re-read the count, they do not add to it
    runtime.status(now=T0 + 2, **kw)
    runtime.wait_tick(T0 + 3, lambda p, cwd: (1, "not yet"), **kw)
    assert _nudges(kw) == 1 and _daemon_numbers(kw) == []


def test_the_watch_probes_ask_only_landed_and_confirm_landed_asks_clean():
    import yaml

    from test_cflow2_improv_worker import V2, _await_flow

    loop, _ = _await_flow()
    watch = loop["loop"]["do"]["choose"]["options"]["nudge"]["then"][1]["cond"][0]["then"][0]
    assert watch["loop"]["self_answer"]["probe"] == "claunch gate landed-check --landing"
    assert watch["loop"]["do"][0]["wait"]["probe"] == "claunch gate landed-check --landing"
    assert loop["loop"]["self_answer"]["probe"] == "claunch gate landed-check --landing"
    # landed-wait (confirm-landed) is the one that also asks for a clean tree
    doc = yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)
    probes = []

    def walk(x):
        if isinstance(x, dict):
            if isinstance(x.get("probe"), str):
                probes.append(x["probe"])
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(doc)
    assert probes.count("claunch gate landed-check --landing --require-clean") == 1
