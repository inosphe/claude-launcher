"""The probe path reuses a recent landing scan, and never believes a stale
"nobody" (claunch-wgr5o).

``claunch gate landing-target`` asks who a landing request would go to, and
each call walked a fresh :class:`HolderIndex` over every slot -- 1,549 slots,
about 4 s per request measured on the daemon (s7458-qf1). The probe now
shares one scan for ``LANDING_SCAN_TTL`` seconds. What these tests pin:

- a second probe inside the TTL is answered from the first scan;
- the TTL expiring, or a different directory set, reads the slots again;
- the repository a caller passes is a filter over one scan, not part of its
  key: two repositories answered from one scan still get their own answers;
- a "nobody" answer from a cached scan is re-read once before it is
  returned, so a run that stood up inside the TTL is found;
- the push path (``landing_holders`` without a cache) still builds its own
  scan per call -- it writes to the receiver's queue and must not route off
  somebody else's reading;
- the counters count what they say they count.
"""

from __future__ import annotations

import pytest

from claude_launcher.cflow2 import runtime
from claude_launcher.daemon import cflow2_triggers as T


class StubManager:
    """No live sessions and no per-session directories: every cwd comes from
    the ``cwds`` argument, which is what these tests vary."""

    def list(self):
        return []

    def get(self, name):
        raise KeyError(name)


@pytest.fixture
def scans(monkeypatch):
    """Patch ``runtime.HolderIndex`` with a scripted factory.

    ``answers`` is a list consumed one entry per construction: each entry maps
    session -> ``[(cwd, scope)]``. Once exhausted the last entry is reused.
    Returns the list of constructions (one per scan)."""
    built = []
    script = {"answers": [{}]}

    def factory(name):
        assert name == T.LANDING
        idx = min(len(built), len(script["answers"]) - 1)
        answer = script["answers"][idx]
        built.append(name)

        class _FakeIndex:
            def holders(self, session, cwds):
                return list(answer.get(session, []))

        return _FakeIndex()

    monkeypatch.setattr(runtime, "HolderIndex", factory)
    return built, script


@pytest.fixture
def repos(monkeypatch):
    """``common_dir`` without git: each directory maps to the repo named
    here, so a test can ask two repositories over one scan."""
    table = {}

    def common_dir(cwd):
        return table.get(str(cwd))

    monkeypatch.setattr(T.cflow_landing, "common_dir", common_dir)
    return table


class ManualClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_a_second_probe_within_the_ttl_reuses_the_scan(scans):
    built, script = scans
    script["answers"] = [{"w": [("/r/a", "w@main")]}]
    cache = T._ScanCache(ttl=5.0, clock=ManualClock())

    first = T.landing_holders(StubManager(), ["/r/a"], scan_cache=cache)("w", None)
    second = T.landing_holders(StubManager(), ["/r/a"], scan_cache=cache)("w", None)

    assert [h.cwd for h in first] == ["/r/a"]
    assert first == second
    assert len(built) == 1, "the second probe scanned the slots again"
    assert cache.stats() == {"scans": 1, "hits": 1, "misses": 1, "ttl": 5.0, "entries": 1}


def test_the_ttl_expiring_reads_the_slots_again(scans):
    built, script = scans
    script["answers"] = [{"w": [("/r/a", "w@main")]}, {"w": [("/r/b", "w@main")]}]
    clock = ManualClock()
    cache = T._ScanCache(ttl=5.0, clock=clock)

    first = T.landing_holders(StubManager(), ["/r/a"], scan_cache=cache)("w", None)
    clock.now += 5.0
    second = T.landing_holders(StubManager(), ["/r/a"], scan_cache=cache)("w", None)

    assert [h.cwd for h in first] == ["/r/a"]
    assert [h.cwd for h in second] == ["/r/b"], "a scan outlived its TTL"
    assert len(built) == 2


def test_a_different_directory_set_is_a_different_scan(scans):
    built, script = scans
    script["answers"] = [{"w": [("/r/a", "w@main")]}, {}]
    cache = T._ScanCache(ttl=5.0, clock=ManualClock())

    T.landing_holders(StubManager(), ["/r/a"], scan_cache=cache)("w", None)
    T.landing_holders(StubManager(), ["/r/a", "/r/b"], scan_cache=cache)("w", None)

    assert len(built) == 2, "one directory set was answered from another's scan"


