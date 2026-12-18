"""Watching another session's cflow run (claunch-ijg51.1).

The read side is pure (:mod:`claude_launcher.cflow_watch`); the delivery side
is the daemon board (:mod:`claude_launcher.daemon.cflow_watch`). Nothing here
touches a real daemon: the board is given a fake manager and fake sessions.
"""

from __future__ import annotations

import asyncio
import textwrap
from types import SimpleNamespace

import pytest

from claude_launcher import cflow_watch
from claude_launcher.cflow2 import frontend, runtime, store as v2_store
from claude_launcher.daemon import cflow_watch as board_mod
from claude_launcher.daemon import loops


T0 = 1_000_000.0

CHART = """
nodes:
  a: {prompt: 'A task'}
  b: {prompt: 'B task'}
body: {seq: [a, b]}
"""

GATE_CHART = """
nodes:
  a: {prompt: 'A task'}
body:
  seq:
    - choose:
        prompt: which way?
        chooser: user
        options:
          left: {then: a}
"""

LONG_CHART = """
nodes:
  n1: {prompt: 'one'}
  n2: {prompt: 'two'}
  n3: {prompt: 'three'}
  n4: {prompt: 'four'}
  n5: {prompt: 'five'}
  n6: {prompt: 'six'}
body: {seq: [n1, n2, n3, n4, n5, n6]}
"""


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    for name in ("CLAUNCH_SESSION", "CLAUNCH_SCRATCH", "CLAUNCH_DAEMON",
                 "CLAUNCH_INSTANCE_BASE"):
        monkeypatch.delenv(name, raising=False)


def _start(tmp_path, scope="kid", chart_text=None):
    chart = frontend.compile_text("cflow: 2\nname: t\n"
                                  + textwrap.dedent(chart_text or CHART))
    runtime.start(chart, cwd=str(tmp_path), scope=scope, params={}, caps={}, now=T0)
    return v2_store.qualify(scope)


def _report(cwd, scope, text="done here"):
    st = runtime.status(cwd=str(cwd), scope=scope, tick=False)
    instance = st["tasks"][0]["instance"]
    runtime.report(cwd=str(cwd), scope=scope, node=instance, outcome="ok",
                   value={}, text=text, now=T0 + 1)
    return instance


# -- reading --------------------------------------------------------------

def test_slot_reports_a_v2_run_with_a_cursor(tmp_path):
    scope = _start(tmp_path)
    found = cflow_watch.slot(str(tmp_path), scope)
    assert found["version"] == 2
    assert found["status"] == "running"
    assert found["run"]
    assert found["current"], "a running run names the node it is in"
    run, count = cflow_watch._parse_cursor(found["cursor"])
    assert run == found["run"] and count > 0


def test_slot_is_none_for_an_empty_slot(tmp_path):
    assert cflow_watch.slot(str(tmp_path), v2_store.qualify("kid")) is None


def test_events_since_advances_and_does_not_repeat(tmp_path):
    scope = _start(tmp_path)
    before = cflow_watch.slot(str(tmp_path), scope)["cursor"]
    _report(tmp_path, scope)

    events, cursor = cflow_watch.events_since(str(tmp_path), scope, before)
    assert [e["event"] for e in events] == ["reported"]
    assert cursor != before

    again, cursor2 = cflow_watch.events_since(str(tmp_path), scope, cursor)
    assert again == []
    assert cursor2 == cursor


def test_events_since_starts_over_for_a_cursor_from_another_run(tmp_path):
    scope = _start(tmp_path)
    _report(tmp_path, scope)
    stale = "another-run:4"
    events, cursor = cflow_watch.events_since(str(tmp_path), scope, stale)
    assert events, "a cursor from another run must not hide this run's events"
    assert cflow_watch._parse_cursor(cursor)[0] != "another-run"


def test_events_since_filters_to_the_requested_kinds(tmp_path):
    scope = _start(tmp_path)
    before = cflow_watch.slot(str(tmp_path), scope)["cursor"]
    _report(tmp_path, scope)
    events, _ = cflow_watch.events_since(str(tmp_path), scope, before, kinds=["done"])
    assert events == []


def test_a_gate_is_delivered_by_default_and_a_pacing_wait_is_not(tmp_path):
    """v2 emits one ``waiting`` event; only choose/ask are gates."""
    scope = _start(tmp_path, chart_text=GATE_CHART)
    found = cflow_watch.reading(str(tmp_path), scope, "")
    names = [(e["event"], e["detail"]) for e in found["events"]]
    assert any(name == "waiting" and "kind=choose" in detail for name, detail in names), names
    assert found["owed"], "a user-chooser gate is owed to a person"

    # An explicit request for ``waiting`` hears every pacing pause too.
    explicit = cflow_watch.reading(str(tmp_path), scope, "", kinds=["waiting"])
    assert explicit["events"], explicit


def _gate_chart(chooser):
    return """
nodes:
  a: {prompt: 'A task'}
body:
  seq:
    - choose:
        prompt: which way?
        chooser: %s
        options:
          left: {then: a}
""" % chooser


