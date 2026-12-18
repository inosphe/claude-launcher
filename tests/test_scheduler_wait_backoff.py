"""The scheduler's wait backoff and parking (claunch-2ybw3.3).

Issue evidence: in a stretch where nothing changes, the scheduler's wait
expires on the backoff sequence 600 -> 1200 -> 2400 -> 3000 -> 3000; a
change of the state digest, a won event branch or a person's input starts
it over at 600; a scheduler whose open scopes all wait on a person (decision
or hold) parks with no timer, and comes free on a decision clear, a hold
release (both wake it through the daemon) and a daemon restart. A restart
ends only a parked wait: a backoff wait keeps its due time.
"""
from __future__ import annotations

import asyncio
import textwrap
import types

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import cli_milestone, fleet, milestone
from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import actors, fleet_api, fleet_launches
from test_milestone import NAME, milestone_board

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


# The scheduler's loop in small: dispatch reports a key (the state digest)
# and whether it is parked; a race of the timer and the event task follows.
CHART = """
inputs:
  note: {type: string, default: "", set_by: [user]}
nodes:
  d: {prompt: D, returns: {ok: {key: str, park: "bool?"}}}
  w: {prompt: W}
body:
  - id: sched
    loop:
      while: "true"
      max: 50
      do:
        - d
        - id: wake
          concurrent:
            settle: race
            branches:
              timer:
                wait:
                  seconds: 600
                  backoff: {same: "$result.d.value.key", factor: 2, max: 3000}
                  park: "$result.d.value.park == true"
              event: w
"""


class Drv:
    def __init__(self, tmp_path, src=CHART):
        self.cwd, self.scope, self.now = str(tmp_path), "t", T0
        chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))
        self.st = runtime.start(chart, cwd=self.cwd, scope=self.scope, caps={}, now=T0)

    def kw(self):
        return {"cwd": self.cwd, "scope": self.scope, "now": self.now}

    def labels(self):
        return [t["label"] for t in self.st.get("tasks", [])]

    def dispatch(self, key="k", park=False):
        assert "d" in self.labels(), self.st.get("tasks")
        self.st = runtime.report("d", "ok", {"key": key, "park": park}, **self.kw())
        return self.wait()

    def wait(self):
        """The timer wait's frame (``due``, ``pause``, ``parked``)."""
        state = RunStore(self.cwd, self.scope).load_state()
        frames = [i["frame"] for i in state["inst"].values()
                  if i.get("await") == runtime.AW_WAIT]
        assert len(frames) == 1, state["inst"]
        return frames[0]

    def expire(self):
        """Move the clock to the wait's due time and tick: dispatch is next."""
        frame = self.wait()
        self.now = float(frame["due"])
        self.st = runtime.wait_tick(self.now, None, cwd=self.cwd, scope=self.scope)
        assert self.labels() == ["d"], self.st.get("tasks")


def pauses(d, keys):
    out = []
    for key in keys:
        out.append(d.dispatch(key)["pause"])
        d.expire()
    return out


def test_an_unchanged_state_grows_the_wait_to_the_cap(tmp_path):
    d = Drv(tmp_path)
    assert pauses(d, ["k"] * 6) == [600, 1200, 2400, 3000, 3000, 3000]
    d.dispatch("k")
    st = runtime.status(cwd=d.cwd, scope=d.scope, now=d.now)
    assert [w.get("pause") for w in st["waits"]] == [3000], "flow_status shows the pause"


def test_a_changed_digest_starts_over(tmp_path):
    d = Drv(tmp_path)
    assert pauses(d, ["k", "k", "k", "other", "other"]) == [600, 1200, 2400, 600, 1200]


def test_an_event_that_wins_the_race_starts_over(tmp_path):
    d = Drv(tmp_path)
    assert pauses(d, ["k", "k"]) == [600, 1200]
    assert d.dispatch("k")["pause"] == 2400
    # the worker's report arrives: the event branch wins, the timer is cancelled
    d.now += 30
    d.st = runtime.report("w", "ok", None, **d.kw())
    assert d.dispatch("k")["pause"] == 600


