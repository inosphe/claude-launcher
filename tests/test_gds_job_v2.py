"""``gds-job-v2``: a job session ends without its agent choosing to (claunch-fvbz0).

The run has no task and no choice. Its one wait polls ``claunch gate
session-idle``; the run is done when the session has been idle for
``idle_seconds`` or is older than ``deadline_seconds``, and the daemon's
kill-on-end stops the session. What is pinned here:

* the gate's three answers, and that "cannot tell" is never 0;
* on a real parked pi session (``background_render: false``): a long tool
  call that prints nothing but keeps pi's 80ms working spinner going is not
  idle, and a correction the server types after a rejected submission starts
  the idle count again -- the two cases the parent asked for;
* the run reaches done from the probe alone, an undecidable probe keeps it
  watching, and at no point does the run wait on its driver (no nudge is
  typed into a pi session, gds6-676x.7);
* the opening of such a run does not send the agent to flow_status;
* the v1 name still starts and carries a deprecation notice.
"""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from claude_launcher import cli_gate
from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.daemon import api, beads, cflow2_clock, onboard
from claude_launcher.daemon.session import Session, SessionDef

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import session_idle as gate  # noqa: E402  (the tools/ entry, as a gate runs it)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / "src" / "claude_launcher" / "workflows" / "v2" / "gds-job-v2.yaml"
T0 = 1_000_000.0
SCOPE = "job-abc"
#: pi-tui's Loader frame interval (DEFAULT_INTERVAL_MS).
SPINNER = 0.08
SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]


