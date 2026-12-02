"""A run started outside any session is ticked by the daemon's clock
(claunch-miiov).

A CLI start in a plain shell names a driver no session record belongs to, so
the clock read the slot as nobody's: it never scanned the directory, and a
queued fork stayed queued until a session happened to stand there. The start
now leaves a driver marker in the slot (``.driver``) and the clock drives a
marked slot whose run is still live. These tests pin the three completion
criteria -- ticked on the first pass, taken up again after a restart, and gone
from the scan set once the run ends -- and the rule that an ended driver is
still nobody's.
"""

from __future__ import annotations

import argparse
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import cli_cflow2, daemon_client
from claude_launcher.cflow2 import frontend, runtime, store
from claude_launcher.daemon import cflow2_clock, gate_registry
from claude_launcher.daemon.manager import ManagerError

T0 = 1_000_000.0

SESSION = """
    nodes:
      after: {prompt: A}
      work: {prompt: W, calls: [probe], fork_calls: true}
    body: [work, after]
"""
SESSION_CAPS = {"session.spawn": True, "subagent.spawn": True, "mcp.claunch": True}

PROBE = textwrap.dedent("""
    cflow: 2
    name: probe
    kind: procedure
    forkable: true
    params:
      target: {type: str, required: true}
    returns:
      ok: {found: str}
    nodes:
      look: {prompt: "look at ${params.target}", returns: {ok: {found: str}}}
    body: [look]
""")

ADMIT = textwrap.dedent("""
    cflow: 2
    name: admit
    nodes:
      a: {prompt: A}
    body: a
""")


class FakeSession:
    def __init__(self, name, cwd, exited=False):
        self.sdef = SimpleNamespace(name=name, cwd=cwd)
        self.exited = exited
        self.held_at = None
        self.paused_at = None

    def queue_delivery(self, text):
        return True


class FakeManager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def list(self):
        return list(self.sessions.values())

    def get(self, name):
        if name not in self.sessions:
            # What the real registry raises (claunch-miiov review): a stub
            # raising KeyError hid a clock that only caught KeyError and so
            # refused every NAMED scope in production.
            raise ManagerError(f"no session named {name!r}")
        return self.sessions[name]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_DAEMON", raising=False)
    gate_registry.install(None)
    yield
    gate_registry.install(None)


def _clock(manager, **kw):
    kw.setdefault("probe_runner", None)
    kw.setdefault("threaded", False)
    return cflow2_clock.Cflow2Clock(manager, poll=5, **kw)


def _start(cwd, scope="s1", force=False):
    v2 = Path(cwd) / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True, exist_ok=True)
    (v2 / "probe.yaml").write_text(PROBE, encoding="utf-8")
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(SESSION))
    return runtime.start(chart, cwd=str(cwd), scope=scope, caps=SESSION_CAPS,
                         now=T0, force=force)


def _state(cwd, scope="s1"):
    return store.RunStore(str(cwd), scope).load_state()


def _queued_fork(cwd, scope="s1", now=T0 + 1):
    """A fork call queued on the run's ``work`` task (the issue's symptom)."""
    out = runtime.call("probe", "work", {"target": "w"}, cwd=str(cwd),
                       scope=scope, now=now)
    assert out["called"]["mode"] == "fork"
    assert _state(cwd, scope)["calls"]["c1"]["fork"]["status"] == "queued"
    return "c1"


def _mark(cwd, scope="s1", daemon=None, driver=None):
    """What the CLI leaves after a start outside any session."""
    slot = store.RunStore(str(cwd), scope)
    store.write_driver_marker(slot.dir, {
        "version": 1,
        "daemon": store.current_daemon() if daemon is None else daemon,
        "driver": store.session_of(slot.scope) if driver is None else driver,
        "started": store.utcnow(),
    })
    return slot