@pytest.mark.parametrize("chooser", ["user", "[user, parent]", "[user]"])
def test_a_list_spelling_of_the_person_gate_is_still_owed(tmp_path, chooser):
    """A watcher reads the chooser through ``ir.chooser_set``, not as a string.

    ``chooser`` takes a name or a list (claunch-rbn72.3). Comparing the raw
    property to ``"user"`` reads every list as "not the person's", so a
    definition that spelled ``[user, parent]`` -- the spelling this round
    wrote into four workflows -- would drop out of a watcher's owed list.
    """
    scope = _start(tmp_path, chart_text=_gate_chart(chooser))
    found = cflow_watch.slot(str(tmp_path), scope)
    assert [o for o in found["owed"] if o.startswith("choose: ")], found["owed"]


def test_a_parent_only_gate_is_not_the_watchers_to_answer(tmp_path):
    """``[parent]`` leaves the person no door, so a watcher is owed nothing."""
    scope = _start(tmp_path, chart_text=_gate_chart("[parent]"))
    found = cflow_watch.slot(str(tmp_path), scope)
    assert [o for o in found["owed"] if o.startswith("choose: ")] == [], found["owed"]


def _hold(scope, cwd, *approvals):
    """Write approvals onto a started run (the shape ``store``/``runtime`` hold)."""
    st = v2_store.RunStore(str(cwd), scope)
    with st.lock():
        state = st.load_state()
        state["approvals"] = list(approvals)
        st.commit(state, [])
    return st.load_state().get("approvals") or []


def test_a_storage_recovery_hold_is_not_owed_to_a_person(tmp_path):
    """A run the store took back from corruption holds itself; that is not a gate.

    The hold kind is written as ``monitor_violation`` with
    ``monitor="storage-recovery"`` (``store.RunStore._recover``,
    ``store.RECOVERY_MONITOR``). The owed list must skip exactly that one and
    still carry the others, and reading the slot must not raise: the constant
    lives in ``cflow2.store``, not in ``cflow2.runtime``.
    """
    scope = _start(tmp_path)
    written = _hold(scope, tmp_path,
                    {"kind": "monitor_violation", "monitor": "storage-recovery",
                     "instance": None},
                    # Another halted monitor is a person's to release, so it stays.
                    {"kind": "monitor_violation", "monitor": "gate-budget",
                     "instance": None},
                    {"kind": "loop_limit", "instance": "i1", "node": "a"})
    assert [a["kind"] for a in written] == ["monitor_violation", "monitor_violation",
                                            "loop_limit"]

    found = cflow_watch.slot(str(tmp_path), scope)
    assert found is not None
    assert found["owed"] == ["monitor_violation:", "loop_limit: a"], found["owed"]


def test_the_reading_token_changes_only_when_the_run_moves(tmp_path):
    scope = _start(tmp_path)
    first = cflow_watch.token(str(tmp_path), scope)
    assert first == cflow_watch.token(str(tmp_path), scope)
    _report(tmp_path, scope)
    assert cflow_watch.token(str(tmp_path), scope) != first


# -- the board ------------------------------------------------------------

class FakeSession:
    def __init__(self, name, cwd, exited=False, accept=True, delivered=True):
        self.sdef = SimpleNamespace(name=name, cwd=str(cwd), parent=None)
        self.exited = exited
        self.accept = accept
        self.delivered = delivered
        self.blocks = []

    def queue_delivery(self, text, on_done=None):
        if not self.accept:
            return False
        self.blocks.append(text)
        if on_done is not None:
            on_done(self.delivered)
        return True


class FakeManager:
    def __init__(self, sessions, children=None):
        self._sessions = {s.sdef.name: s for s in sessions}
        self._children = children or {}

    def get(self, name):
        return self._sessions[name]

    def list(self):
        return list(self._sessions.values())

    def descendants(self, name):
        return list(self._children.get(name, []))


def _board(tmp_path, extra=(), children=None):
    boss = FakeSession("boss", tmp_path)
    kid = FakeSession("kid", tmp_path)
    other = FakeSession("other", tmp_path)
    manager = FakeManager([boss, kid, other, *extra],
                          children=children or {"boss": ["kid"]})
    return board_mod.WatchBoard(manager, mesh=None), boss, kid, manager


def _tick(board):
    asyncio.run(board.tick())


def test_subscribe_requires_subtree_or_mesh(tmp_path):
    board, boss, kid, _ = _board(tmp_path)
    row = board.subscribe("boss", "kid")
    assert row["target"] == "kid"
    with pytest.raises(board_mod.WatchError) as caught:
        board.subscribe("boss", "other")
    assert caught.value.status == 403
    with pytest.raises(board_mod.WatchError):
        board.subscribe("boss", "boss")