def _chart():
    return frontend.compile_text(WORKFLOW.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# the gate's verdict
# --------------------------------------------------------------------------- #
def _info(**kw):
    base = {"status": "idle", "idle_for": None, "exited_at": None,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    base.update(kw)
    return base


def test_idle_long_enough_is_zero_and_shorter_is_one():
    assert gate.verdict(_info(idle_for=600.0), 600)[0] == gate.IDLE == 0
    assert gate.verdict(_info(idle_for=599.0), 600)[0] == gate.NOT_YET == 1


def test_busy_and_starting_are_not_yet():
    assert gate.verdict(_info(status="busy", idle_for=None), 600)[0] == gate.NOT_YET
    assert gate.verdict(_info(status="starting"), 0)[0] == gate.NOT_YET


def test_an_exited_session_ends_the_run():
    assert gate.verdict(_info(status="exited", exited_at="2026-11-09T00:00:00+00:00"), 600)[0] == 0


def test_the_deadline_passes_whatever_the_session_is_doing():
    old = (datetime.now(timezone.utc) - timedelta(seconds=9000)).isoformat()
    code, line = gate.verdict(_info(status="busy", created_at=old), 600, deadline=8100)
    assert code == gate.IDLE and "deadline" in line
    young = datetime.now(timezone.utc).isoformat()
    assert gate.verdict(_info(status="busy", created_at=young), 600, deadline=8100)[0] == 1


def test_an_older_daemon_cannot_tell_but_its_deadline_still_ends_the_run():
    """A daemon without ``idle_for`` is 2, never 0 -- and the deadline, read
    off ``created_at`` that every daemon reports, still passes."""
    info = _info()
    del info["idle_for"]
    assert gate.verdict(info, 600)[0] == gate.CANNOT_TELL == 2
    info["created_at"] = (datetime.now(timezone.utc) - timedelta(seconds=9000)).isoformat()
    assert gate.verdict(info, 600, deadline=8100)[0] == 0


def test_an_unreadable_record_cannot_tell():
    assert gate.verdict(None, 600)[0] == 2
    assert gate.verdict({}, 600)[0] == 2
    assert gate.verdict(_info(idle_for="soon"), 600)[0] == 2


class _Client:
    def __init__(self, answer):
        self.answer = answer
        self.paths = []

    def get(self, path):
        self.paths.append(path)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_main_reads_the_session_the_probe_runs_as(monkeypatch, capsys):
    monkeypatch.setenv("CLAUNCH_SESSION", "job-1")
    client = _Client(_info(idle_for=700.0))
    assert gate.main(["--for", "600"], client=client) == 0
    assert client.paths == ["/api/sessions/job-1"]


def test_main_without_a_session_or_a_daemon_answer_cannot_tell(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    assert gate.main(["--for", "600"], client=_Client(_info())) == 2
    assert gate.main(["--for", "600", "--session", "x"],
                     client=_Client(RuntimeError("no session named 'x'"))) == 2


def test_the_gate_is_registered_for_every_repository():
    assert cli_gate.GATES["session-idle"] == "session_idle"
    assert (ROOT / "tools" / "session_idle.py").is_file()


# --------------------------------------------------------------------------- #
# the daemon's idle judgement on a real parked pi session
# --------------------------------------------------------------------------- #
def _parked_pi(tmp_path, monkeypatch, now):
    from claude_launcher.daemon import session as session_mod

    monkeypatch.setattr(session_mod.time, "monotonic", lambda: now[0])
    s = Session(SessionDef(name="job-pi", harness="pi", cwd=str(tmp_path)),
                idle_threshold=2, scrollback=20)
    monkeypatch.setattr(s, "is_focused", lambda: False)
    assert not s.background_render
    return s


def _close(s):
    s._feeder.close()
    s._log.close()


def _idle_record(s):
    """What ``GET /api/sessions/<name>`` hands the gate, minus the rest."""
    return {"status": s.status(), "idle_for": s.idle_since(), "exited_at": None,
            "created_at": datetime.now(timezone.utc).isoformat()}


def test_a_long_silent_tool_call_is_not_idle(home, tmp_path, monkeypatch):
    """pi keeps its working spinner on from turn_start to agent_end, tool
    calls included, redrawn every 80ms. A tool call that prints nothing for
    700 seconds therefore still writes bytes, and the session is not idle --
    the gate with ``--for 600`` keeps the run waiting."""
    async def run():
        now = [100.0]
        s = _parked_pi(tmp_path, monkeypatch, now)
        try:
            s._on_output(b"$ analysing the document\r\n")
            frames = int(700 / SPINNER)
            for i in range(frames):
                now[0] += SPINNER
                s._on_output(("\x1b[25;4H" + SPINNER_FRAMES[i % 10]).encode("utf-8"))
                if i % 1000 == 0:
                    assert gate.verdict(_idle_record(s), 600)[0] == gate.NOT_YET
            assert gate.verdict(_idle_record(s), 600)[0] == gate.NOT_YET
            assert s.info()["idle_for"] is None
            # agent_end: the spinner stops and the screen goes still.
            now[0] += 600
            assert s.info()["idle_for"] == pytest.approx(600)
            assert gate.verdict(_idle_record(s), 600)[0] == gate.IDLE
        finally:
            _close(s)
    asyncio.run(run())


def test_a_retyped_correction_restarts_the_idle_count(home, tmp_path, monkeypatch):
    """A rejected submission: the session ends its turn, and some time later
    the server types a correction. The session answers it on screen, so the
    count starts again from that output, not from the first turn's end."""
    async def run():
        now = [100.0]
        s = _parked_pi(tmp_path, monkeypatch, now)
        try:
            s._on_output(b"submitted; turn ended\r\n")
            now[0] += 500
            assert gate.verdict(_idle_record(s), 600)[0] == gate.NOT_YET
            s._on_output(b"> REJECTED: field 'unresolved' is missing\r\n")  # the retype, echoed
            now[0] += 500
            assert s.idle_since() == pytest.approx(500)
            assert gate.verdict(_idle_record(s), 600)[0] == gate.NOT_YET
            now[0] += 100
            assert gate.verdict(_idle_record(s), 600)[0] == gate.IDLE
        finally:
            _close(s)
    asyncio.run(run())


def test_a_session_that_has_not_written_yet_is_not_idle(home, tmp_path, monkeypatch):
    async def run():
        now = [100.0]
        s = _parked_pi(tmp_path, monkeypatch, now)
        try:
            now[0] += 5000
            assert gate.verdict(_idle_record(s), 600)[0] == gate.NOT_YET
        finally:
            _close(s)
    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the definition and the run
# --------------------------------------------------------------------------- #
def _wait():
    """The idle watch: the ``idle`` branch of the awaiting-submission race
    (claunch-l0pak) -- its own loop around the session-idle wait."""
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    race = doc["body"]["timeout"]["do"]["loop"]["do"]["seq"][0]
    assert race["par"]["settle"] == "race"
    loop = race["par"]["branches"]["idle"]["loop"]
    return doc, loop, loop["do"]["seq"][0]


def test_the_definition_has_nothing_for_an_agent_to_do():
    chart = _chart()
    assert onboard.chart_is_passive(chart)
    doc, _loop, wait = _wait()
    assert doc["default_role"] == "analyst"
    assert doc["inputs"]["idle_seconds"]["default"] == 600
    assert doc["inputs"]["deadline_seconds"]["default"] == 8100
    assert wait["wait"]["probe"][:3] == ["claunch", "gate", "session-idle"]


def test_an_undecidable_watch_stays_inside_its_caps():
    """Undecidable loops back. One lap is poll x undecided_max seconds; the
    outer timeout must end the run before the loop reaches its own max (a
    loop at max waits for a person), and the deadline input must fit inside
    the outer timeout."""
    doc, loop, wait = _wait()
    lap = wait["wait"]["poll"] * wait["wait"]["undecided_max"]
    outer = doc["body"]["timeout"]["seconds"]
    assert outer / lap < loop["max"]
    assert doc["inputs"]["deadline_seconds"]["default"] < outer
    on = wait.get("on", wait.get(True))
    assert on == {"undecidable": {"continue": "idle-watch"}}


def _start(tmp_path):
    runtime.start(_chart(), cwd=str(tmp_path), scope=SCOPE, inputs={}, now=T0)


def _tick(tmp_path, at, runner):
    runtime.wait_tick(at, runner, cwd=str(tmp_path), scope=SCOPE)


def _status(tmp_path, at):
    # ``now`` pinned: the wall clock is far past T0 + the outer timeout.
    return runtime.status(cwd=str(tmp_path), scope=SCOPE, now=at, tick=False)


def test_the_run_is_done_once_the_probe_says_idle(tmp_path):
    _start(tmp_path)
    seen = []
    answers = iter([1, 1, 0])

    def runner(probe, cwd, *args, env=None, **kwargs):
        seen.append((list(probe), dict(env or {})))
        return (next(answers), "")

    for i in range(1, 4):
        payload = _status(tmp_path, T0 + 31 * i - 1)
        assert payload["status"] == "running"
        assert not cflow2_clock._waits_on_driver(payload), "the run must never wait on its driver"
        _tick(tmp_path, T0 + 31 * i, runner)
    assert _status(tmp_path, T0 + 100)["status"] == "done"
    probe, env = seen[0]
    expanded = runtime.expand_argv(probe, env)
    assert expanded == ["claunch", "gate", "session-idle", "--for", "600", "--deadline", "8100"]


def test_an_undecidable_probe_keeps_the_run_watching(tmp_path):
    _start(tmp_path)

    def runner(probe, cwd, *args, env=None, **kwargs):
        return (2, "cannot tell")

    for i in range(1, 12):
        _tick(tmp_path, T0 + 31 * i, runner)
    payload = _status(tmp_path, T0 + 31 * 12)
    assert payload["status"] == "running"
    assert payload.get("waits"), "still watching"
    assert not cflow2_clock._waits_on_driver(payload)


# --------------------------------------------------------------------------- #
# onboarding and the v1 name
# --------------------------------------------------------------------------- #
def test_the_opening_of_a_passive_run_does_not_send_the_agent_to_flow_status():
    text = onboard._identity_block(
        mesh="", handle="", workflow="gds-job-v2", scope=SCOPE, harness="claude",
        workflow_version=2, passive=True)
    assert "do not call flow_* tools" in text
    assert "flow_status, then" not in text
    driven = onboard._identity_block(
        mesh="", handle="", workflow="improv-worker-v2", scope=SCOPE, harness="claude",
        workflow_version=2)
    assert "flow_status, then" in driven


def test_only_the_v2_name_is_terminalless():
    assert "gds-job-v2" in beads.TERMINALLESS_WORKFLOWS
    assert "gds-job" not in beads.TERMINALLESS_WORKFLOWS      # removed, claunch-7jmeg


def test_the_v1_definition_is_gone_and_carries_no_deprecation_notice():
    """claunch-7jmeg: the v1 gds-job was removed once gds6 moved to v2.

    The name is no longer bundled, so a request for it fails like any other
    unknown workflow instead of starting with a notice.
    """
    from claude_launcher.cflow import state as sstate

    assert "gds-job" not in dict(sstate.bundled_workflows())
    assert "gds-job" not in api.DEPRECATED_WORKFLOWS
    assert api.deprecated_workflow_notice("gds-job", 1) is None
    assert api.deprecated_workflow_notice("gds-job-v2", 2) is None
    assert api.deprecated_workflow_notice("improv-worker", 1) is None


# --------------------------------------------------------------------------- #
# submission outcomes (claunch-l0pak): succeeded -> finish -> end, exhausted ->
# an optional user gate "extend the submission budget" that times out to end
# --------------------------------------------------------------------------- #
def _set(tmp_path, status, at):
    """What the gds6 server sends: POST /api/cflow2/collection as a person."""
    runtime.collection_op("set", "submission", cwd=str(tmp_path), scope=SCOPE,
                          principal="person", session=runtime.CALLER_USER,
                          key="job", fields={"status": status}, now=at)


def _record(tmp_path, at):
    payload = _status(tmp_path, at)
    items = payload["collections"]["submission"]["items"]
    assert len(items) == 1 and items[0]["job"] == "job"
    return items[0]


def _busy(probe, cwd, *args, env=None, **kwargs):
    return (1, "busy")


def _idle(probe, cwd, *args, env=None, **kwargs):
    return (0, "idle")


def _waiting(payload):
    return sorted(str(w["node"]).rsplit("/", 1)[-1] for w in payload.get("waits") or [])


def _gate(payload):
    return [c for c in payload.get("choices") or [] if c.get("label") == "budget-extend"]


def test_the_run_seeds_one_pending_submission_record(tmp_path):
    _start(tmp_path)
    assert _record(tmp_path, T0 + 1)["status"] == "pending"


def test_a_succeeded_submission_finishes_then_ends(tmp_path):
    _start(tmp_path)
    _tick(tmp_path, T0 + 31, _busy)
    _set(tmp_path, "succeeded", T0 + 40)
    _tick(tmp_path, T0 + 41, _busy)
    payload = _status(tmp_path, T0 + 42)
    assert payload["status"] == "running"
    assert _waiting(payload) == ["finish"]
    assert not cflow2_clock._waits_on_driver(payload)
    seen = []

    def runner(probe, cwd, *args, env=None, **kwargs):
        seen.append(runtime.expand_argv(probe, env))
        return (0, "idle")

    _tick(tmp_path, T0 + 60, runner)
    assert _status(tmp_path, T0 + 61)["status"] == "done"
    assert seen[0][:5] == ["claunch", "gate", "session-idle", "--for", "60"]


def test_a_finish_that_never_goes_idle_ends_at_its_cap(tmp_path):
    _start(tmp_path)
    _set(tmp_path, "succeeded", T0 + 5)
    _tick(tmp_path, T0 + 6, _busy)
    for at in range(20, 900, 15):
        _tick(tmp_path, T0 + at, _busy)
    _tick(tmp_path, T0 + 910, _busy)
    assert _status(tmp_path, T0 + 911)["status"] == "done"


def test_an_exhausted_budget_opens_an_optional_user_gate(tmp_path):
    _start(tmp_path)
    _set(tmp_path, "exhausted", T0 + 5)
    _tick(tmp_path, T0 + 6, _busy)
    payload = _status(tmp_path, T0 + 7)
    gate_ = _gate(payload)
    assert gate_, payload.get("choices")
    assert gate_[0]["chooser"] == "user"
    assert gate_[0]["optional"] is True
    assert {o["name"] for o in gate_[0]["options"]} == {"extend", "end"}
    assert not cflow2_clock._waits_on_driver(payload)
    # the idle probe does not run while the gate is open: an idle agent after
    # its last rejected submission does not end the run under the gate.
    assert _waiting(payload) == ["budget-expire"]


def test_an_unanswered_gate_ends_the_run(tmp_path):
    _start(tmp_path)
    _set(tmp_path, "exhausted", T0 + 5)
    _tick(tmp_path, T0 + 6, _idle)
    _tick(tmp_path, T0 + 1000, _idle)
    assert _status(tmp_path, T0 + 1001)["status"] == "running"
    _tick(tmp_path, T0 + 6 + 1801, _idle)
    assert _status(tmp_path, T0 + 6 + 1802)["status"] == "done"


def test_end_on_the_gate_ends_the_run(tmp_path):
    _start(tmp_path)
    _set(tmp_path, "exhausted", T0 + 5)
    _tick(tmp_path, T0 + 6, _busy)
    runtime.select("budget-extend", "end", "no", caller=runtime.CALLER_USER,
                   cwd=str(tmp_path), scope=SCOPE, now=T0 + 10)
    assert _status(tmp_path, T0 + 11)["status"] == "done"


def test_extend_waits_for_the_server_then_submits_again_and_succeeds(tmp_path):
    _start(tmp_path)
    _set(tmp_path, "exhausted", T0 + 5)
    _tick(tmp_path, T0 + 6, _busy)
    runtime.select("budget-extend", "extend", "more", caller=runtime.CALLER_USER,
                   cwd=str(tmp_path), scope=SCOPE, now=T0 + 100)
    # what the gds6 server reads on its heartbeat
    assert _record(tmp_path, T0 + 101)["status"] == "extend_requested"
    payload = _status(tmp_path, T0 + 102)
    assert _waiting(payload) == ["extend-ack"]
    # the server raised the budget and typed the resume order, then acks
    _set(tmp_path, "pending", T0 + 130)
    _tick(tmp_path, T0 + 131, _busy)
    payload = _status(tmp_path, T0 + 132)
    assert payload["status"] == "running"
    assert _waiting(payload) == ["session-idle", "submission-result"]
    _set(tmp_path, "succeeded", T0 + 400)
    _tick(tmp_path, T0 + 401, _busy)
    _tick(tmp_path, T0 + 420, _idle)
    assert _status(tmp_path, T0 + 421)["status"] == "done"


def test_an_extend_the_server_never_acks_ends_the_run(tmp_path):
    _start(tmp_path)
    _set(tmp_path, "exhausted", T0 + 5)
    _tick(tmp_path, T0 + 6, _busy)
    runtime.select("budget-extend", "extend", "more", caller=runtime.CALLER_USER,
                   cwd=str(tmp_path), scope=SCOPE, now=T0 + 100)
    _tick(tmp_path, T0 + 100 + 601, _busy)
    assert _status(tmp_path, T0 + 100 + 602)["status"] == "done"


def test_the_idle_path_still_ends_the_run_with_no_submission_signal(tmp_path):
    _start(tmp_path)
    _tick(tmp_path, T0 + 31, _busy)
    assert _status(tmp_path, T0 + 32)["status"] == "running"
    _tick(tmp_path, T0 + 62, _idle)
    assert _status(tmp_path, T0 + 63)["status"] == "done"
    assert _record(tmp_path, T0 + 64)["status"] == "pending"


def test_the_agent_cannot_pick_the_gate(tmp_path):
    _start(tmp_path)
    _set(tmp_path, "exhausted", T0 + 5)
    _tick(tmp_path, T0 + 6, _busy)
    with pytest.raises(Exception):
        runtime.select("budget-extend", "extend", "me", caller=runtime.CALLER_AGENT,
                       cwd=str(tmp_path), scope=SCOPE, now=T0 + 10)


def test_only_the_server_side_sets_the_outcome(tmp_path):
    """The driver cannot claim a success; the person (the gds6 server over
    HTTP) cannot claim an extension the gate did not grant."""
    _start(tmp_path)
    with pytest.raises(Exception):
        runtime.collection_op("set", "submission", cwd=str(tmp_path), scope=SCOPE,
                              principal="driver", session=SCOPE, key="job",
                              fields={"status": "succeeded"}, now=T0 + 5)
    with pytest.raises(Exception):
        _set(tmp_path, "extend_requested", T0 + 6)


# --------------------------------------------------------------------------- #
# the HTTP contract the gds6 server uses (claunch-l0pak CONTRACT)
# --------------------------------------------------------------------------- #
def _http(fn):
    import time as _time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.manager import SessionManager

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
        app = api.build_app(mgr, "sekrit", started_at=_time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            return await fn(client, {"Authorization": "Bearer sekrit"})
        finally:
            await client.close()

    return asyncio.run(run())


def test_the_server_signals_reads_and_acks_over_http(tmp_path, monkeypatch):
    """exhausted over POST /api/cflow2/collection; the person's extend on
    POST /api/cflow2/select types nothing into the job session; the server
    reads extend_requested off GET /api/cflow2/run and acks with pending."""
    nudged = []

    async def spy(*args, **kwargs):
        nudged.append(args)
        return ["job-abc"]

    monkeypatch.setattr(api, "_nudge_sessions", spy)
    runtime.start(_chart(), cwd=str(tmp_path), scope=SCOPE, inputs={})
    cwd = str(tmp_path)

    async def go(client, bearer):
        async def record():
            doc = await (await client.get(f"/api/cflow2/run?cwd={cwd}&scope={SCOPE}",
                                          headers=bearer)).json()
            items = doc["collections"]["submission"]["items"]
            assert len(items) == 1 and items[0]["job"] == "job"
            return items[0]

        async def set_status(status):
            return await client.post("/api/cflow2/collection", headers=bearer, json={
                "cwd": cwd, "scope": SCOPE, "op": "set", "collection": "submission",
                "key": "job", "fields": {"status": status}})

        assert (await record())["status"] == "pending"
        assert (await set_status("exhausted")).status == 200
        runtime.wait_tick(None, _busy, cwd=cwd, scope=SCOPE)
        resp = await client.post("/api/cflow2/select", headers=bearer, json={
            "cwd": cwd, "scope": SCOPE, "node": "budget-extend", "option": "extend",
            "reason": "the user pressed it"})
        assert resp.status == 200, await resp.text()
        assert (await resp.json())["nudge_scheduled_sessions"] == []
        assert (await record())["status"] == "extend_requested"
        assert (await set_status("pending")).status == 200
        runtime.wait_tick(None, _busy, cwd=cwd, scope=SCOPE)
        assert (await set_status("succeeded")).status == 200
        runtime.wait_tick(time.time() + 20, _idle, cwd=cwd, scope=SCOPE)
        # a person cannot grant an extension the gate did not
        assert (await set_status("extend_requested")).status >= 400

    _http(go)
    assert nudged == []
    assert runtime.status(cwd=str(tmp_path), scope=SCOPE, tick=False)["status"] == "done"


def test_a_pick_on_a_run_with_driver_work_still_nudges(tmp_path, monkeypatch):
    nudged = []

    async def spy(*args, **kwargs):
        nudged.append(args)
        return []

    monkeypatch.setattr(api, "_nudge_sessions", spy)
    chart = frontend.compile_text("""cflow: 2
name: picked
nodes:
  after: {prompt: A}
body:
  seq:
    - id: gate
      choose:
        chooser: user
        prompt: pick
        options: {go: {description: go, then: after}}
""")
    assert not onboard.chart_is_passive(chart)
    runtime.start(chart, cwd=str(tmp_path), scope=SCOPE, inputs={})

    async def go(client, bearer):
        resp = await client.post("/api/cflow2/select", headers=bearer, json={
            "cwd": str(tmp_path), "scope": SCOPE, "node": "gate", "option": "go"})
        assert resp.status == 200, await resp.text()

    _http(go)
    assert len(nudged) == 1


def test_a_user_gate_alone_keeps_a_chart_passive():
    chart = frontend.compile_text("""cflow: 2
name: gated
body:
  choose:
    chooser: user
    prompt: pick
    options: {go: {description: go, then: end}}
""")
    assert onboard.chart_is_passive(chart)
    agent = frontend.compile_text("""cflow: 2
name: agent-gated
body:
  choose:
    prompt: pick
    options: {go: {description: go, then: end}}
""")
    assert not onboard.chart_is_passive(agent)


def test_an_extend_picked_late_is_not_cut_by_the_gate_timer(tmp_path):
    """The gate's 1800 seconds stop once extend is picked: an extend at
    1790s still has the full ack window."""
    _start(tmp_path)
    _set(tmp_path, "exhausted", T0 + 5)
    _tick(tmp_path, T0 + 6, _busy)
    runtime.select("budget-extend", "extend", "late", caller=runtime.CALLER_USER,
                   cwd=str(tmp_path), scope=SCOPE, now=T0 + 6 + 1790)
    _tick(tmp_path, T0 + 6 + 1850, _busy)
    payload = _status(tmp_path, T0 + 6 + 1851)
    assert payload["status"] == "running"
    assert _waiting(payload) == ["extend-ack"]
    _set(tmp_path, "pending", T0 + 6 + 1900)
    _tick(tmp_path, T0 + 6 + 1901, _busy)
    assert _waiting(_status(tmp_path, T0 + 6 + 1902)) == ["session-idle", "submission-result"]


def test_a_person_command_types_no_nudge_into_a_passive_run(tmp_path):
    """``claunch cflow2 select`` and a parent's flow_select on the child
    wake the driver through ``asks.nudge_driver``: a job session's run is
    passive, so nothing is typed; a run with driver work still is."""
    from claude_launcher.cflow2 import asks

    typed = []

    def spy(driver, message, cwd):
        typed.append(driver)
        return [driver]

    runtime.start(_chart(), cwd=str(tmp_path), scope=SCOPE, inputs={})
    assert asks.nudge_driver("call flow_status", cwd=str(tmp_path), scope=SCOPE,
                             nudge_fn=spy) is None
    assert typed == []
    other = tmp_path / "other"
    other.mkdir()
    chart = frontend.compile_text("""cflow: 2
name: driven
nodes:
  a: {prompt: A}
body: a
""")
    runtime.start(chart, cwd=str(other), scope=SCOPE, inputs={})
    # the driver both runs name is the session that started them (here the
    # test's CLAUNCH_SESSION); only the driven run is typed into.
    assert asks.nudge_driver("call flow_status", cwd=str(other), scope=SCOPE,
                             nudge_fn=spy)
    assert len(typed) == 1
