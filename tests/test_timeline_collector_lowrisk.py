"""The timeline collector's low-risk changes (claunch-0ephi.11).

Four behaviours, one group each: the ``changed_since`` cursor and its
restart-safe default, ``gates()`` closing a decision the registry's open list
no longer names, the write thread and the read connection, and the 30 s
collection interval with a kick that is not swallowed by a pass in flight.
"""
import asyncio
import threading
import time
import types

from claude_launcher.timeline import collect
from claude_launcher.timeline.collect import Collector
from claude_launcher.timeline.ledger import Ledger

STAMP = "2026-12-02T00:00:00Z"
FAST = ("sessions", "gates", "requests", "qa", "threads", "transcripts")
SLOW = ("plan_wrapup", "issue_links", "board", "meshes", "categories", "landing", "window")


class Stub:
    """The DaemonClient stand-in: answers are keyed by (path, ``state``)."""

    def __init__(self) -> None:
        self.calls = []
        self.answers = {}

    def answer(self, path, value, state=None):
        self.answers[(path, state)] = value

    async def get(self, path, **params):
        self.calls.append((path, dict(params)))
        return self.answers.get((path, params.get("state")), {})

    async def post(self, path, body, **kw):
        self.calls.append((path, None))
        return {}

    async def close(self):
        pass


class _ReopeningStub(Stub):
    """Runs ``reopen`` once, right after the restart slot has been read — the
    window a concurrent answer lands in (claunch-rcl3h)."""

    def __init__(self, reopen) -> None:
        super().__init__()
        self._reopen = reopen

    async def get(self, path, **params):
        out = await super().get(path, **params)
        if path == "/api/daemon/restart-request" and self._reopen is not None:
            fn, self._reopen = self._reopen, None
            fn()
        return out


def _restart_row(key):
    return {"key": key, "kind": "decision", "source": "restart", "session": "w2",
            "t": STAMP, "state": "open", "title": key, "body": "", "payload": {}}


def _session(name, **kw):
    doc = {"name": name, "status": "running", "created_at": STAMP,
           "last_activity_at": STAMP, "project": "p"}
    doc.update(kw)
    return doc


def _ledger(tmp_path):
    return Ledger(tmp_path / "ledger.sqlite3")


def _open_gate(key, t=STAMP):
    return {"key": f"gate:{key}", "kind": "decision", "source": "gate", "t": t,
            "state": "open", "title": key, "body": "", "payload": {}}


# -- 1. changed_since cursor -------------------------------------------------
def test_a_fresh_collector_reads_the_whole_session_list(tmp_path):
    """Restart safety (the parent's approval condition 2): a new Collector --
    which is every daemon restart -- sends no cursor, so it cannot start from
    a cut it did not measure."""
    stub = Stub()
    stub.answer("/api/sessions?fields=timeline&state=all", {"sessions": [_session("a")]})
    col = Collector(stub, _ledger(tmp_path))
    asyncio.run(col.sessions())
    reads = [c for c in stub.calls if c[0].startswith("/api/sessions")]
    assert "changed_since=" not in reads[0][0], "the first pass is a full read"
    asyncio.run(col.sessions())
    reads = [c for c in stub.calls if c[0].startswith("/api/sessions")]
    assert "changed_since=" in reads[1][0], "the second pass sends the previous pass's start"


def test_a_partial_pass_merges_into_the_session_map(tmp_path):
    """The other collectors read ``self._sessions`` as the set of sessions to
    look at, so a pass that carries only changed rows must not shrink it."""
    stub = Stub()
    stub.answer("/api/sessions?fields=timeline&state=all", {"sessions": [_session("a"), _session("b")]})
    col = Collector(stub, _ledger(tmp_path))
    asyncio.run(col.sessions())
    assert set(col._sessions) == {"a", "b"}
    stub.answer("/api/sessions?fields=timeline&state=all", {"sessions": [_session("a")]})
    asyncio.run(col.sessions())
    assert set(col._sessions) == {"a", "b"}, "b did not change and stays in the map"


def test_a_full_pass_drops_a_session_that_left_the_listing(tmp_path):
    """A full pass is the whole listing, so it rebuilds the map: a session the
    listing no longer carries must not stay (claunch-0ephi.11 review)."""
    stub = Stub()
    path = "/api/sessions?fields=timeline&state=all"
    stub.answer(path, {"sessions": [_session("a"), _session("b")]})
    col = Collector(stub, _ledger(tmp_path))
    asyncio.run(col.sessions())
    assert set(col._sessions) == {"a", "b"}
    stub.answer(path, {"sessions": [_session("a")]})
    col._session_passes = collect.FULL_SESSION_REFRESH  # the next pass is full
    asyncio.run(col.sessions())
    assert set(col._sessions) == {"a"}, "b left the listing on a full pass"