def test_subscriptions_live_beside_the_loop_ledger(tmp_path):
    board, boss, kid, _ = _board(tmp_path)
    ledger = loops.ledger_file("boss")
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text('{"loops": [{"id": "l1", "what": "wait"}]}', encoding="utf-8")

    board.subscribe("boss", "kid")
    assert [r["id"] for r in loops._load("boss")] == ["l1"]
    assert [r["target"] for r in loops.watch_rows("boss")] == ["kid"]

    assert board.unsubscribe("boss", "kid") is True
    assert loops.watch_rows("boss") == []
    assert [r["id"] for r in loops._load("boss")] == ["l1"]
    assert board.unsubscribe("boss", "kid") is False


def test_tick_delivers_once_and_advances_the_cursor(tmp_path):
    scope = _start(tmp_path)
    board, boss, kid, _ = _board(tmp_path)
    board.subscribe("boss", "kid")
    before = [r for r in board.subscriptions("boss")][0]["cursor"]
    assert cflow_watch._parse_cursor(before)[0] == cflow_watch.slot(str(tmp_path), scope)["run"]

    _report(tmp_path, scope)
    _tick(board)
    assert len(boss.blocks) == 1
    block = boss.blocks[0]
    assert "machine-generated" in block
    assert "kid" in block and "reported" in block
    after = board.subscriptions("boss")[0]["cursor"]
    assert after != before

    _tick(board)
    assert len(boss.blocks) == 1, "nothing moved, so nothing is typed again"


def test_a_refused_delivery_keeps_the_cursor(tmp_path):
    scope = _start(tmp_path)
    board, boss, kid, _ = _board(tmp_path)
    board.subscribe("boss", "kid")
    before = board.subscriptions("boss")[0]["cursor"]
    _report(tmp_path, scope)

    boss.accept = False
    _tick(board)
    assert board.subscriptions("boss")[0]["cursor"] == before

    boss.accept = True
    _tick(board)
    assert len(boss.blocks) == 1
    assert board.subscriptions("boss")[0]["cursor"] != before


def test_an_accepted_but_undelivered_block_keeps_the_cursor(tmp_path):
    """Acceptance is not a delivery receipt (daemon/session.queue_delivery)."""
    scope = _start(tmp_path)
    board, boss, kid, _ = _board(tmp_path)
    board.subscribe("boss", "kid")
    before = board.subscriptions("boss")[0]["cursor"]
    _report(tmp_path, scope)

    boss.delivered = False
    _tick(board)
    assert board.subscriptions("boss")[0]["cursor"] == before
    _tick(board)  # the next tick retries the same block
    assert len(boss.blocks) == 2
    assert board.subscriptions("boss")[0]["cursor"] == before

    boss.delivered = True
    _tick(board)
    assert board.subscriptions("boss")[0]["cursor"] != before
    _tick(board)
    assert len(boss.blocks) == 3, "the delivered block is not typed again"


def test_a_filtered_tick_still_advances_the_cursor(tmp_path):
    scope = _start(tmp_path)
    board, boss, kid, _ = _board(tmp_path)
    board.subscribe("boss", "kid", kinds=["done"])
    before = board.subscriptions("boss")[0]["cursor"]
    _report(tmp_path, scope)

    _tick(board)
    assert boss.blocks == [], "a report is outside kinds=['done']"
    after = board.subscriptions("boss")[0]["cursor"]
    assert cflow_watch._parse_cursor(after)[1] > cflow_watch._parse_cursor(before)[1]

    _tick(board)
    assert board.subscriptions("boss")[0]["cursor"] == after, "the cursor is not re-read backwards"


def test_a_truncated_batch_leaves_the_rest_for_the_next_tick(tmp_path, monkeypatch):
    scope = _start(tmp_path, chart_text=LONG_CHART)
    monkeypatch.setattr(cflow_watch, "BATCH_LIMIT", 2)
    board, boss, kid, _ = _board(tmp_path)
    board.subscribe("boss", "kid")
    for i in range(5):
        _report(tmp_path, scope, text=f"r{i}")

    _tick(board)
    assert len(boss.blocks) == 1
    assert "more events pending" in boss.blocks[0]
    assert boss.blocks[0].count("reported") == 2

    _tick(board)
    assert len(boss.blocks) == 2
    assert boss.blocks[1].count("reported") == 2

    _tick(board)
    assert boss.blocks[2].count("reported") == 1


def test_a_run_end_is_announced_once(tmp_path):
    scope = _start(tmp_path)
    board, boss, kid, _ = _board(tmp_path)
    board.subscribe("boss", "kid")
    _report(tmp_path, scope)          # a
    _report(tmp_path, scope)          # b -> run done
    _tick(board)
    assert any("run ended" in line for line in boss.blocks[0].splitlines())

    _tick(board)
    assert len(boss.blocks) == 1, "an ended run is announced once"