def test_a_persons_input_brings_a_long_wait_back_to_the_base(tmp_path):
    d = Drv(tmp_path)
    assert pauses(d, ["k", "k"]) == [600, 1200]
    frame = d.dispatch("k")
    entered = frame["entered"]
    assert frame["pause"] == 2400 and frame["due"] == entered + 2400
    d.now = entered + 100
    runtime.set_input("note", "look now", caller=runtime.CALLER_USER, **d.kw())
    frame = d.wait()
    assert frame["due"] == entered + 600 and frame["pause"] == 600
    d.expire()
    # the person's act resets the sequence: it grows again from the base
    assert d.dispatch("k")["pause"] == 1200


def test_a_parked_wait_has_no_timer(tmp_path):
    d = Drv(tmp_path)
    frame = d.dispatch("k", park=True)
    assert frame.get("parked") is True and frame.get("due") is None
    st = runtime.wait_tick(T0 + 10 ** 6, None, cwd=d.cwd, scope=d.scope)
    assert [t["label"] for t in st["tasks"]] == ["w"], "a day later it still waits"
    assert [(w.get("parked"), w["due"]) for w in st["waits"]] == [(True, None)]


def test_a_restart_ends_a_parked_wait_once(tmp_path):
    d = Drv(tmp_path)
    entered = d.dispatch("k", park=True)["entered"]
    # a boot that began before the wait was entered leaves it alone
    assert runtime.wake_parked(entered - 1, entered + 5, cwd=d.cwd, scope=d.scope) == []
    assert d.wait().get("due") is None
    # the next boot (after it) ends it, and the dispatch runs again
    woken = runtime.wake_parked(entered + 50, entered + 60, cwd=d.cwd, scope=d.scope)
    assert len(woken) == 1
    st = runtime.status(cwd=d.cwd, scope=d.scope, now=entered + 60)
    assert [t["label"] for t in st["tasks"]] == ["d"]
    # and a wake from the parked pause does not count as an unchanged timer
    d.now = entered + 60
    d.st = st
    assert d.dispatch("k")["pause"] == 600


def test_a_restart_keeps_a_backoff_wait_due(tmp_path):
    d = Drv(tmp_path)
    assert pauses(d, ["k"]) == [600]
    frame = d.dispatch("k")
    due = frame["due"]
    assert runtime.wake_parked(frame["entered"] + 50, frame["entered"] + 60,
                               cwd=d.cwd, scope=d.scope) == []
    assert d.wait()["due"] == due and d.wait()["pause"] == 1200


def test_the_clock_ends_a_parked_wait_after_its_boot_and_tells_the_driver(tmp_path):
    from claude_launcher.daemon import cflow2_clock
    d = Drv(tmp_path)
    entered = d.dispatch("k", park=True)["entered"]
    clock = cflow2_clock.Cflow2Clock(None, probe_runner=None, heartbeat=False,
                                      threaded=False)
    clock.boot_at = entered + 50
    notices = []
    clock.tick_slot(d.cwd, d.scope, entered + 60, notices)
    st = runtime.status(cwd=d.cwd, scope=d.scope, now=entered + 60)
    assert [t["label"] for t in st["tasks"]] == ["d"]
    assert notices, "the driver is told the run moved"
    # the same boot does not end the next parked wait it already saw entered
    d.now, d.st = entered + 60, st
    d.dispatch("k", park=True)
    clock.tick_slot(d.cwd, d.scope, entered + 70, [])
    assert d.wait().get("parked") is True and d.wait().get("due") is None


def test_wait_backoff_and_park_are_checked_at_compile():
    def compile_wait(spec):
        return frontend.compile_text(textwrap.dedent(f"""
            cflow: 2
            name: t
            nodes:
              a: {{prompt: A}}
            body:
              - wait: {spec}
              - a
        """))

    compile_wait('{seconds: 600, backoff: {same: "1", max: 3000}, park: "false"}')
    for spec, msg in [
        ('{seconds: 600, backoff: {max: 3000}}', "needs same"),
        ('{seconds: 600, backoff: {same: "1"}}', "needs max"),
        ('{seconds: 600, backoff: {same: "1", max: 100}}', "must not be below seconds"),
        ('{seconds: 600, backoff: {same: "1", max: 3000, factor: 1}}', "greater than 1"),
        ('{backoff: {same: "1", max: 3000}, probe: ["true"]}', "plain pause"),
        ('{park: "true", until: "true"}', "plain pause"),
        ('{seconds: 600, park: "(("}', "bad expression"),
    ]:
        with pytest.raises(frontend.FrontendError, match=msg):
            compile_wait(spec)