def test_every_full_refresh_pass_reads_without_a_cursor(tmp_path):
    stub = Stub()
    stub.answer("/api/sessions?fields=timeline&state=all", {"sessions": [_session("a")]})
    col = Collector(stub, _ledger(tmp_path))
    asyncio.run(col.sessions())
    col._session_passes = collect.FULL_SESSION_REFRESH
    asyncio.run(col.sessions())
    reads = [c for c in stub.calls if c[0].startswith("/api/sessions")]
    assert "changed_since=" not in reads[-1][0]


def test_the_daemon_keeps_only_sessions_whose_stamps_moved():
    from claude_launcher.daemon.api import _session_changed_at, _stamp_epoch

    class Old:
        created_at = "2026-11-01T00:00:00Z"
        exited_at = archived_at = paused_at = held_at = None
        delayed_at = failed_at = last_output_at = last_input_at = None

        def last_activity_at(self):
            return "2026-11-01T00:00:00Z"

    class Moved(Old):
        last_output_at = "2026-12-01T23:59:00Z"

    cut = _stamp_epoch("2026-12-01T00:00:00Z")
    assert _session_changed_at(Old()) < cut
    assert _session_changed_at(Moved()) >= cut
    assert _stamp_epoch("not a stamp") is None
    assert _stamp_epoch(None) is None


# -- 2. gates() closes what the open list no longer names ---------------------
def test_a_gate_the_open_list_no_longer_names_is_closed(tmp_path):
    led = _ledger(tmp_path)
    led.upsert_events([_open_gate("stale"), _open_gate("live")])
    stub = Stub()
    stub.answer("/api/gates", {"gates": [{"key": "live", "kind": "ask",
                                          "opened_at": 1796000000.0, "card": {}}]}, state="all")
    stub.answer("/api/gates", {"gates": [{"key": "live"}]}, state="open")
    asyncio.run(Collector(stub, led).gates())
    assert led.event("gate:stale")["state"] == "other"
    assert led.event("gate:stale")["closer"] == collect.GATE_STALE_CLOSER
    assert led.event("gate:live")["state"] == "open", "a live gate is not closed"


def test_a_request_reopened_during_a_pass_is_not_closed(tmp_path):
    """A pass that read the restart slot as x0 must not close x1 when an
    answer reopens it while the pass is in flight — x1 was not in what the
    pass read, and the answer path's next press would find a row this pass
    had just closed (claunch-rcl3h)."""
    led = _ledger(tmp_path)
    led.upsert_events([_restart_row("restart:x1")])

    def reopen():
        # what the dashboard's answer path does between reading the slot and
        # the daemon call: close-and-reopen so the row is fresher than the pass
        led.close_missing("restart", set(), collect.now_iso(), "probe")
        led.upsert_events([_restart_row("restart:x1")])

    stub = _ReopeningStub(reopen)
    stub.answer("/api/daemon/restart-request",
                {"request": {"id": "x0", "status": "pending"}})
    asyncio.run(Collector(stub, led).requests())
    assert led.event("restart:x1")["state"] == "open", \
        "a request fresher than the pass's read is left open"
    # a later pass reads the slot fresh and closes what it did not see
    time.sleep(0.02)
    asyncio.run(Collector(stub, led).requests())
    assert led.event("restart:x1")["state"] == "other"


def test_a_truncated_open_read_closes_nothing(tmp_path, monkeypatch):
    """The seen set must be complete: an open read that hits its own limit
    says nothing about the gates it did not return."""
    monkeypatch.setattr(collect, "GATE_OPEN_LIMIT", 1)
    led = _ledger(tmp_path)
    led.upsert_events([_open_gate("stale"), _open_gate("live")])
    stub = Stub()
    stub.answer("/api/gates", {"gates": [{"key": "live", "opened_at": 1796000000.0,
                                          "card": {}}]}, state="all")
    stub.answer("/api/gates", {"gates": [{"key": "live"}]}, state="open")
    asyncio.run(Collector(stub, led).gates())
    assert led.event("gate:stale")["state"] == "open", "a cut read closes nothing"


# -- 3. the write thread and the read connection -----------------------------
def test_writes_commit_on_the_ledger_writer_thread(tmp_path):
    led = _ledger(tmp_path)
    seen = {}
    original = led.upsert_events

    def spy(rows):
        seen["thread"] = threading.current_thread().name
        return original(rows)

    led.upsert_events = spy
    asyncio.run(led.a_upsert_events([_open_gate("k")]))
    assert "ledger-write" in seen["thread"]
    assert led.event("gate:k") is not None