def test_a_vanished_target_is_reported_once(tmp_path):
    scope = _start(tmp_path)
    board, boss, kid, manager = _board(tmp_path)
    board.subscribe("boss", "kid")
    manager._sessions.pop("kid")

    _tick(board)
    assert "is gone" in boss.blocks[0]
    assert board.subscriptions("boss")[0]["missing"] is True

    _tick(board)
    assert len(boss.blocks) == 1, "the disappearance is not repeated every tick"


def test_a_session_that_exited_is_announced_once(tmp_path):
    scope = _start(tmp_path)
    board, boss, kid, _ = _board(tmp_path)
    board.subscribe("boss", "kid")
    kid.exited = True

    _tick(board)
    assert "session exited" in boss.blocks[0]

    _tick(board)
    assert len(boss.blocks) == 1, "the exit is announced once"


def test_backfill_reads_what_the_next_delivery_carries(tmp_path):
    scope = _start(tmp_path)
    board, boss, kid, _ = _board(tmp_path)
    row = board.subscribe("boss", "kid")
    _report(tmp_path, scope)

    runs = board.runs("boss", ["kid"], since=row["cursor"])
    assert [e["event"] for e in runs["runs"][0]["events"]] == ["reported"]
    assert runs["runs"][0]["cursor"] != row["cursor"]

    listed = board.subscriptions("boss", backfill=True)
    assert [e["event"] for e in listed[0]["events"]] == ["reported"]
    assert board.subscriptions("boss")[0]["cursor"] == row["cursor"], "backfill is a read"

    _tick(board)
    assert "reported" in boss.blocks[0]


def test_the_subscription_cap_is_enforced(tmp_path):
    extra = [FakeSession(f"kid{i}", tmp_path) for i in range(board_mod.MAX_SUBSCRIPTIONS)]
    board, boss, kid, manager = _board(tmp_path, extra=extra)
    manager._children["boss"] = ["kid"] + [s.sdef.name for s in extra]
    for i in range(board_mod.MAX_SUBSCRIPTIONS):
        board.subscribe("boss", f"kid{i}")
    with pytest.raises(board_mod.WatchError) as caught:
        board.subscribe("boss", "kid")
    assert caught.value.status == 409


def test_runs_refuses_what_it_may_not_read(tmp_path):
    _start(tmp_path)
    board, boss, kid, _ = _board(tmp_path)
    result = board.runs("boss", ["kid", "other"])
    assert [row["session"] for row in result["runs"]] == ["kid"]
    assert result["refused"][0]["session"] == "other"


def test_the_routes(tmp_path):
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import api as api_mod
    from claude_launcher.daemon.manager import SessionManager

    _start(tmp_path)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
        board, _, _, _ = _board(tmp_path)
        app["cflow_watch"] = board
        client = TestClient(TestServer(app))
        await client.start_server()
        bearer = {"Authorization": "Bearer sekrit"}
        try:
            sub = await (await client.post(
                "/api/cflow-watch/subscribe", headers=bearer,
                json={"session": "boss", "target": "kid"})).json()
            listed = await (await client.get(
                "/api/cflow-watch/subscriptions?session=boss", headers=bearer)).json()
            cursor = sub["subscription"]["cursor"]
            runs = await (await client.get(
                "/api/cflow-watch/runs?session=boss&targets=kid"
                f"&since={cursor}", headers=bearer)).json()
            refused = await client.post(
                "/api/cflow-watch/subscribe", headers=bearer,
                json={"session": "boss", "target": "other"})
            unauth = await client.get("/api/cflow-watch/subscriptions?session=boss")
            return sub, listed, runs, refused.status, unauth.status
        finally:
            await client.close()

    sub, listed, runs, refused, unauth = asyncio.run(run())
    assert sub["subscription"]["target"] == "kid"
    assert [r["target"] for r in listed["subscriptions"]] == ["kid"]
    assert runs["runs"][0]["version"] == 2
    assert "events" in runs["runs"][0]
    assert refused == 403 and unauth == 401


#: A harness whose command exists on this machine, so ``stage`` accepts the
#: definition without a profile and without launching anything.
def _register_py_harness():
    import sys

    from claude_launcher import store

    store.update(lambda doc: doc.update({
        "harnesses": {"py": {"command": [sys.executable, "-u", "-c",
                                         "import time; time.sleep(60)"]}}
    }))