# --------------------------------------------------------------------------- #
# milestone state: digest and parked
# --------------------------------------------------------------------------- #

def test_state_parks_only_when_every_open_scope_waits_on_a_person():
    b = milestone_board()
    for s in ("s1", "s2", "s3"):
        b.rows[s]["labels"].append(milestone.LABEL_DECISION)
    st = milestone.state(b, NAME)
    assert st["next"] == "wait" and st["parked"] is True
    # a hold counts as waiting on a person too
    b.rows["s3"]["labels"].remove(milestone.LABEL_DECISION)
    b.rows["s3"]["labels"].append(milestone.LABEL_HOLD)
    assert milestone.state(b, NAME)["parked"] is True
    # an assigned held scope waits on the person as well (claunch-uaham)
    b.rows["s3"]["assignee"] = "w1"
    assert milestone.state(b, NAME)["parked"] is True
    b.rows["s3"]["assignee"] = ""
    # a deferred scope can come free without a person: backoff only
    b.rows["s3"]["labels"].remove(milestone.LABEL_HOLD)
    b.rows["s3"]["status"] = "deferred"
    assert milestone.state(b, NAME)["parked"] is False
    # an active worker keeps the timer
    b.rows["s3"]["status"] = "open"
    b.rows["s3"]["assignee"] = "w1"
    assert milestone.state(b, NAME)["parked"] is False


def test_state_digest_moves_with_the_groups_only():
    b = milestone_board()
    first = milestone.state(b, NAME)["digest"]
    assert milestone.state(b, NAME)["digest"] == first
    b.rows["s1"]["assignee"] = "w1"
    assert milestone.state(b, NAME)["digest"] != first


# --------------------------------------------------------------------------- #
# the wake: CLI -> POST /api/milestone/wake -> the scheduler's session
# --------------------------------------------------------------------------- #

def _args(**kw):
    base = {"spec": NAME, "scope": "s1", "json": False, "board": "", "url": "",
            "reason": "", "clear": False, "release": False, "by": ""}
    base.update(kw)
    return types.SimpleNamespace(**base)


class _Client:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def post(self, path, body=None, **kw):
        self.calls.append((path, body))
        return self.answer


def _patch(monkeypatch, board, answer):
    from claude_launcher import daemon_client
    client = _Client(answer)
    monkeypatch.setattr(cli_milestone, "_board", lambda args: board)
    monkeypatch.setattr(daemon_client, "connect", lambda: client)
    return client


@pytest.mark.parametrize("what", ["decision", "hold"])
def test_a_release_wakes_the_scheduler(monkeypatch, capsys, what):
    b = milestone_board()
    label = milestone.LABEL_DECISION if what == "decision" else milestone.LABEL_HOLD
    b.rows["s1"]["labels"].append(label)
    client = _patch(monkeypatch, b, {"ok": True, "nudged": ["sched"], "why": ""})
    if what == "decision":
        rc = cli_milestone._cmd_decision(_args(clear=True))
    else:
        rc = cli_milestone._cmd_hold(_args(release=True, reason="answered"))
    assert rc == 0 and label not in b.rows["s1"]["labels"]
    assert [c[0] for c in client.calls] == ["/api/milestone/wake"]
    assert client.calls[0][1]["spec"] == NAME and "s1" in client.calls[0][1]["text"]
    out = capsys.readouterr().out
    assert "scheduler nudged: sched" in out and "warning" not in out


def test_a_release_that_reaches_nobody_warns(monkeypatch, capsys):
    b = milestone_board()
    b.rows["s1"]["labels"].append(milestone.LABEL_HOLD)
    _patch(monkeypatch, b, {"ok": True, "nudged": [], "why": "no Fleet launch runs spec"})
    assert cli_milestone._cmd_hold(_args(release=True)) == 0
    out = capsys.readouterr().out
    assert "warning: 스케줄러가 보류 상태로 남음" in out and "no Fleet launch" in out