def test_ref_batches_commit_on_the_ledger_writer_thread(tmp_path):
    """``sessions()`` hands every row's ref to the writer thread in one batch,
    so a full pass of ~2,900 rows does not hold the loop (review, non-blocking
    item)."""
    led = _ledger(tmp_path)
    seen = {}
    original = led.put_refs

    def spy(table, items):
        seen["thread"] = threading.current_thread().name
        return original(table, items)

    led.put_refs = spy
    asyncio.run(led.a_put_refs("sessions", [("a", {"name": "a"})]))
    assert "ledger-write" in seen["thread"]
    assert led.refs("sessions") == {"a": {"name": "a"}}


def test_a_read_does_not_wait_for_the_write_lock(tmp_path):
    """The read path takes its own connection and lock: a request handler's
    read lands while a write batch holds ``lock``."""
    led = _ledger(tmp_path)
    led.upsert_events([_open_gate("k")])
    with led.lock:  # a writer in flight
        row = led.event("gate:k")
    assert row is not None


# -- 4. the interval and the kick -------------------------------------------
def test_the_collection_interval_is_thirty_seconds():
    assert collect.COLLECT_INTERVAL == 30.0


def test_a_kick_is_not_swallowed_by_a_pass_in_flight(tmp_path, monkeypatch):
    """Kicked during a pass, the loop runs another pass at once instead of
    waiting out the interval: the wait's event is cleared before the pass, so
    a kick that lands while one runs is still set when the wait starts."""
    monkeypatch.setattr(collect, "COLLECT_INTERVAL", 30.0)
    stub = Stub()
    col = Collector(stub, _ledger(tmp_path))
    passes = []

    def once(_name):
        passes.append(_name)
        col.kick.set()          # a kick arrives during every pass
        return 0

    async def fake(_name):
        # A real collector awaits I/O; a coroutine that never suspends would
        # starve the loop and the scenario's own sleep would never run.
        await asyncio.sleep(0.001)
        return once(_name)

    for name in FAST + SLOW:
        setattr(col, name, types.MethodType(lambda self, _n=name: fake(_n), col))

    async def scenario():
        task = asyncio.create_task(col.run())
        try:
            await asyncio.sleep(0.1)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return len(passes)

    count = asyncio.run(scenario())
    assert count >= 3, f"only {count} collector runs in 0.1 s: the kick was swallowed"


def test_a_gate_opening_or_closing_kicks_the_collector(tmp_path):
    """The bound on how late a gate reaches the ledger is the interval plus a
    pass -- unless something kicks. The gate registry is that something for
    gates: a sync that opens or closes one fires the hook, and a sync that
    changes nothing does not (claunch-0ephi.11)."""
    from claude_launcher.daemon import gate_registry

    kicks = []
    gate_registry.on_change(lambda opened, closed: kicks.append((opened, closed)))
    try:
        reg = gate_registry.GateRegistry(tmp_path / "gates.db")
        entry = {"status": "running", "run": "r1", "scope": "s@main", "cwd": "/w",
                 "workflow": "wf",
                 "answers": [{"kind": "ask", "item": "a1", "opened_at": 1.0, "card": {}}]}
        assert reg.sync("s", "/w", "s@main", entry) == (1, 0)
        assert kicks == [(1, 0)], "the open kicked the collector"
        reg.sync("s", "/w", "s@main", entry)
        assert kicks == [(1, 0)], "a sync with nothing to change does not kick"
        reg.sync("s", "/w", "s@main", {**entry, "answers": []})
        assert kicks[-1] == (0, 1), "the close kicked the collector"
    finally:
        gate_registry.on_change(None)


def test_the_wait_is_bounded_by_the_interval():
    """The stated bound: a change no kick names reaches the ledger within one
    interval plus one pass. Pinned here so a later edit to either number is a
    visible decision rather than a drift."""
    assert collect.COLLECT_INTERVAL <= 30.0


# -- 5. the collector's bead reads (claunch-0ephi.12) ------------------------

class _BatchStub(Stub):
    """Answers ``/api/beads/issues`` from the ids it was asked for."""

    def __init__(self, parents=None):
        super().__init__()
        self.parents = dict(parents or {})
        self.missing = set()
        self.unread = set()

    async def get(self, path, **params):
        self.calls.append((path, dict(params)))
        if path == "/api/beads/issues":
            ids = [i for i in (params.get("ids") or "").split(",") if i]
            issues = [
                {"id": i, "title": i.upper(), "status": "open",
                 "parent": self.parents.get(i), "updated_at": STAMP}
                for i in ids if i not in self.missing and i not in self.unread
            ]
            return {"issues": issues,
                    "missing": [i for i in ids if i in self.missing]}
        return self.answers.get((path, params.get("state")), {})