def test_a_cached_nobody_is_read_again_before_it_is_believed(scans):
    """The run stands up inside the TTL: the cached scan says nobody, the
    re-read finds it, and the answer routes instead of reporting none."""
    built, script = scans
    script["answers"] = [{}, {"w": [("/r/a", "w@main")]}]
    cache = T._ScanCache(ttl=5.0, clock=ManualClock())

    assert T.landing_holders(StubManager(), ["/r/a"], scan_cache=cache)("w", None) == []
    found = T.landing_holders(StubManager(), ["/r/a"], scan_cache=cache)("w", None)

    assert [h.cwd for h in found] == ["/r/a"]
    assert len(built) == 2, "the cached 'nobody' was returned without a re-read"
    # the re-read replaces the cached scan, so the next probe reads it again
    T.landing_holders(StubManager(), ["/r/a"], scan_cache=cache)("w", None)
    assert cache.stats()["scans"] == 2, "the fresh scan was not what stayed cached"


def test_a_fresh_scan_that_says_nobody_is_not_read_twice(scans):
    """A miss already read the slots for this answer; re-reading would double
    the cost of every probe on a fleet with no landing queue at all."""
    built, script = scans
    script["answers"] = [{}]
    cache = T._ScanCache(ttl=5.0, clock=ManualClock())

    assert T.landing_holders(StubManager(), ["/r/a"], scan_cache=cache)("w", None) == []
    assert len(built) == 1


def test_the_repository_is_a_filter_over_one_scan_not_a_key(scans, repos):
    built, script = scans
    script["answers"] = [{"w": [("/r/a", "w@main"), ("/r/b", "w@main")]}]
    repos["/r/a"] = "/repoA"
    repos["/r/b"] = "/repoB"
    cache = T._ScanCache(ttl=5.0, clock=ManualClock())

    a = T.landing_holders(StubManager(), ["/r/a", "/r/b"], scan_cache=cache)("w", "/repoA")
    b = T.landing_holders(StubManager(), ["/r/a", "/r/b"], scan_cache=cache)("w", "/repoB")

    assert [h.cwd for h in a] == ["/r/a"]
    assert [h.cwd for h in b] == ["/r/b"]
    assert len(built) == 1, "the repository split a scan that answers both"


def test_the_push_path_builds_its_own_scan_per_call(scans):
    """``push_landing`` passes no cache: it writes to the receiver's queue and
    must route off a scan taken for its own push."""
    built, script = scans
    script["answers"] = [{"w": [("/r/a", "w@main")]}]

    T.landing_holders(StubManager(), ["/r/a"])("w", None)
    T.landing_holders(StubManager(), ["/r/a"])("w", None)

    assert len(built) == 2


def test_the_counters_record_hits_misses_and_scans(scans):
    built, script = scans
    script["answers"] = [{"w": [("/r/a", "w@main")]}]
    clock = ManualClock()
    cache = T._ScanCache(ttl=5.0, clock=clock)

    T.landing_holders(StubManager(), ["/r/a"], scan_cache=cache)("w", None)  # miss+scan
    clock.now += 1.0
    T.landing_holders(StubManager(), ["/r/a"], scan_cache=cache)("w", None)  # hit
    clock.now += 10.0
    T.landing_holders(StubManager(), ["/r/a"], scan_cache=cache)("w", None)  # miss+scan

    assert cache.stats() == {"scans": 2, "hits": 1, "misses": 2, "ttl": 5.0, "entries": 1}


def test_the_probe_path_passes_the_shared_cache(monkeypatch):
    """``_landing_target`` is the request path: it must be the one caller that
    hands the cache in, and it must be the module's shared instance."""
    from claude_launcher.daemon import api

    seen = {}
    real = T.landing_holders

    def spy(manager, cwds, **kwargs):
        seen["scan_cache"] = kwargs.get("scan_cache")
        return real(manager, cwds, **kwargs)

    # ``_landing_target`` imports the module inside the call, so the module
    # attribute is what it reads.
    monkeypatch.setattr(T, "landing_holders", spy)
    try:
        api._landing_target(StubManager(), None, ["/r/a"], "/r/a", "w@main", "independent")
    except Exception:  # noqa: BLE001 -- the Router needs a mesh; the call site is what is pinned
        pass
    assert seen.get("scan_cache") is T.PROBE_SCAN_CACHE
