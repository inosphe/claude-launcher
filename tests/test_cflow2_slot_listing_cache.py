"""The clock keeps a directory's slot listing and each slot's driver marker
while their directories keep their stat (claunch-lrt95.8.1).

The dashboard's rail polls ``Cflow2Clock.slot_pairs(None)`` every couple of
seconds. Each poll listed every slot of every scanned directory (two or three
stats per slot) and opened every unowned slot's driver marker, for the same
answer: 0.13-0.15 s of CPU per poll over 28 directories and 2,307 slots in a
replay of the live run tree. These tests pin that a warm poll lists nothing
and opens no marker, and that the cached answer equals a fresh clock's after
every kind of change the cache must notice.
"""

from __future__ import annotations

import os
import shutil
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher.cflow2 import frontend, runtime, store
from claude_launcher.daemon import cflow2_clock, gate_registry
from claude_launcher.daemon.manager import ManagerError

CHART = textwrap.dedent("""
    cflow: 2
    name: t
    nodes:
      a: {prompt: A}
    body: a
""")


class FakeSession:
    def __init__(self, name, cwd):
        self.sdef = SimpleNamespace(name=name, cwd=cwd)
        self.exited = False
        self.held_at = None
        self.paused_at = None


class FakeManager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def list(self):
        return list(self.sessions.values())

    def get(self, name):
        if name not in self.sessions:
            raise ManagerError(f"no session named {name!r}")
        return self.sessions[name]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_DAEMON", raising=False)
    gate_registry.install(None)
    yield
    gate_registry.install(None)


def _start(cwd, scope):
    return runtime.start(frontend.compile_text(CHART), cwd=str(cwd), scope=scope, caps={})


def _age(*dirs: Path) -> None:
    """Move ``runs/`` and every slot directory under ``dirs`` out of the racy
    margin, as a tree nobody wrote in the last seconds is."""
    old = time.time() - 30
    for d in dirs:
        runs = Path(d) / store.BASE_DIR / "runs"
        if not runs.is_dir():
            continue
        for p in [runs, *runs.iterdir()]:
            os.utime(p, (old, old))


def _mark(cwd: Path, scope: str) -> Path:
    slot = store.RunStore(str(cwd), scope).dir
    store.write_driver_marker(slot, {"daemon": store.current_daemon(), "driver": scope})
    return slot


def _clock(manager):
    return cflow2_clock.Cflow2Clock(manager, poll=5, probe_runner=None, threaded=False)


def _tree(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _start(a, "s1")
    _start(b, "s1")
    _start(b, "s2")                 # nobody's: no session, no marker
    mgr = FakeManager(FakeSession("s1", str(a)))
    return a, b, mgr


def test_a_warm_poll_lists_no_slot_and_opens_no_marker(tmp_path, monkeypatch):
    a, b, mgr = _tree(tmp_path)
    clock = _clock(mgr)
    assert clock.remember_cwd(str(b)) is True
    _age(a, b)
    clock.scan()
    first = clock.slot_pairs(None)

    listings, markers = [], []
    real_list, real_marker = store.list_scopes_detail, store.driver_marker
    monkeypatch.setattr(store, "list_scopes_detail",
                        lambda cwd=None: listings.append(cwd) or real_list(cwd))
    monkeypatch.setattr(store, "driver_marker",
                        lambda slot: markers.append(slot) or real_marker(slot))

    assert clock.slot_pairs(None) == first
    assert listings == [] and markers == []


def test_the_cached_answer_equals_a_fresh_clock_after_each_change(tmp_path):
    a, b, mgr = _tree(tmp_path)
    clock = _clock(mgr)
    assert clock.remember_cwd(str(b)) is True

    def check(why):
        _age(a, b)
        clock.scan()
        fresh = _clock(mgr)
        fresh._cwds = list(clock._cwds)
        assert sorted(clock.slot_pairs(None)) == sorted(fresh.slot_pairs(None)), why
        assert sorted(clock._scopes(str(b))) == sorted(store.list_scopes(str(b))), why

    check("unchanged")
    # A sessionless start's marker on the unowned slot makes it this daemon's.
    _mark(b, "s2")
    check("marker written")
    assert ("s2", str(b)) in clock.slot_pairs(None)
    # Removing the marker gives the slot back to nobody.
    store.clear_driver_marker(store.RunStore(str(b), "s2").dir)
    check("marker removed")
    assert ("s2", str(b)) not in clock.slot_pairs(None)
    # A new slot, marked at once, appears.
    _start(b, "s3")
    _mark(b, "s3")
    check("slot added")
    assert ("s3", str(b)) in clock.slot_pairs(None)
    # A removed slot leaves, and takes its remembered marker along.
    shutil.rmtree(store.RunStore(str(b), "s3").dir)
    check("slot removed")
    assert ("s3", str(b)) not in clock.slot_pairs(None)
    assert not any("s3" in str(p) for p in clock._markers)


def test_a_slot_whose_first_state_lands_later_is_listed(tmp_path):
    """Writing a slot's first state file inside an existing slot directory
    does not move ``runs/``: the slot left out as pending is re-checked."""
    a, b, mgr = _tree(tmp_path)
    clock = _clock(mgr)
    assert clock.remember_cwd(str(b)) is True
    slot = store.RunStore(str(b), "s4").dir
    slot.mkdir(parents=True)
    _age(a, b)
    assert "s4" not in " ".join(clock._scopes(str(b)))

    _start(b, "s4")
    os.utime(Path(b) / store.BASE_DIR / "runs", (time.time() - 30,) * 2)

    assert sorted(clock._scopes(str(b))) == sorted(store.list_scopes(str(b)))
    assert any(s.startswith("s4") for s in clock._scopes(str(b)))


def test_a_directory_written_within_the_racy_margin_is_listed_again(tmp_path, monkeypatch):
    a, b, mgr = _tree(tmp_path)
    clock = _clock(mgr)
    clock._scopes(str(b))                # runs/ was just written: not kept
    calls = []
    real = store.list_scopes_detail
    monkeypatch.setattr(store, "list_scopes_detail",
                        lambda cwd=None: calls.append(cwd) or real(cwd))
    clock._scopes(str(b))
    assert calls == [str(b)]