def test_no_daemon_warns_and_the_release_stands(monkeypatch, capsys):
    from claude_launcher import daemon_client
    b = milestone_board()
    b.rows["s1"]["labels"].append(milestone.LABEL_DECISION)
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    monkeypatch.setattr(daemon_client, "connect", lambda: None)
    assert cli_milestone._cmd_decision(_args(clear=True)) == 0
    assert milestone.LABEL_DECISION not in b.rows["s1"]["labels"]
    assert "the daemon is not running" in capsys.readouterr().out


def test_an_unchanged_release_does_not_wake(monkeypatch):
    b = milestone_board()
    client = _patch(monkeypatch, b, {"ok": True, "nudged": ["sched"]})
    cli_milestone._cmd_hold(_args(release=True))
    cli_milestone._cmd_decision(_args(clear=True))
    assert client.calls == []


def _wake_deps():
    looks = {"sched": {"status": "idle", "parent": "boss", "cwd": "/ws"},
             "w1": {"status": "busy", "parent": "sched", "cwd": "/ws"}}
    runs = {"sched": [{"scope": "sched@main", "workflow": "milestone-scheduler-v2",
                       "status": "running", "current": []}]}
    return {"lookup": looks.get, "runs_of": lambda _cwd, s: runs.get(s, [])}


def _serve_wake(monkeypatch, scenario):
    from claude_launcher.daemon import api as daemon_api
    nudges = []

    async def fake_nudge(manager, cwd, scope, text):
        nudges.append((cwd, scope, text))
        return ["sched"]
    monkeypatch.setattr(daemon_api, "_nudge_sessions", fake_nudge)

    async def go():
        app = web.Application()
        app["fleet_status_deps"] = _wake_deps()
        app["manager"] = object()
        fleet_api.install(app, board=lambda _d: None)
        async with TestClient(TestServer(app)) as client:
            await scenario(client)
    asyncio.run(go())
    return nudges


def test_the_wake_route_types_into_the_newest_launch_root(home, monkeypatch):
    fleet_launches.record(preset="milestone", launch={"inputs": {"spec": NAME}}, name="r",
                          mesh="m", workspace="ws", board="/ws",
                          sessions=["sched", "w1"], ok=True, by="web")
    seen = {}

    async def scenario(client):
        r = await client.post("/api/milestone/wake", json={"spec": NAME, "text": "go"})
        seen["one"] = await r.json()
        r = await client.post("/api/milestone/wake", json={"spec": "other-M9", "text": "go"})
        seen["none"] = await r.json()
        r = await client.post("/api/milestone/wake", json={"spec": NAME, "text": "go"},
                              headers={actors.HEADER: actors.header_value(actors.AGENT, "sched")})
        seen["self"] = await r.json()
        r = await client.post("/api/milestone/wake", json={"spec": NAME})
        seen["bad"] = r.status
    nudges = _serve_wake(monkeypatch, scenario)
    assert seen["one"]["nudged"] == ["sched"]
    assert nudges == [("/ws", "sched@main", "go")]
    assert seen["none"]["nudged"] == [] and "no Fleet launch" in seen["none"]["why"]
    assert seen["self"]["self"] is True and seen["self"]["nudged"] == []
    assert seen["bad"] == 400


# --------------------------------------------------------------------------- #
# the canonical definition carries the declarations
# --------------------------------------------------------------------------- #

def test_the_scheduler_definition_backs_off_and_parks():
    from importlib import resources
    text = resources.files("claude_launcher.workflows").joinpath(
        "v2/milestone-scheduler-v2.yaml").read_text(encoding="utf-8")
    chart = frontend.compile_text(text)
    waits = [n for n in chart.nodes.values() if n.type == "wait"]
    by_same = {(n.get("backoff") or {}).get("same"): n for n in waits if n.get("backoff")}
    assert set(by_same) == {"$result.dispatch.value.digest", "$result.land.value"}
    for n in by_same.values():
        assert n.get("seconds") == 600 and n.get("backoff")["max"] == 3000
        assert n.get("backoff")["factor"] == 2
    assert by_same["$result.dispatch.value.digest"].get("park") == \
        "$result.dispatch.value.parked == true"
    assert by_same["$result.land.value"].get("park") is None