def test_issue_links_reads_the_link_endpoint_only(tmp_path):
    """The full fleet answer is no longer read: the link map is its own
    route, and the title seed is one batch summary read."""
    stub = Stub()
    stub.answer("/api/beads/issue-links", {"links": {
        "a": ["s1", "stranger"], "b": ["lead"]}})
    stub.answer("/api/beads/issues", {"issues": [
        {"id": "a", "title": "A", "status": "open", "parent": "epic",
         "updated_at": STAMP}]})
    col = Collector(stub, _ledger(tmp_path))
    col._sessions = {"s1": _session("s1"), "lead": _session("lead")}

    assert asyncio.run(col.issue_links()) == 2

    # Names the collector does not know are dropped, as before.
    assert col.l.ref("issue_sessions", {}) == {"a": ["s1"], "b": ["lead"]}
    paths = [c[0] for c in stub.calls]
    assert "/api/beads" not in paths, "the full fleet answer is no longer read"
    assert "/api/beads/issue-links" in paths
    seed = col.l.refs("issues")["a"]
    assert seed["title"] == "A" and seed["from_fleet"] is True
    assert seed["parent"] == "epic"


def test_issue_links_keeps_its_300_second_throttle(tmp_path):
    """The link map is the lane grouping's input, and its refresh cadence is
    the 300 s contract -- a second call inside the window reads nothing."""
    stub = Stub()
    stub.answer("/api/beads/issue-links", {"links": {}})
    col = Collector(stub, _ledger(tmp_path))
    col._sessions = {"s1": _session("s1")}

    asyncio.run(col.issue_links())
    calls = len(stub.calls)
    assert asyncio.run(col.issue_links()) == 0
    assert len(stub.calls) == calls


def test_board_reads_issues_in_one_batch_and_follows_parents(tmp_path):
    stub = _BatchStub(parents={"a": "epic"})
    col = Collector(stub, _ledger(tmp_path))
    col._sessions = {"s1": _session("s1", issue="a")}

    assert asyncio.run(col.board()) == 2

    assert col.l.refs("issues")["a"]["parent"] == "epic"
    assert col.l.refs("issues")["epic"]["title"] == "EPIC"
    calls = [c for c in stub.calls if c[0] == "/api/beads/issues"]
    # The parent is learned from the answer, so it is a second batch -- not
    # a per-issue fan-out.
    assert [c[1]["ids"] for c in calls] == ["a", "epic"]
    assert not [c for c in stub.calls if c[0].startswith("/api/beads/") and
                c[0] not in ("/api/beads/issues", "/api/beads/issue-links")]


def test_board_keeps_its_per_pass_fetch_bound(tmp_path):
    """80 issues a pass survives the batch: the rest wait for the next pass,
    so a cold collector does not read a whole board at once."""
    stub = _BatchStub()
    col = Collector(stub, _ledger(tmp_path))
    col._sessions = {f"s{n}": _session(f"s{n}", issue=f"i-{n}") for n in range(85)}

    assert asyncio.run(col.board()) == 80
    first = [c for c in stub.calls if c[0] == "/api/beads/issues"]
    assert len(first) == 1
    assert len(first[0][1]["ids"].split(",")) == 80

    assert asyncio.run(col.board()) == 5
    rest = [c for c in stub.calls if c[0] == "/api/beads/issues"][1:]
    assert sum(len(c[1]["ids"].split(",")) for c in rest) == 5


def test_board_records_missing_but_retries_unread(tmp_path):
    """``missing`` means no board has the id (recorded so it is not asked
    again); an unread board means ask again next pass."""
    stub = _BatchStub()
    stub.missing.add("gone")
    stub.unread.add("later")
    col = Collector(stub, _ledger(tmp_path))
    col._sessions = {"s1": _session("s1", issue="gone"),
                     "s2": _session("s2", issue="later")}

    assert asyncio.run(col.board()) == 0
    refs = col.l.refs("issues")
    assert refs["gone"]["missing"] is True
    assert "later" not in refs, "an unread board is retried, not recorded missing"

    before = len([c for c in stub.calls if c[0] == "/api/beads/issues"])
    asyncio.run(col.board())
    calls = [c for c in stub.calls if c[0] == "/api/beads/issues"][before:]
    assert [c[1]["ids"] for c in calls] == ["later"]