# -- 1. ticked on the first pass -------------------------------------------- #
def test_a_sessionless_run_admits_its_queued_fork_on_the_first_pass(tmp_path):
    """The issue's case: a fork call queued for a driver no session stands
    for. One pass decides it (inline -- there is no session to quick-fork)
    instead of leaving it queued forever."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _start(run_dir)
    _mark(run_dir)
    out = runtime.call("probe", "work", {"target": "w"}, cwd=str(run_dir),
                       scope="s1", now=T0 + 1)
    assert out["called"]["mode"] == "fork"
    assert _state(run_dir)["calls"]["c1"]["fork"]["status"] == "queued"

    clock = _clock(FakeManager())
    assert clock.owns("s1@main") is False, "no session record stands for the driver"
    assert str(run_dir) not in clock.cwds(), "nothing announced the directory yet"
    assert clock.take_cwd(str(run_dir)) is None, "the CLI's announcement is taken"

    clock.scan(now=T0 + 1)
    rec = _state(run_dir)["calls"]["c1"]
    assert rec["fork"]["status"] == "fallback", "the fork was still queued after a pass"
    assert "no live session" in str(rec.get("fallback", {}).get("cause") or "")


def test_the_marker_is_written_before_the_announcement(tmp_path, monkeypatch):
    """The CLI writes the marker before ``announce_slot``, which is what the
    daemon reads to take the directory: the marker must already be there."""
    project = tmp_path / "proj"
    (project / ".claunch" / "workflows" / "v2").mkdir(parents=True)
    (project / ".claunch" / "workflows" / "v2" / "admit.yaml").write_text(
        ADMIT, encoding="utf-8")
    monkeypatch.chdir(project)
    posts = []

    class Daemon:
        def post(self, path, body):
            # the marker is already on disk when the announcement arrives
            doc = store.driver_marker(store.RunStore(str(project), "s1").dir)
            posts.append((path, doc))
            return {"remembered": True, "why": ""}

    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: Daemon())
    assert run("start", "admit", "--scope", "s1") == 0
    assert [p for p, _ in posts] == ["/api/cflow2/slot"]
    doc = posts[0][1]
    assert doc and doc["daemon"] == store.current_daemon() and doc["driver"] == "s1"


def test_a_session_start_leaves_no_marker(tmp_path, monkeypatch):
    project = tmp_path / "proj"
    (project / ".claunch" / "workflows" / "v2").mkdir(parents=True)
    (project / ".claunch" / "workflows" / "v2" / "admit.yaml").write_text(
        ADMIT, encoding="utf-8")
    monkeypatch.chdir(project)
    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: None)
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    assert run("start", "admit", "--scope", "s9") == 0
    assert store.driver_marker(store.RunStore(str(project), "s9").dir) is None


# -- 2. taken up again after a daemon restart -------------------------------- #
def test_a_restarted_clock_takes_the_directory_up_again(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _start(run_dir)
    _mark(run_dir)
    _queued_fork(run_dir)
    first = _clock(FakeManager())
    assert first.take_cwd(str(run_dir)) is None, "the announcement is taken"
    assert str(run_dir) in first.cwds()

    # a restart is a fresh clock over the same launcher home: no memory of the
    # set, only what the previous clock wrote down
    reborn = _clock(FakeManager())
    reborn._seed_extra_cwds()
    assert str(run_dir) in reborn.cwds()
    reborn.scan(now=T0 + 1)
    rec = _state(run_dir)["calls"]["c1"]
    assert rec["fork"]["status"] == "fallback", "the restarted clock did not tick the slot"


# -- 3. gone from the scan set once the run ends ----------------------------- #
def test_a_finished_run_leaves_the_scan_set_on_the_next_pass(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _start(run_dir)
    slot = _mark(run_dir)
    clock = _clock(FakeManager())
    assert clock.take_cwd(str(run_dir)) is None
    assert str(run_dir) in clock.cwds()

    runtime.abort("test: the run ended", cwd=str(run_dir), scope="s1", now=T0 + 1)

    assert str(run_dir) not in clock.cwds(), "the directory stayed in the scan set"
    assert str(run_dir) not in clock.extra_cwds
    assert store.driver_marker(slot.dir) is None, "the marker outlived the run"
    assert clock._drives(str(run_dir), "s1@main") is False, "a finished run is not ticked"


# -- rules that must not move ------------------------------------------------ #
def test_an_ended_driver_keeps_its_run_untouched(tmp_path):
    """The marker only speaks for a driver with no session record at all: a
    session that ended keeps the rule it had (nobody ticks its run until it
    comes back), so the marker cannot resurrect a finished driver's run."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _start(run_dir)
    _mark(run_dir)
    clock = _clock(FakeManager(FakeSession("s1", str(run_dir), exited=True)))
    assert clock.owns("s1@main") is False
    assert clock._sessionless(str(run_dir), "s1@main") is False
    assert clock._drives(str(run_dir), "s1@main") is False


def test_a_named_scope_with_no_record_is_driven_like_the_issue_case(tmp_path):
    """The issue's real shape: ``--scope s7458-l@<branch>`` names a driver no
    record belongs to, and the registry answers that with ManagerError. The
    marker must carry it -- catching only KeyError left every named scope
    refused in production while the KeyError stub stayed green."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _start(run_dir, scope="s7458-l")
    _mark(run_dir, scope="s7458-l", driver="s7458-l")
    _queued_fork(run_dir, scope="s7458-l")

    class Registry(FakeManager):
        def get(self, name):
            raise ManagerError(f"no session named {name!r}")

    clock = _clock(Registry())
    assert clock.owns("s7458-l@main") is False
    assert clock._sessionless(str(run_dir), "s7458-l@main") is True
    assert clock.take_cwd(str(run_dir)) is None, "the start's announcement is accepted"
    clock.scan(now=T0 + 1)
    rec = _state(run_dir, "s7458-l")["calls"]["c1"]
    assert rec["fork"]["status"] == "fallback", "a named scope was not ticked"


def test_the_stub_raises_what_the_registry_raises():
    """Pins the review's finding: the fixture must not drift back to KeyError."""
    with pytest.raises(ManagerError):
        FakeManager().get("nobody")


def test_a_manager_that_breaks_another_way_claims_nothing(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _start(run_dir)
    _mark(run_dir)

    class Broken(FakeManager):
        def get(self, name):
            raise RuntimeError("registry is down")

    clock = _clock(Broken())
    assert clock._sessionless(str(run_dir), "s1@main") is False


def test_a_marker_naming_another_daemon_is_not_honored(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _start(run_dir)
    _mark(run_dir, daemon="some-other-daemon")
    clock = _clock(FakeManager())
    assert clock._drives(str(run_dir), "s1@main") is False
    assert clock.take_cwd(str(run_dir)) is not None


def test_a_new_start_clears_the_previous_marker(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _start(run_dir)
    slot = _mark(run_dir)
    _start(run_dir, force=True)  # a sessionless start replaces the run
    assert store.driver_marker(slot.dir) is None, "the old marker survived a new start"


# -- the CLI harness used by the two start tests ----------------------------- #
def run(*argv):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    cli_cflow2.register(sub)
    args = parser.parse_args(["cflow2", *argv])
    return args.func(args)
