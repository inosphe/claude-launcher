"""A round whose code lives in another repository's checkout, and the two
places that could not see it (gds6-4f38, gds6-msg4).

Both were measured on run ``20261109-092719-40e846`` (session ``s6900``,
run slot keyed to the gds6 tree, branch living in a claunch worktree):

* ``claunch gate landing-target`` read the run's ``inputs.relation`` from the
  directory the caller stood in. Called from the worktree -- or from a gate
  path that hands the session's own checkout -- the run was not there, the
  relation came back ``''`` and the probe answered exit 2 (``cannot tell``)
  for a run whose inputs plainly said ``stacked``. The slot names the run;
  the caller's directory does not.

* The probe the landed-wait polls answered "not yet" (exit 1) 122 times over
  15 hours and none of those polls left a line anywhere. The journal held the
  ``waiting`` record and then nothing until a person moved the run. The
  verdict that *ends* a wait was journaled; the one that says "still not
  yet" was not.
"""

from __future__ import annotations

import types

import pytest

from claude_launcher.cflow2 import runtime
from claude_launcher.daemon import api

AUTH = {"Authorization": "Bearer sekrit"}


class _Store:
    def __init__(self, state):
        self._state = state

    def exists(self):
        return True

    def load_state(self):
        return self._state


class _Missing:
    def exists(self):
        return False

    def load_state(self):  # pragma: no cover - never reached
        raise AssertionError("a missing run is not loaded")


class _Session:
    def __init__(self, cwd):
        self.sdef = types.SimpleNamespace(cwd=cwd)


class _Manager:
    """Only ``get`` is read by the code under test."""

    def __init__(self, sessions):
        self._sessions = sessions

    def get(self, name):
        if name not in self._sessions:
            raise KeyError(name)
        return _Session(self._sessions[name])


def _patch_stores(monkeypatch, by_dir):
    monkeypatch.setattr(api.cflow2_store, "RunStore",
                        lambda cwd, scope: by_dir.get(cwd) or _Missing())


def _run_state(relation="stacked"):
    return {"data": {"inputs": {"relation": relation}}}


def test_the_relation_is_read_from_the_slots_directory(tmp_path, monkeypatch):
    """The caller stands in another repository's worktree; the run is in the
    session's own tree. Before the fix this answered '' and the gate rendered
    exit 2."""
    run_dir = str(tmp_path / "run")
    caller = str(tmp_path / "caller")
    _patch_stores(monkeypatch, {run_dir: _Store(_run_state("stacked"))})
    manager = _Manager({"s6900": run_dir})
    assert api._run_relation(caller, "s6900@main", manager) == "stacked"


def test_without_a_manager_the_caller_directory_is_all_there_is(tmp_path, monkeypatch):
    """A caller outside the daemon keeps the old answer: nothing is invented
    from a directory it cannot name."""
    _patch_stores(monkeypatch, {})
    assert api._run_relation(str(tmp_path / "caller"), "s6900@main") == ""


def test_the_callers_directory_still_wins_when_it_holds_the_run(tmp_path, monkeypatch):
    """The fallback is additive: a probe run from the run's own directory
    reads it there, before the session's spawn directory is tried."""
    caller = str(tmp_path / "run")
    other = str(tmp_path / "other")
    _patch_stores(monkeypatch, {
        caller: _Store(_run_state("independent")),
        other: _Store(_run_state("stacked")),
    })
    manager = _Manager({"s6900": other})
    assert api._run_relation(caller, "s6900@main", manager) == "independent"


def test_a_run_with_no_relation_says_so_rather_than_falling_through(tmp_path, monkeypatch):
    """An empty relation is the run's own answer; the next directory must not
    answer for it."""
    run_dir = str(tmp_path / "run")
    other = str(tmp_path / "other")
    _patch_stores(monkeypatch, {
        run_dir: _Store({"data": {"inputs": {}}}),
        other: _Store(_run_state("stacked")),
    })
    manager = _Manager({"s6900": other})
    assert api._run_relation(run_dir, "s6900@main", manager) == ""


class _EmittingRun:
    def __init__(self):
        self.events = []

    def emit(self, event, **fields):
        self.events.append({"event": event, **fields})


NODE = types.SimpleNamespace(id="round/land/await-landing.landed.0/landed-wait")


def test_a_probe_that_is_still_not_yet_says_so():
    r = _EmittingRun()
    frame = {"polls": 1}
    runtime._note_waiting(r, "w@1", NODE, frame, 1,
                          "not yet: origin/master does not contain 0b27d7f8e")
    assert [e["event"] for e in r.events] == ["probe_waiting"]
    ev = r.events[0]
    assert ev["exit"] == 1 and ev["polls"] == 1
    assert "does not contain" in ev["output"]
    assert ev["instance"] == "w@1"


def test_the_same_answer_is_not_one_line_per_poll():
    """1440 polls in a 24-hour window at a 60-second poll; the journal gets
    one line per answer change plus a heartbeat, not one per poll."""
    r = _EmittingRun()
    frame = {"polls": 1}
    for polls in range(1, runtime.PROBE_WAITING_EVERY):
        frame["polls"] = polls
        runtime._note_waiting(r, "w@1", NODE, frame, 1, "not yet: same answer")
    assert len(r.events) == 1
    frame["polls"] = runtime.PROBE_WAITING_EVERY
    runtime._note_waiting(r, "w@1", NODE, frame, 1, "not yet: same answer")
    assert len(r.events) == 2


def test_a_changed_answer_is_a_new_line():
    r = _EmittingRun()
    frame = {"polls": 1}
    runtime._note_waiting(r, "w@1", NODE, frame, 1, "not yet: repository A")
    frame["polls"] = 2
    runtime._note_waiting(r, "w@1", NODE, frame, 1, "not yet: repository B")
    assert [e["output"] for e in r.events] == [
        "not yet: repository A", "not yet: repository B"]
