"""The daemon's shared cflow2 run index (claunch-gq6pq): how often a run is
checked by the state of the session that drives it, the daemon's own writes
reaching the index at once, and merge_status.leader_runs reading through it.

The per-pass caching itself (one read per run per pass, re-read on a write,
stat identity) is pinned by tests/test_run_event_clock_index.py, which runs
the same class without tiers.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from claude_launcher.cflow2 import store as cflow2_store
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import cflow_clock, merge_status, run_index

from test_run_event_clock_index import _report, _start


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _status(index, cwd, scope):
    [slot] = [s for s in index.slots(cwd) if cflow2_store.session_of(s.scope) == scope]
    return slot


def _record(**fields):
    base = dict(archived_at=None, exited=False, held_at=None, delayed_at=None,
                failed_at=None, paused_at=None)
    base.update(fields)
    return SimpleNamespace(**base)


@pytest.fixture
def run(tmp_path, monkeypatch):
    # Old files are identified by their stat alone, as on a quiet daemon.
    monkeypatch.setattr(cflow_clock, "_RACY_NS", -1)
    cwd = str(tmp_path)
    st = _start(cwd, "w0")
    return cwd, "w0", st


@pytest.mark.parametrize("tier,interval", [("rest", 300.0), ("frozen", 1800.0)])
def test_a_resting_run_is_not_checked_again_until_its_interval(run, tier, interval):
    cwd, scope, st = run
    clock = _Clock()
    index = cflow_clock._V2Index(tier_of=lambda s: tier, clock=clock)
    before = _status(index, cwd, scope)
    loads = index.loads
    _report(cwd, scope, st, "intake")          # a write the daemon was not told of
    clock.now += interval - 1
    assert _status(index, cwd, scope) is before and index.loads == loads
    assert index.skipped == 1
    clock.now += 2
    after = _status(index, cwd, scope)
    assert after is not before and index.loads == loads + 1


def test_a_live_run_is_checked_every_pass(run):
    cwd, scope, st = run
    index = cflow_clock._V2Index(tier_of=lambda s: "live", clock=_Clock())
    before = _status(index, cwd, scope)
    _report(cwd, scope, st, "intake")
    assert _status(index, cwd, scope) is not before


def test_a_session_that_changes_tier_is_checked_on_the_next_pass(run):
    cwd, scope, st = run
    tiers = {"w0": "frozen"}
    index = cflow_clock._V2Index(tier_of=lambda s: tiers["w0"], clock=_Clock())
    before = _status(index, cwd, scope)
    _report(cwd, scope, st, "intake")
    assert _status(index, cwd, scope) is before
    tiers["w0"] = "rest"
    assert _status(index, cwd, scope) is not before


def test_a_write_by_the_daemon_is_read_on_the_next_pass_whatever_the_tier(run):
    cwd, scope, st = run
    manager = SimpleNamespace(_sessions={"w0": _record(exited=True)})   # killed
    index = run_index.install(manager)
    index.clock = _Clock()
    before = _status(index, cwd, scope)
    _report(cwd, scope, st, "intake")          # RunStore.commit tells the index
    after = _status(index, cwd, scope)
    assert after is not before
    # Read once; the next pass keeps it again.
    assert _status(index, cwd, scope) is after
    run_index.uninstall()
    assert index.invalidate not in cflow2_store._commit_listeners


def test_the_tier_follows_the_session_record():
    sessions = {
        "live": _record(),
        "held": _record(exited=True, held_at="t"),
        "delayed": _record(exited=True, held_at="t", delayed_at="t"),
        "paused": _record(exited=True, paused_at="t"),
        "failed": _record(exited=True, failed_at="t"),
        "killed": _record(exited=True),
        "gone": _record(exited=True, archived_at="t"),
    }
    tier = run_index.tier_of(SimpleNamespace(_sessions=sessions))
    assert {name: tier(name) for name in sessions} == {
        "live": "live", "held": "rest", "delayed": "live", "paused": "rest",
        "failed": "rest", "killed": "frozen", "gone": "frozen"}
    assert tier("nobody") == "live"
    assert tier("killed@another-daemon") == "live"


def test_a_directory_no_pass_asks_for_leaves_the_index(run):
    cwd, scope, _ = run
    clock = _Clock()
    index = cflow_clock._V2Index(clock=clock)
    index.by_driver([cwd])
    assert index._kept
    clock.now += cflow_clock.DIR_IDLE + 1
    index.by_driver([])
    assert not index._kept and not index._dirs


# ---- leader_runs through the index ------------------------------------------ #

LEADER = """
cflow: 2
name: improv-leader-v2
nodes:
  intake: {prompt: I}
body:
  seq:
    - intake
"""


def test_leader_runs_through_the_index_reads_only_the_asked_workflow(tmp_path, monkeypatch):
    monkeypatch.setattr(cflow_clock, "_RACY_NS", -1)
    cwd = str(tmp_path)
    _start(cwd, "lead", src=LEADER)
    _start(cwd, "w0")
    _start(cwd, "w1")
    without = {s: merge_status.leader_runs(cwd, s, workflow="improv-leader-v2")
               for s in ("lead", "w0", "w1")}

    manager = SimpleNamespace(_sessions={"lead": _record(), "w0": _record(exited=True),
                                         "w1": _record(exited=True)})
    index = run_index.install(manager)
    index.by_driver([cwd])                         # the index knows every run
    reads = []
    real = RunStore.load_state
    monkeypatch.setattr(RunStore, "load_state", lambda self: reads.append(self.scope) or real(self))
    cache: dict = {}
    through = {s: merge_status.leader_runs(cwd, s, cache, workflow="improv-leader-v2")
               for s in ("lead", "w0", "w1")}
    assert through == without
    assert [cflow2_store.session_of(v["scope"]) for v in through["lead"]] == ["lead"]
    assert not through["w0"] and not through["w1"]
    assert [cflow2_store.session_of(r) for r in reads] == ["lead"]


def test_leader_runs_without_the_index_reads_the_files(tmp_path):
    cwd = str(tmp_path)
    _start(cwd, "lead", src=LEADER)
    assert run_index.current() is None
    assert [cflow2_store.session_of(v["scope"]) for v in merge_status.leader_runs(
        cwd, "lead", workflow="improv-leader-v2")] == ["lead"]