def test_the_card_and_the_panel_read_the_same_subscriptions(home, tmp_path):
    """The rail row and the detail panel both say what a session watches.

    The record is the watcher's own ledger; what differs is the read — the
    card rides the /api/sessions poll every rail load makes, the panel has
    its own /meta request. Both have to carry the same rows, or the two
    places disagree about a fact one of them is believed for (the bug the
    context reading had, tests/test_ctxsize.py). The cursor stays out: it is
    the next delivery's bookkeeping, not something a reader acts on.
    """
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import api as api_mod
    from claude_launcher.daemon.harness import SessionDef
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    since = "2026-10-21T11:02:39+00:00"
    loops.save_watch("boss", [{
        "target": "kid",
        "kinds": ["reported", "done"],
        "cursor": "20261021-110239-58e6b1:7",
        "since": since,
    }, {
        # the board's own row for a child (claunch-xznwr.2)
        "target": "kid2",
        "auto": "child",
        "kinds": [],
        "cursor": "r:3",
        "since": since,
        "token": "1:2",
        "owed_items": ["choose: which way?"],
        "retire": True,
    }])

    async def run():
        _register_py_harness()
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic(),
                                mesh=MeshManager(mgr))
        mgr.stage(SessionDef(name="boss", harness="py", cwd=str(tmp_path)))
        client = TestClient(TestServer(app))
        await client.start_server()
        bearer = {"Authorization": "Bearer sekrit"}
        try:
            rail = await (await client.get(
                "/api/sessions?view=rail", headers=bearer)).json()
            meta = await (await client.get(
                "/api/sessions/boss/meta", headers=bearer)).json()
            return rail["sessions"][0], meta
        finally:
            await client.close()
            await mgr.shutdown_all()

    row, meta = asyncio.run(run())
    assert row["watch"] == [
        {"target": "kid", "kinds": ["reported", "done"], "since": since,
         "auto": None, "retire": False},
        {"target": "kid2", "kinds": [], "since": since,
         "auto": "child", "retire": True},
    ]
    for shown in row["watch"]:
        for kept_back in ("cursor", "token", "owed_items"):
            assert kept_back not in shown, (kept_back, shown)
    assert meta["watch"] == row["watch"], "the panel and the card agree"


def test_a_session_with_no_subscriptions_carries_an_empty_list(home, tmp_path):
    """Empty, not absent: the page has to tell "watches nothing" from "this
    daemon does not send the field at all" — the second is what a page older
    than the field draws a stale card from."""
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import api as api_mod
    from claude_launcher.daemon.harness import SessionDef
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    async def run():
        _register_py_harness()
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic(),
                                mesh=MeshManager(mgr))
        mgr.stage(SessionDef(name="quiet", harness="py", cwd=str(tmp_path)))
        client = TestClient(TestServer(app))
        await client.start_server()
        bearer = {"Authorization": "Bearer sekrit"}
        try:
            rail = await (await client.get(
                "/api/sessions?view=rail", headers=bearer)).json()
            meta = await (await client.get(
                "/api/sessions/quiet/meta", headers=bearer)).json()
            return rail["sessions"][0], meta
        finally:
            await client.close()
            await mgr.shutdown_all()

    row, meta = asyncio.run(run())
    assert row["watch"] == [] and meta["watch"] == []


# -- gate closed, auto child rows, rotation (claunch-xznwr) ---------------

class TreeManager(FakeManager):
    """A manager that also answers ``children`` (``thread_gates.children_of``)."""

    def children(self, name):
        return list(self._children.get(name, []))


def _tree(tmp_path, kids=("kid",)):
    boss = FakeSession("boss", tmp_path)
    sessions = [boss] + [FakeSession(k, tmp_path) for k in kids]
    manager = TreeManager(sessions, children={"boss": list(kids)})
    return board_mod.WatchBoard(manager, mesh=None), boss, manager


def _pick(cwd, scope, option="left", by="boss"):
    runtime.select(None, option, "ok", caller="user", cwd=str(cwd), scope=scope,
                   now=T0 + 2, by=by)


def test_a_subscribed_gate_that_closes_says_so_and_how(tmp_path):
    scope = _start(tmp_path, chart_text=GATE_CHART)
    board, boss, kid, _ = _board(tmp_path)
    row = board.subscribe("boss", "kid")
    assert any(item.startswith("choose: ") for item in row["owed_items"]), row

    _pick(tmp_path, scope)
    _tick(board)
    closed = [l for l in "\n".join(boss.blocks).splitlines() if "gate closed:" in l]
    assert closed, boss.blocks
    assert "picked left" in closed[0], closed
    assert board.subscriptions("boss")[0]["owed_items"] == []

    _tick(board)
    assert sum("gate closed:" in b for b in boss.blocks) == 1, "said once"


def test_a_timeout_cascade_names_only_the_wait():
    events = [
        {"event": "left", "why": "timeout", "node": "closure-choice", "ts": 5},
        {"event": "left", "why": "timeout", "node": "closure", "ts": 5},
        {"event": "left", "why": "timeout", "node": "round", "ts": 5},
        {"event": "left", "why": "done", "node": "x", "ts": 6},
        {"event": "ask_answered", "node": "impl", "decision": "approve", "by": "u", "ts": 7},
    ]
    assert cflow_watch.closures_in(events) == [
        "closure-choice cancelled by timeout",
        "impl answered approve by u",
    ]


RACE_CHART = """
nodes:
  a: {prompt: 'A task'}
body:
  seq:
    - concurrent:
        settle: race
        branches:
          resolved:
            wait: {probe: [probe-cmd], poll: 30}
          ask:
            choose:
              prompt: which way?
              chooser: user
              options:
                left: {then: a}
"""


def test_a_gate_dropped_by_a_par_race_is_named_once():
    """A par that settles drops its other branches with ``left why="par settled
    (race)"`` on every node below them; only the instance whose gate is open is
    a closure (claunch-p332n)."""
    why = "par settled (race)"
    events = [
        {"event": "waiting", "kind": "ask", "node": "gate/ask-pose", "instance": "g@3", "ts": 1},
        {"event": "left", "why": why, "node": "gate/ask-pose", "instance": "g@3", "ts": 5},
        {"event": "left", "why": why, "node": "gate", "instance": "g@2", "ts": 5},
        # a branch that held no gate: tests racing a timer
        {"event": "left", "why": why, "node": "tests", "instance": "t@9", "ts": 6},
    ]
    assert cflow_watch.closures_in(events) == [
        "gate/ask-pose closed: another branch settled first"]
    # the opening is behind the cursor: the journal ahead of the slice says so
    assert cflow_watch.closures_in(events[1:], events[:1]) == [
        "gate/ask-pose closed: another branch settled first"]
    assert cflow_watch.closures_in(events[1:]) == []


def test_a_concurrent_settled_race_reason_is_understood():
    """claunch-u7zh7.2 renamed par to concurrent; the runtime now writes
    ``concurrent settled (race)`` and the watcher reads it too."""
    why = "concurrent settled (race)"
    events = [
        {"event": "waiting", "kind": "ask", "node": "gate/ask-pose", "instance": "g@3", "ts": 1},
        {"event": "left", "why": why, "node": "gate/ask-pose", "instance": "g@3", "ts": 5},
    ]
    assert cflow_watch.closures_in(events) == [
        "gate/ask-pose closed: another branch settled first"]


def test_a_withdrawn_ask_dropped_by_a_race_is_told_once():
    why = "par settled (race)"
    events = [
        {"event": "waiting", "kind": "ask", "node": "gate", "instance": "g@3", "ts": 1},
        {"event": "ask_withdrawn", "node": "gate", "instance": "g@3", "reason": why, "ts": 5},
        {"event": "left", "why": why, "node": "gate", "instance": "g@3", "ts": 5},
    ]
    assert cflow_watch.closures_in(events) == [f"gate ask withdrawn: {why}"]


def test_reading_tells_a_gate_that_a_race_closed(tmp_path):
    """The real journal: a user choice racing a probe closes when the probe
    settles first, and the read past that names it even though the gate opened
    before the cursor."""
    scope = _start(tmp_path, chart_text=RACE_CHART)
    cwd = str(tmp_path)
    first = cflow_watch.reading(cwd, scope, "")
    assert first["closures"] == [], first
    assert any(item.startswith("choose: ") for item in first["owed"]), first

    runtime.wait_tick(T0 + 30, lambda cmd, cwd: (0, ""), cwd=cwd, scope=scope)
    after = cflow_watch.reading(cwd, scope, first["cursor"])
    assert len(after["closures"]) == 1, after
    assert after["closures"][0].endswith("closed: another branch settled first"), after
    assert cflow_watch.reading(cwd, scope, after["cursor"])["closures"] == []


def test_a_closure_survives_a_board_restart(tmp_path):
    """The owed set lives in loops.json, so a new board (a daemon restart)
    still tells the closure of a gate the old board saw open."""
    scope = _start(tmp_path, chart_text=GATE_CHART)
    board, boss, kid, manager = _board(tmp_path)
    board.subscribe("boss", "kid")
    _tick(board)

    fresh = board_mod.WatchBoard(manager, mesh=None)
    _pick(tmp_path, scope)
    _tick(fresh)
    assert any("gate closed:" in b for b in boss.blocks), boss.blocks


LATE_GATE_CHART = """
nodes:
  a: {prompt: 'A task'}
  b: {prompt: 'B task'}
body:
  seq:
    - a
    - choose:
        prompt: which way?
        chooser: user
        options:
          left: {then: b}
"""


def test_a_parent_gets_a_close_only_row_for_each_child(tmp_path):
    scope = _start(tmp_path, chart_text=LATE_GATE_CHART)
    board, boss, manager = _tree(tmp_path)

    _tick(board)
    rows = board.subscriptions("boss")
    assert [(r["target"], r.get("auto")) for r in rows] == [("kid", board_mod.AUTO_CHILD)]
    _report(tmp_path, scope)          # a -> the choose opens
    _tick(board)
    assert boss.blocks == [], "an auto row does not announce the gate opening"
    assert board.subscriptions("boss")[0]["owed_items"], "but it remembers it"

    _pick(tmp_path, scope)
    _tick(board)
    text = "\n".join(boss.blocks)
    assert "gate closed:" in text and "picked left" in text, text
    assert "[" not in text.split("gate closed:")[0], "no event lines on an auto row"

    manager._children["boss"] = []
    _tick(board)
    assert board.subscriptions("boss") == [], "a child no longer in the tree drops its row"


def test_an_explicit_row_takes_the_place_of_the_auto_one(tmp_path):
    _start(tmp_path, chart_text=GATE_CHART)
    board, boss, manager = _tree(tmp_path)
    manager._children["boss"] = ["kid"]
    board.subscribe("boss", "kid")
    _tick(board)
    rows = board.subscriptions("boss")
    assert [(r["target"], r.get("auto")) for r in rows] == [("kid", None)]


def test_the_config_key_turns_auto_rows_off(tmp_path, monkeypatch):
    _start(tmp_path, chart_text=GATE_CHART)
    board, boss, manager = _tree(tmp_path)
    _tick(board)
    assert board.subscriptions("boss")

    monkeypatch.setattr(board_mod.cfg_store, "daemon_config",
                        lambda: {board_mod.CHILD_GATE_CLOSE_KEY: False})
    _tick(board)
    assert board.subscriptions("boss") == []


def test_auto_rows_do_not_count_against_the_cap(tmp_path):
    kids = [f"kid{i}" for i in range(board_mod.MAX_SUBSCRIPTIONS)]
    board, boss, manager = _tree(tmp_path, kids=kids + ["extra"])
    for k in kids + ["extra"]:
        _start(tmp_path, scope=k)
    _tick(board)
    assert len(board.subscriptions("boss")) == len(kids) + 1
    for k in kids:
        board.subscribe("boss", k)
    with pytest.raises(board_mod.WatchError) as caught:
        board.subscribe("boss", "extra")
    assert caught.value.status == 409
    assert any(r["target"] == "extra" and r.get("auto")
               for r in board.subscriptions("boss"))


def test_rows_past_the_per_tick_ceiling_are_read_in_turn(tmp_path):
    """Before claunch-xznwr the ceiling counted every row it passed, so a
    watcher with more than eight rows never read the ninth."""
    n = board_mod.MAX_TARGETS_PER_TICK + 3
    kids = [f"kid{i}" for i in range(n)]
    board, boss, manager = _tree(tmp_path, kids=kids)
    scopes = {k: _start(tmp_path, scope=k) for k in kids}
    for k in kids:
        board.subscribe("boss", k)
    for k in kids:
        _report(tmp_path, scopes[k])
    _tick(board)
    _tick(board)
    text = "\n".join(boss.blocks)
    for k in kids:
        assert f"{k} [" in text, (k, text)


def test_a_watcher_whose_rows_all_keep_moving_reads_every_one(tmp_path):
    """Rows that move on every tick: the pass must start where the last one
    stopped, or the rows past the ceiling would wait for a quiet tick."""
    n = board_mod.MAX_TARGETS_PER_TICK + 3
    kids = [f"kid{i}" for i in range(n)]
    board, boss, manager = _tree(tmp_path, kids=kids)
    scopes = {k: _start(tmp_path, scope=k, chart_text=LONG_CHART) for k in kids}
    for k in kids:
        board.subscribe("boss", k)
    for _ in range(2):
        for k in kids:
            _report(tmp_path, scopes[k])
        _tick(board)
    text = "\n".join(boss.blocks)
    for k in kids:
        assert f"{k} [" in text, (k, text)


def test_a_child_that_leaves_the_tree_with_its_gate_closing_still_tells_the_parent(tmp_path):
    """Review of claunch-xznwr: a one-shot child that ends drops out of
    ``children_of`` on the same tick its gate closes. Its row must be read once
    more before it goes, or the parent hears nothing at all."""
    scope = _start(tmp_path, chart_text=GATE_CHART)
    board, boss, manager = _tree(tmp_path)
    _tick(board)
    assert board.subscriptions("boss")[0]["owed_items"]

    _pick(tmp_path, scope)
    manager._sessions["kid"].exited = True      # exited, not held: out of the tree
    _tick(board)
    text = "\n".join(boss.blocks)
    assert "kid gate closed:" in text and "picked left" in text, text
    assert board.subscriptions("boss") == [], "the row goes once its last line landed"

    _tick(board)
    assert sum("gate closed:" in b for b in boss.blocks) == 1


def test_a_child_gone_with_its_gate_open_is_told_as_left_the_tree(tmp_path):
    _start(tmp_path, chart_text=GATE_CHART)
    board, boss, manager = _tree(tmp_path)
    _tick(board)

    manager._sessions["kid"].exited = True
    _tick(board)
    text = "\n".join(boss.blocks)
    assert "kid gate closed:" in text and "left the tree" in text, text
    assert board.subscriptions("boss") == []


def test_a_retiring_row_whose_delivery_failed_is_tried_again(tmp_path):
    scope = _start(tmp_path, chart_text=GATE_CHART)
    board, boss, manager = _tree(tmp_path)
    _tick(board)
    _pick(tmp_path, scope)
    manager._sessions["kid"].exited = True
    boss.accept = False
    _tick(board)
    assert board.subscriptions("boss")[0].get("retire") is True
    boss.accept = True
    _tick(board)
    assert any("gate closed:" in b for b in boss.blocks)
    assert board.subscriptions("boss") == []


# -- a gate that opened and closed before the first tick (claunch-xznwr.1) --

def _now_stamp(offset=0.0):
    import datetime as _dt
    at = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(seconds=offset)
    return at.isoformat(timespec="seconds")


def test_a_gate_settled_before_a_new_childs_first_tick_still_tells_the_parent(tmp_path):
    """Review of claunch-xznwr (1): an auto row used to start at the child's
    journal end as the parent first saw it. A child spawned between two ticks
    whose person gate opened and closed in that gap left the parent nothing.
    A child that just appeared is read from its run's first such gate."""
    scope = _start(tmp_path, chart_text=GATE_CHART)
    board, boss, manager = _tree(tmp_path)
    manager._sessions["kid"].created_at = _now_stamp(-5)
    _pick(tmp_path, scope)                       # opened and closed, no tick yet

    _tick(board)
    text = "\n".join(boss.blocks)
    assert "kid gate closed:" in text and "picked left" in text, text
    assert board.subscriptions("boss")[0]["owed_items"] == []

    _tick(board)
    assert sum("gate closed:" in b for b in boss.blocks) == 1, "said once"


def test_a_child_seen_long_after_it_was_made_is_not_replayed(tmp_path):
    """The first board after an upgrade meets children that ran for hours:
    their settled gates are history, and replaying them would flood the
    parent. Only a child made within the fresh window is read from the start."""
    scope = _start(tmp_path, chart_text=GATE_CHART)
    board, boss, manager = _tree(tmp_path)
    manager._sessions["kid"].created_at = _now_stamp(
        -(board_mod.FRESH_CHILD_SECONDS + 60))
    _pick(tmp_path, scope)

    _tick(board)
    _tick(board)
    assert not any("gate closed:" in b for b in boss.blocks), boss.blocks


def test_a_gate_still_open_is_not_told_closed_on_the_first_tick(tmp_path):
    _start(tmp_path, chart_text=GATE_CHART)
    board, boss, manager = _tree(tmp_path)
    manager._sessions["kid"].created_at = _now_stamp(-5)

    _tick(board)
    assert not any("gate closed:" in b for b in boss.blocks), boss.blocks
    assert board.subscriptions("boss")[0]["owed_items"], "the open gate is owed"


def test_settled_gates_pairs_an_opening_with_its_close():
    events = [
        {"event": "entered", "instance": "i0"},
        {"event": "waiting", "kind": "choose", "chooser": "agent", "instance": "i1", "node": "n1"},
        {"event": "selected", "instance": "i1", "node": "n1"},
        {"event": "waiting", "kind": "choose", "chooser": "user", "instance": "i2", "node": "n2"},
        {"event": "selected", "instance": "i2", "node": "n2", "option": "go"},
        {"event": "waiting", "kind": "ask", "ask": "a1", "instance": "i3", "node": "n3"},
        {"event": "ask_timeout", "ask": "a1", "instance": "i3", "node": "n3"},
        {"event": "waiting", "kind": "ask", "ask": "a2", "instance": "i4", "node": "n4"},
        {"event": "ask_answered", "ask": "a2", "instance": "i4", "node": "n4"},
    ]
    found = cflow_watch.settled_gates(events, label=lambda kind, rec: f"{kind}: {rec['node']}")
    assert found == [(3, "choose: n2"), (7, "ask: n4")], found


def test_the_run_reads_of_a_tick_run_off_the_event_loop(tmp_path):
    # claunch-6oxg6 (B): ``_lines`` walks run directories (list_scopes' stat
    # walk, the checkpoint digest); on the loop thread it waited on the disk.
    import threading

    scope = _start(tmp_path)
    board, boss, kid, _ = _board(tmp_path)
    board.subscribe("boss", "kid")
    _report(tmp_path, scope)
    threads = []
    real = board._lines

    def spy(watcher, rows):
        threads.append(threading.current_thread())
        return real(watcher, rows)

    board._lines = spy
    loop_thread = []

    async def run():
        loop_thread.append(threading.current_thread())
        await board.tick()

    asyncio.run(run())
    assert threads and all(t is not loop_thread[0] for t in threads)
    assert len(boss.blocks) == 1


def test_a_row_settled_while_the_tick_read_keeps_its_newer_cursor(tmp_path):
    board, boss, kid, _ = _board(tmp_path)
    board._save("boss", [{"target": "kid", "cursor": "old"}, {"target": "x", "cursor": "a"}])
    rows = board.subscriptions("boss")
    # A delivery settled while ``_lines`` was off the loop: the stored cursor moved.
    board._save("boss", [{"target": "kid", "cursor": "settled"}, {"target": "x", "cursor": "a"}])
    updated = [dict(rows[0]), {**rows[1], "cursor": "b"}]  # this tick changed only ``x``
    merged = board._merge_changed("boss", rows, updated)
    assert [(r["target"], r["cursor"]) for r in merged] == [("kid", "settled"), ("x", "b")]
