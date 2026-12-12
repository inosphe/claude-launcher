"""The board registry: one ``bd serve`` child per board, and its address file.

Three things are pinned here, and each one exists because its absence failed
once:

**The address file's reader.** Six different situations answer ``None`` —
absent, unreadable, malformed, incomplete, another board's record, and one
that does not dial. The definition (``claunch-dxo7j``, ``DESIGN —
bd-serve.addr 정의``) requires exactly that collapse, because one broken
board's file must not stop the dashboard drawing the others. What must NOT
collapse is the LOG: "there is none" is ordinary and silent, and "there is
one and it is broken" is what an operator acts on.

**The recorder.** The address is taken from stdout and then DIALLED again
before it is written: stdout is not a contract, and a regex that goes stale
would otherwise put a dead URL in the file that every later read trusts.

**The stop.** By process GROUP. ``bd serve`` starts a ``bd db-proxy-child``,
and stopping the parent alone leaves the child holding the store open
(claunch-qdceu). The test drives a real group of two processes and checks
that both are gone.

``bd`` never runs. A fake ``spawn`` answers a scripted stdout and a fake
``dial`` answers readiness, so every branch is reachable without a tracker.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from claude_launcher import beads_db
from claude_launcher.daemon import bd_serve

POSIX = os.name != "nt"

# The drain's select loop and the reaper's /proc reads are POSIX-only by design
# (ServeDrain._pump falls back to _drain_text on Windows; _is_orphan_leader
# answers False there). These tests exercise those paths, so they do not run on
# Windows (claunch-5xqhd.3.4.2.1).
posix_only_path = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX 전용 경로(select drain, /proc reaper) -- claunch-5xqhd.3.4.2.1")


# --------------------------------------------------------------------------- #
# a fake serve: scripted stdout, controlled readiness
# --------------------------------------------------------------------------- #
class FakeServe:
    """Stands in for a ``subprocess.Popen`` running ``bd serve``."""

    def __init__(self, lines=(), exit_code=None, stderr=""):
        self.pid = 4321
        self.stdout = list(lines)
        self.stderr = stderr
        self._code = exit_code
        self.killed = False
        self.waited = False

    def poll(self):
        return self._code

    def kill(self):
        self.killed = True
        self._code = -9

    def wait(self, timeout=None):
        self.waited = True
        return self._code


def _manager(tmp_path, *, serve=None, dial=lambda url: True, clock=None,
             identity=lambda record, beads_dir: ""):
    """A manager whose spawn hands back ``serve`` and whose dial is scripted.

    ``identity`` answers the adopt step's process check (claunch-szrmi). The
    records these tests write name fake pids, which the shipped check refuses
    (no ``/proc`` entry), so the default says "ours"; the tests of the check
    itself pass their own.

    ``kill_group`` is stubbed out too: the record this manager writes names a
    pid from the fake (4321), and signalling that number on the machine
    running the tests would kill whatever it actually is. The REAL group kill
    has its own test against a group this module starts itself.
    """
    spawned = []
    killed = []

    def spawn(argv, cwd, extra_env):
        spawned.append({"argv": argv, "cwd": cwd, "env": extra_env})
        return serve

    kwargs = {"spawn": spawn, "dial": dial, "binary": "bd", "identity": identity,
              "kill_group": lambda pgid: (killed.append(pgid), True)[1]}
    if clock is not None:
        kwargs["clock"] = clock
        kwargs["sleep"] = lambda _s: None
        kwargs["ready_timeout"] = 100.0
    manager = bd_serve.ServeManager(**kwargs)
    return manager, spawned


def _ref(tmp_path, board="alpha"):
    """A board whose ``.beads`` directory exists, laid out as the daemon sees it."""
    root = tmp_path / "trees" / board
    beads = root / ".beads"
    beads.mkdir(parents=True, exist_ok=True)
    return beads_db.BoardRef(
        name=board, db=str(beads / "beads.db"), root=str(root))


def _write(beads_dir: Path, **over) -> Path:
    record = {
        "url": "http://127.0.0.1:45199", "pid": 12345, "pgid": 12345,
        "board": "alpha", "started_at": "2026-11-20T06:05:12Z",
        "bd_version": "1.3.4",
    }
    record.update(over)
    return bd_serve.write_record(beads_dir, record)


# --------------------------------------------------------------------------- #
# the reader's six answers
# --------------------------------------------------------------------------- #
def test_an_absent_record_is_no_address_and_says_nothing(tmp_path, caplog):
    beads = _ref(tmp_path).db_path.parent
    assert bd_serve.read_record(beads, "alpha", dial=lambda _u: True) is None
    # The ordinary case is SILENT: a board with no serve is not a problem.
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_a_malformed_record_is_no_address_and_is_logged(tmp_path, caplog):
    beads = _ref(tmp_path).db_path.parent
    (beads / bd_serve.ADDR_FILE).write_text("{not json", encoding="utf-8")
    assert bd_serve.read_record(beads, "alpha", dial=lambda _u: True) is None
    warns = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("not valid JSON" in m for m in warns), warns


def test_a_record_missing_a_key_is_no_address(tmp_path, caplog):
    beads = _ref(tmp_path).db_path.parent
    _write(beads)
    doc = json.loads((beads / bd_serve.ADDR_FILE).read_text())
    doc.pop("pgid")
    (beads / bd_serve.ADDR_FILE).write_text(json.dumps(doc), encoding="utf-8")
    assert bd_serve.read_record(beads, "alpha", dial=lambda _u: True) is None
    assert any("missing" in r.getMessage()
               for r in caplog.records if r.levelname == "WARNING")


def test_another_board_s_record_is_refused(tmp_path, caplog):
    """The one failure that would silently read the WRONG rows."""
    beads = _ref(tmp_path).db_path.parent
    _write(beads, board="beta")
    assert bd_serve.read_record(beads, "alpha", dial=lambda _u: True) is None
    assert any("another board's address" in r.getMessage()
               for r in caplog.records if r.levelname == "WARNING")


def test_a_record_that_does_not_dial_is_no_address(tmp_path, caplog):
    beads = _ref(tmp_path).db_path.parent
    _write(beads)
    assert bd_serve.read_record(
        beads, "alpha", dial=lambda _u: False) is None
    assert any("stale" in r.getMessage()
               for r in caplog.records if r.levelname == "WARNING")


def test_the_whole_record_is_returned_when_it_dials(tmp_path):
    beads = _ref(tmp_path).db_path.parent
    _write(beads)
    doc = bd_serve.read_record(beads, "alpha", dial=lambda _u: True)
    assert doc["url"] == "http://127.0.0.1:45199"
    assert doc["pgid"] == 12345
    # The dolt port is NOT in the record: bd serve re-picks it on every start
    # (measured: 44655 -> 45983), so a cached one names a dead socket.
    assert "dolt_port" not in doc


# --------------------------------------------------------------------------- #
# readiness
# --------------------------------------------------------------------------- #
def test_readiness_is_the_ready_route_never_healthz(monkeypatch):
    """``/healthz`` stays 200 with the database gone, so it is never the probe."""
    seen = []

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(url, timeout=None):
        seen.append(url)
        return Resp()

    monkeypatch.setattr(bd_serve.urllib.request, "urlopen", urlopen)
    assert bd_serve.dial_ready("http://127.0.0.1:45199")
    assert seen == ["http://127.0.0.1:45199" + bd_serve.READY_PATH]
    assert "healthz" not in seen[0]


def test_a_connection_refused_dial_is_not_ready(monkeypatch):
    def urlopen(url, timeout=None):
        raise ConnectionRefusedError("nobody home")

    monkeypatch.setattr(bd_serve.urllib.request, "urlopen", urlopen)
    assert bd_serve.dial_ready("http://127.0.0.1:45199") is False


# --------------------------------------------------------------------------- #
# the recorder
# --------------------------------------------------------------------------- #
def test_start_records_only_the_address_it_dialled(tmp_path):
    """stdout's address is dialled again; only the one that answers is written."""
    beads = _ref(tmp_path).db_path.parent
    serve = FakeServe(lines=["Warning: info\n",
                             "bd serve: listening on http://127.0.0.1:45199\n"])
    answers = {"http://127.0.0.1:45199": False}

    def dial(url):
        answers[url] = True      # answers on the second call
        return answers[url]

    manager, spawned = _manager(tmp_path, serve=serve, dial=dial)
    ref = _ref(tmp_path)
    state = manager.start("alpha", ref)

    assert state.state == "running", state
    assert state.url == "http://127.0.0.1:45199"
    doc = json.loads((beads / bd_serve.ADDR_FILE).read_text())
    assert doc["url"] == "http://127.0.0.1:45199"
    assert doc["board"] == "alpha"
    assert doc["pid"] == 4321
    assert set(bd_serve.REQUIRED_KEYS) <= set(doc)
    # --addr 127.0.0.1:0: the port is bd's to choose, and the file is how the
    # rest of us learn it.
    assert spawned[0]["argv"] == ["bd", "serve", "--addr", "127.0.0.1:0"]
    assert spawned[0]["env"]["BD_NO_ANALYTICS"] == "1"


def test_an_address_that_never_answers_is_never_written(tmp_path):
    beads = _ref(tmp_path).db_path.parent
    serve = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45199\n"])
    manager, _ = _manager(
        tmp_path, serve=serve, dial=lambda _u: False,
        clock=iter(range(0, 10**6)).__next__)
    state = manager.start("alpha", _ref(tmp_path))
    assert state.state == "failed"
    assert "never answered" in state.detail
    assert not (beads / bd_serve.ADDR_FILE).exists()
    assert serve.killed


def test_upstream_s_refusal_is_reported_in_its_own_words(tmp_path):
    """An embedded Dolt board cannot be served; that sentence is the value."""
    beads = _ref(tmp_path).db_path.parent
    serve = FakeServe(
        lines=[], exit_code=1,
        stderr='Error: operation "serve" not supported by the embedded-dolt '
               'backend: bd serve requires a Dolt SQL server; this workspace '
               'uses embedded Dolt\n')
    manager, _ = _manager(tmp_path, serve=serve)
    state = manager.start("alpha", _ref(tmp_path))
    assert state.state == "failed"
    assert "embedded-dolt backend" in state.detail
    assert "serve\" not supported" in state.detail
    assert not (beads / bd_serve.ADDR_FILE).exists()


def test_a_serve_already_answering_is_adopted_not_duplicated(tmp_path):
    """A daemon restart must not orphan (or double) a serve it started."""
    beads = _ref(tmp_path).db_path.parent
    _write(beads, pid=999, pgid=999, url="http://127.0.0.1:45200")
    manager, spawned = _manager(tmp_path, serve=None, dial=lambda _u: True)
    state = manager.start("alpha", _ref(tmp_path))
    assert state.state == "running"
    assert state.pid == 999
    assert spawned == []           # nothing was started
    assert "adopted" in state.detail


def test_a_board_with_no_beads_directory_fails_before_spawning(tmp_path):
    ref = beads_db.BoardRef(
        name="gone", db=str(tmp_path / "nothing" / ".beads" / "beads.db"),
        root=str(tmp_path / "nothing"))
    manager, spawned = _manager(tmp_path, serve=None)
    state = manager.start("gone", ref)
    assert state.state == "failed"
    assert "no .beads directory" in state.detail
    assert spawned == []


# --------------------------------------------------------------------------- #
# the stop: by process group
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(
    not POSIX or not os.path.isdir("/proc"),
    reason="process groups and a /proc to read them from")
def test_stop_kills_the_whole_group_not_only_the_parent():
    """``bd serve`` starts a ``bd db-proxy-child``; both must go.

    A real two-process group is started here, because the failure this pins
    is a KERNEL fact: killing the leader leaves the second member running and
    holding whatever it held. A fake Popen cannot show that.
    """
    # A leader plus a member, both in the leader's group — the shape
    # `bd serve` + `bd db-proxy-child` has, and the whole point of killing the
    # group rather than the pid. Non-interactive bash keeps its jobs in its own
    # group, and `start_new_session` makes that group the leader's.
    script = "sleep 60 & sleep 60; wait"
    leader = subprocess.Popen(
        ["bash", "-c", script],
        start_new_session=True, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    try:
        pgid = os.getpgid(leader.pid)
        members = _group_members(pgid)
        for _ in range(50):
            if len(members) >= 2:
                break
            time.sleep(0.1)
            members = _group_members(pgid)
        assert len(members) >= 2, f"expected a group of two, got {members}"
        assert bd_serve.kill_process_group(pgid, grace=1.0) is True
        for _ in range(50):
            if not _group_alive_running(pgid):
                break
            time.sleep(0.1)
        assert not _group_alive_running(pgid), (
            f"group members survived — a pid kill only: {_group_members(pgid)}")
    finally:
        if leader.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(os.getpgid(leader.pid), signal.SIGKILL)
            leader.wait()


def _group_members(pgid: int) -> list:
    out = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="utf-8") as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
            state, pgrp = fields[0], int(fields[2])
        except (OSError, IndexError, ValueError):
            continue
        if pgrp == pgid and state != "Z":
            out.append(int(entry))
    return out


def _group_alive_running(pgid: int) -> bool:
    """The module's own test: a zombie does not count as alive."""
    return bd_serve._group_alive(pgid)


def test_stop_drops_the_record_and_the_setting(tmp_path, monkeypatch):
    from claude_launcher import store

    doc = {}
    monkeypatch.setattr(store, "load", lambda: dict(doc))
    saved = {}

    def update(mutator):
        mutator(doc)
        saved.update(doc)
        return doc

    monkeypatch.setattr(store, "update", update)
    beads = _ref(tmp_path).db_path.parent
    _write(beads)
    beads_db.set_bd_serve("alpha", "http://127.0.0.1:45199")
    assert beads_db.bd_serve_url("alpha") == "http://127.0.0.1:45199"

    manager, _ = _manager(tmp_path, serve=None)
    state = manager.stop("alpha", _ref(tmp_path))
    assert state.state == "stopped"
    assert not (beads / bd_serve.ADDR_FILE).exists()
    assert beads_db.bd_serve_url("alpha") is None


# --------------------------------------------------------------------------- #
# the setting
# --------------------------------------------------------------------------- #
def test_the_setting_round_trips_and_an_empty_value_drops_it(monkeypatch):
    from claude_launcher import store

    doc = {}
    monkeypatch.setattr(store, "load", lambda: dict(doc))

    def update(mutator):
        mutator(doc)
        return doc

    monkeypatch.setattr(store, "update", update)
    beads_db.set_bd_serve("alpha", "  http://127.0.0.1:45199  ")
    assert beads_db.bd_serve_url("alpha") == "http://127.0.0.1:45199"
    # Another board is untouched: the key is per board.
    assert beads_db.bd_serve_url("beta") is None
    assert beads_db.clear_bd_serve("alpha") is True
    assert beads_db.bd_serve_url("alpha") is None
    # The section goes with the last entry rather than lingering empty.
    assert "beads" not in doc


def test_an_empty_write_on_a_fresh_document_writes_nothing(monkeypatch):
    from claude_launcher import store

    doc = {}
    monkeypatch.setattr(store, "load", lambda: dict(doc))
    monkeypatch.setattr(store, "update", lambda m: (m(doc), doc)[1])
    assert beads_db.clear_bd_serve("alpha") is False
    assert doc == {}


# --------------------------------------------------------------------------- #
# what the view reads
# --------------------------------------------------------------------------- #
def test_the_state_a_view_draws_carries_the_reason_it_failed(tmp_path):
    serve = FakeServe(lines=[], exit_code=1,
                      stderr="Error: no beads database found\n")
    manager, _ = _manager(tmp_path, serve=serve)
    manager.start("alpha", _ref(tmp_path))
    row = manager.state("alpha").to_dict()
    assert row["board"] == "alpha"
    assert row["state"] == "failed"
    assert "no beads database found" in row["detail"]
    # A board nobody asked about is `stopped`, not an error.
    assert manager.state("beta").state == "stopped"


def test_the_state_set_is_the_contract_the_card_switches_on(tmp_path, caplog):
    """``state`` is a contract, not a free-form word.

    ``beadsServeStateLine`` in ``app.js`` switches on these five strings, and
    a sixth falls through to "not served here" — the row stops saying what is
    happening. So the set is pinned here: adding a state has to be a
    deliberate change on both sides.
    """
    assert bd_serve.SERVE_STATES == (
        "stopped", "starting", "running", "stopping", "failed")
    # Every state the module can produce is in the set.
    for state in bd_serve.SERVE_STATES:
        assert bd_serve.ServeState(board="alpha", state=state).to_dict()[
            "state"] == state
    # A state outside it is REPORTED, not served: one broken row must not
    # blank the other boards on the same answer.
    #
    # This branch draws "I do not know" as "failed" — so a sixth state added
    # on the server without a card change shows up to the operator as a
    # FAILURE, and the log line is the only thing that tells the two apart.
    # That is the trade: a wrong `failed` row is rejected at the first report,
    # an invisible row is not.
    row = bd_serve.ServeState(board="alpha", state="exploded").to_dict()
    assert row["state"] == "failed"
    assert row["board"] == "alpha"
    assert any("not one of" in r.getMessage()
               for r in caplog.records if r.levelname == "ERROR")


def test_the_downgrade_log_carries_its_own_prescription(caplog):
    """The ``failed`` downgrade keeps the ``why`` where the change is made.

    Downgrading an unknown state to ``failed`` is a trade, and the trade is
    only defensible while the log says THREE things: the value that was not
    understood, the set it was measured against, and what a sixth state
    actually needs (a card change and a ``SERVE_STATES`` entry). Without the
    last, a later reader sees only "unknown became failed" and cannot tell a
    deliberate downgrade from a half-finished rename.

    This is a test of a LOG LINE, which is unusual on purpose: the sentence
    is the only thing that keeps the two apart at runtime
    (``ServeState.to_dict``), so it is part of the behaviour rather than a
    comment about it.
    """
    caplog.set_level("ERROR")
    bd_serve.ServeState(board="alpha", state="weird").to_dict()
    text = caplog.text
    assert "weird" in text, "the log does not name the value it did not know"
    assert "SERVE_STATES" in text, (
        "the log does not name the set a sixth state would have to join")
    assert "card change" in text, (
        "the log does not say what a sixth state needs beyond the set — "
        "the prescription is the half a rename would silently drop")
    assert "failed" in text, "the log does not say what it reported instead"


def _boot(tmp_path, monkeypatch, boards, settings, *, answers=False):
    """Run ``bootstrap`` over ``boards`` with ``settings`` as the file.

    ``boards`` maps a name to ``(server_mode, stored_address_or_None)``.
    Returns the boards started and the settings as they stand afterwards, so
    a test can assert the MIGRATION and not only the starts.
    """
    from claude_launcher import store, workspaces

    rows = []
    for name, (server, _url) in boards.items():
        root = tmp_path / "trees" / name
        (root / ".beads").mkdir(parents=True)
        (root / ".beads" / "beads.db").write_text("", encoding="utf-8")
        # The board's own mode, read through the canon this module reads.
        (root / ".beads" / "metadata.json").write_text(
            json.dumps({"dolt_mode": "server" if server else "embedded"}),
            encoding="utf-8")
        if server:
            (root / ".beads" / "config.yaml").write_text(
                "dolt:\n  shared-server: true\n", encoding="utf-8")
        else:
            (root / ".beads" / "config.yaml").write_text(
                "dolt:\n  shared-server: false\n", encoding="utf-8")
        rows.append(workspaces.Workspace(name=name, path=str(root)))
    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: rows)

    server_rows = {"beads": {"bd_serve": {
        k: v for k, (_server, v) in boards.items() if v}}}
    monkeypatch.setattr(store, "load", lambda: server_rows)

    started = []

    class Recorder(bd_serve.ServeManager):
        def start(self, board, ref):
            started.append(board)
            return bd_serve.ServeState(
                board=board, state="running", url="http://127.0.0.1:46000")

    # The D3 check (`_answers`) dials through the MODULE's `dial_ready`, not
    # the manager's injected one, so it is stubbed here too: a fixture that
    # lets the real one run makes a real socket call and spends DIAL_TIMEOUT
    # getting its answer. `answers` is the answer the test wants.
    monkeypatch.setattr(bd_serve, "dial_ready",
                        lambda url, timeout=2.0: answers)
    bd_serve.bootstrap(Recorder(spawn=lambda *a: None, dial=lambda _u: True))
    from claude_launcher import beads_db
    return started, beads_db.bd_serve_all()


def test_bootstrap_serves_every_server_mode_board_whatever_the_setting_said(
        tmp_path, monkeypatch):
    """The setting is not the gate any more: the board's MODE is.

    claunch-k4trz item 3. A server-mode board is served because of what it
    is; a board with no stored entry used to be served by nothing at all,
    which is why a healthy machine still had a slow dashboard.
    """
    started, stored = _boot(
        tmp_path, monkeypatch,
        {"alpha": (True, None), "beta": (True, "http://127.0.0.1:45199")},
        {},)
    assert sorted(started) == ["alpha", "beta"]
    # EVERY served board's address is written, not only the one that had an
    # old value: the reader goes by this setting, so a running serve with no
    # entry is a child nobody reads.
    assert stored["alpha"] == "http://127.0.0.1:46000", stored
    # And beta's stored value was migrated to the address its own serve
    # answered on: the old one named the previous child's dead port.
    assert stored["beta"] == "http://127.0.0.1:46000"


def test_bootstrap_drops_the_stored_entry_of_a_board_that_is_not_server_mode(
        tmp_path, monkeypatch):
    """The MIGRATION: the removed switch's leftovers go, and it is logged.

    The leader's condition on this round was that the stored values be
    MIGRATED rather than merely ignored. A non-server-mode board cannot be
    served at all, so its entry is the switch's leftover and is removed —
    once, at boot, with a line naming the board.
    """
    # Nothing answers at that address (a real dial is made, so a loopback
    # port nobody listens on is the honest fixture for "a dead leftover").
    started, stored = _boot(
        tmp_path, monkeypatch,
        {"alpha": (False, "http://127.0.0.1:1")}, {})
    assert started == []
    assert stored == {}, f"the leftover entry survived: {stored}"


def test_bootstrap_starts_one_serve_when_an_old_default_pin_aliases_the_board(
        tmp_path, monkeypatch):
    """The transition (claunch-58gv7): the config still carries the retired
    ``claunch-default`` pin on the workspace's own store and its serve key,
    because the startup pass has not run (or was refused). Bootstrap serves
    the workspace board once and nothing under the retired name -- one serve
    per ``.beads`` -- and leaves the retired keys for that pass."""
    from claude_launcher import beads_db, store, workspaces

    root = tmp_path / "trees" / "claunch"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "metadata.json").write_text(
        json.dumps({"dolt_mode": "server"}), encoding="utf-8")
    (root / ".beads" / "config.yaml").write_text(
        "dolt:\n  shared-server: true\n", encoding="utf-8")
    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: [
        workspaces.Workspace(name="claunch", path=str(root))])
    retired = beads_db.RETIRED_DEFAULT_BOARD
    doc = {"beads": {
        "boards": {retired: str(root / ".beads" / "beads.db")},
        "bd_serve": {retired: "http://127.0.0.1:1"}}}
    monkeypatch.setattr(store, "load", lambda: doc)
    monkeypatch.setattr(bd_serve, "dial_ready", lambda url, timeout=2.0: False)
    started = []

    class Recorder(bd_serve.ServeManager):
        def start(self, board, ref):
            started.append(board)
            return bd_serve.ServeState(
                board=board, state="running", url="http://127.0.0.1:46000")

    bd_serve.bootstrap(Recorder(spawn=lambda *a: None, dial=lambda _u: True))
    assert started == ["claunch"]


def test_bootstrap_keeps_an_operators_own_serve_on_a_non_server_board(
        tmp_path, monkeypatch):
    """D3: the operator runs the serve; the daemon must not drop the address.

    The switch's leftovers and a handover look identical in the file — one
    string — so they are told apart by whether anything ANSWERS. A live
    address is somebody's serve and is left alone; a dead one is cleaned up.
    """
    started, stored = _boot(
        tmp_path, monkeypatch,
        {"alpha": (False, "http://127.0.0.1:45199")}, {}, answers=True)
    assert started == [], "a non-server-mode board was served anyway"
    assert stored == {"alpha": "http://127.0.0.1:45199"}, (
        "the operator's own serve address was dropped")


def test_bootstrap_leaves_an_entry_for_a_board_it_cannot_find(
        tmp_path, monkeypatch):
    """An entry naming no board is reported, not silently deleted.

    Nothing can be started for it and nothing can verify it, so removing it
    would destroy the only record that someone once asked for it.
    """
    from claude_launcher import store, workspaces

    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: [])
    monkeypatch.setattr(store, "load", lambda: {
        "beads": {"bd_serve": {"ghost": "http://127.0.0.1:45199"}}})
    started = []

    class Recorder(bd_serve.ServeManager):
        def start(self, board, ref):
            started.append(board)
            return bd_serve.ServeState(board=board)

    bd_serve.bootstrap(Recorder(spawn=lambda *a: None, dial=lambda _u: True))
    assert started == []
    from claude_launcher import beads_db
    assert beads_db.bd_serve_url("ghost") == "http://127.0.0.1:45199"


# --------------------------------------------------------------------------- #
# the stderr drain: the pipe is read for the child's whole life
# --------------------------------------------------------------------------- #
class _StreamingServe(FakeServe):
    """A fake serve whose stderr is a REAL pipe a test can flood."""

    def __init__(self, lines=(), exit_code=None):
        read_fd, write_fd = os.pipe()
        super().__init__(lines=lines, exit_code=exit_code)
        self.stderr = os.fdopen(read_fd, "r", encoding="utf-8", errors="replace")
        self._write_fd = write_fd

    def flood(self, text: str) -> None:
        with os.fdopen(os.dup(self._write_fd), "w", encoding="utf-8") as w:
            w.write(text)
            w.flush()

    def shut_writer(self) -> None:
        with contextlib.suppress(OSError):
            os.close(self._write_fd)
            self._write_fd = -1


@posix_only_path
def test_stderr_is_read_while_the_child_runs_not_only_after_it_exits(tmp_path):
    """A serve that fills its stderr pipe must not block the daemon.

    The defect this pins: `_popen_serve` piped stderr and nothing read it
    until the process exited. Past ~64KB the child blocks inside `write()` —
    alive, holding the store, answering nothing.
    """
    beads = _ref(tmp_path).db_path.parent
    serve = _StreamingServe(
        lines=["http://127.0.0.1:45999\n"], exit_code=None)
    manager, _ = _manager(tmp_path, serve=serve, dial=lambda _u: True)
    state = manager.start("alpha", _ref(tmp_path))
    assert state.state == "running", state.detail

    # 1 MiB: far past a 64KB pipe buffer. Written on a thread so a pipe with
    # no reader BLOCKS THE WRITER (the defect) instead of wedging the test —
    # the assertion below then fails on the missing log rather than hanging.
    payload = ("x" * 79 + "\n") * (1024 * 1024 // 80)
    wrote = threading.Event()

    def flood() -> None:
        try:
            serve.flood(payload)
            serve.shut_writer()
        finally:
            wrote.set()

    threading.Thread(target=flood, daemon=True).start()
    assert wrote.wait(10.0), (
        "the 1 MiB write never finished: the stderr pipe filled and nothing read it")

    log = bd_serve.log_path(beads)
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if log.exists() and log.stat().st_size >= 64 * 1024:
            break
        time.sleep(0.02)
    assert log.exists(), "no stderr log was written"
    assert log.stat().st_size >= 64 * 1024, (
        f"log is {log.stat().st_size} bytes: the pipe filled and stopped")
    manager.stop("alpha")


@posix_only_path
def test_the_log_is_bounded_and_rotates_once(tmp_path, monkeypatch):
    """A chatty serve must not grow one unbounded file."""
    beads = _ref(tmp_path).db_path.parent
    monkeypatch.setattr(bd_serve, "LOG_MAX_BYTES", 2048)
    path = bd_serve.log_path(beads)
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, "r", encoding="utf-8", errors="replace")
    drain = bd_serve.ServeDrain(stream, path, max_bytes=2048).start()
    with os.fdopen(write_fd, "w", encoding="utf-8") as w:
        for _ in range(200):
            w.write("y" * 100 + "\n")
    # Wait for the reader to consume what was written. Closing the drain first
    # would close the pipe under the pump and cut the test short.
    deadline = time.time() + 5.0
    while time.time() < deadline and len(drain.lines) < 200:
        time.sleep(0.02)
    drain.close()
    rotated = path.with_name(path.name + ".1")
    assert len(drain.lines) == 200, f"read {len(drain.lines)} of 200 lines"
    assert rotated.exists(), "the log grew past its cap without rotating"
    assert path.exists()
    assert max(path.stat().st_size, rotated.stat().st_size) <= 4096


def test_a_failed_start_still_reports_upstreams_sentence_from_the_drain(tmp_path):
    """The drain consumes stderr, so the failure detail must come from it."""
    beads = _ref(tmp_path).db_path.parent
    serve = _StreamingServe(lines=[], exit_code=1)
    manager, _ = _manager(tmp_path, serve=serve)
    serve.flood(
        'Error: operation "serve" not supported by the embedded-dolt '
        'backend\n')
    serve.shut_writer()
    state = manager.start("alpha", _ref(tmp_path))
    assert state.state == "failed"
    assert "embedded-dolt backend" in state.detail, state.detail
    assert not (beads / bd_serve.ADDR_FILE).exists()


@posix_only_path
def test_stop_closes_the_drain(tmp_path):
    """The reader must not outlive the child it belongs to."""
    beads = _ref(tmp_path).db_path.parent
    serve = _StreamingServe(lines=["http://127.0.0.1:45998\n"])
    manager, _ = _manager(tmp_path, serve=serve, dial=lambda _u: True)
    assert manager.start("alpha", _ref(tmp_path)).state == "running"
    drain = manager._drains["alpha"]
    manager.stop("alpha")
    assert "alpha" not in manager._drains
    assert drain._thread is not None and not drain._thread.is_alive()


@posix_only_path
def test_a_stop_does_not_throw_away_the_last_line_the_child_wrote(tmp_path):
    """A closing drain still reports what was already in the pipe.

    ``_exit_reason`` closes the drain and THEN reads its lines, so a stop that
    beat the reader must not take the sentence with it. The line here has no
    trailing newline: it is the shape a dying child leaves behind, and the
    pump emits it from its buffer rather than from a completed line.

    This was a real flake, not a hypothetical: ``close()`` set a flag the loop
    consulted at the TOP, so whenever the close won the race the last
    sentence disappeared and the ``failed`` row said only "bd serve exited
    (1)" — dropping the very text the drain exists to keep.
    """
    beads = _ref(tmp_path).db_path.parent
    path = bd_serve.log_path(beads)
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, "r", encoding="utf-8", errors="replace")
    drain = bd_serve.ServeDrain(stream, path).start()
    with os.fdopen(write_fd, "w", encoding="utf-8") as w:
        w.write('Error: operation "serve" not supported by the '
                'embedded-dolt backend')
        w.flush()
        # Close IMMEDIATELY — this is the race: nothing has been read yet.
        drain.close(timeout=2.0)
    assert any("embedded-dolt backend" in line for line in drain.lines), (
        f"the stop dropped the child's last words; lines={drain.lines!r}")


# --------------------------------------------------------------------------- #
# item 2: the status row says whether the serve ANSWERED
# --------------------------------------------------------------------------- #
def test_a_running_serve_that_answers_is_ready_with_its_latency():
    """The row carries the answer, not only the manager's opinion."""
    manager = bd_serve.ServeManager(spawn=lambda *a: None, dial=lambda _u: True)
    manager._states["alpha"] = bd_serve.ServeState(
        board="alpha", state="running", url="http://127.0.0.1:45001", pid=9)
    rows = bd_serve.status_rows(
        manager, [{"board": "alpha"}], dial=lambda url: (True, 9.9))
    assert rows[0]["health"] == bd_serve.HEALTH_READY
    assert rows[0]["latency_ms"] == 9.9
    assert rows[0]["pid"] == 9


def test_a_slow_serve_is_slow_not_ready():
    """A serve that answers late is answering, and badly.

    The distinction is the card's whole value: measured 2026-11-21, a wedged
    serve answered nothing while a healthy one answered in 9.9 ms, and the
    card could tell neither from the other.
    """
    manager = bd_serve.ServeManager(spawn=lambda *a: None, dial=lambda _u: True)
    manager._states["alpha"] = bd_serve.ServeState(
        board="alpha", state="running", url="http://127.0.0.1:45002")
    rows = bd_serve.status_rows(
        manager, [{"board": "alpha"}], dial=lambda url: (True, 4210.5))
    assert rows[0]["health"] == bd_serve.HEALTH_SLOW
    assert rows[0]["latency_ms"] == 4210.5


def test_a_running_serve_that_does_not_answer_says_so():
    """The defect the round exists for: alive, and answering nothing."""
    manager = bd_serve.ServeManager(spawn=lambda *a: None, dial=lambda _u: True)
    manager._states["alpha"] = bd_serve.ServeState(
        board="alpha", state="running", url="http://127.0.0.1:45003")
    rows = bd_serve.status_rows(
        manager, [{"board": "alpha"}], dial=lambda url: (False, None))
    assert rows[0]["health"] == bd_serve.HEALTH_NOT_ANSWERING
    assert rows[0]["state"] == "running", (
        "the manager's own state must still be reported: 'I spawned it' and "
        "'it answered' are different facts and the row carries both")


def test_a_board_nothing_was_tried_for_is_unknown_not_failed():
    """'Nothing was tried' and 'we tried and it failed' are different rows."""
    manager = bd_serve.ServeManager(spawn=lambda *a: None, dial=lambda _u: True)
    rows = bd_serve.status_rows(
        manager, [{"board": "alpha"}], dial=lambda url: (True, 1.0))
    assert rows[0]["health"] == bd_serve.HEALTH_UNKNOWN
    assert rows[0]["state"] == "stopped"


def test_the_health_set_is_the_contract_the_card_styles_on():
    """`app.js` colours these four strings; a fifth needs a style too."""
    assert bd_serve.HEALTH_STATES == (
        "ready", "slow", "not-answering", "unknown")
    for health in bd_serve.HEALTH_STATES:
        row = bd_serve.ServeState(board="alpha", health=health).to_dict()
        assert row["health"] == health
    # Empty means nobody dialled, and the row says `unknown` rather than
    # leaving the key out — the card reads it unconditionally.
    assert bd_serve.ServeState(board="alpha").to_dict()["health"] == "unknown"


def test_servable_is_server_mode_only(tmp_path):
    """`mismatch` is deliberately not served: its files disagree."""
    from claude_launcher import beads_db

    def board(name, shared: bool) -> beads_db.BoardRef:
        root = tmp_path / name
        (root / ".beads").mkdir(parents=True)
        (root / ".beads" / "beads.db").write_text("", encoding="utf-8")
        (root / ".beads" / "metadata.json").write_text(
            json.dumps({"dolt_mode": "server" if shared else "embedded"}),
            encoding="utf-8")
        (root / ".beads" / "config.yaml").write_text(
            "dolt:\n  shared-server: %s\n" % ("true" if shared else "false"),
            encoding="utf-8")
        return beads_db.BoardRef(name=name, db=str(root / ".beads" / "beads.db"),
                                 root=str(root))

    assert bd_serve.servable(Path(board("srv", True).db).parent) is True
    assert bd_serve.servable(Path(board("emb", False).db).parent) is False


# --------------------------------------------------------------------------- #
# the children outlive the daemon unless somebody stops them (claunch-k4trz)
# --------------------------------------------------------------------------- #
def test_stop_all_stops_every_board_the_daemon_knows(tmp_path):
    """The teardown call: one stop per board, and no board left running.

    ``start_new_session`` makes each child its own session leader, so nothing
    about the daemon's death reaches it — ``stop_all`` is the only thing
    between a clean shutdown and an orphan holding its store open. Measured on
    a real daemon: two children survived, each still answering on its port.
    """
    a, b = _ref(tmp_path, "alpha"), _ref(tmp_path, "beta")
    manager, spawned = _manager(
        tmp_path, serve=FakeServe(lines=["bd serve listening on http://127.0.0.1:45001"]))
    assert manager.start("alpha", a).state == "running"
    assert manager.start("beta", b).state == "running"
    assert len(spawned) == 2

    stopped = manager.stop_all()

    assert sorted(s.board for s in stopped) == ["alpha", "beta"]
    assert all(s.state == "stopped" for s in stopped)
    # The RECORD goes too: a record naming a dead pid sends the next daemon's
    # start() down the adopt branch against a process that is not there.
    for ref in (a, b):
        assert bd_serve.read_record(Path(ref.db).parent, ref.name,
                                    dial=lambda _u: True) is None


def test_stop_all_leaves_a_board_it_never_owned_alone(tmp_path):
    """A record it did not write is NOT evidence of a serve it may stop.

    The first version of ``stop_all`` took the registry's boards as an
    argument, so a daemon started under pytest walked the REAL registry,
    found the live claunch board's record, and cleared that address file
    while the serve answered 200 (measured — and it emptied the file this
    round's own invariant test watches). Ownership is the manager's own
    bookkeeping; the orphan case is ``reap_orphans``.
    """
    ref = _ref(tmp_path, "gamma")
    beads = Path(ref.db).parent
    _write(beads, board="gamma", pid=4242, pgid=4242)
    manager, _ = _manager(tmp_path, serve=FakeServe())
    killed = []
    manager._killpg = lambda pgid: (killed.append(pgid), True)[1]

    assert manager.stop_all() == []

    assert killed == [], "a board this manager never owned was signalled"
    assert bd_serve.read_record(beads, "gamma", dial=lambda _u: True) is not None, (
        "a board this manager never owned lost its address record")


@posix_only_path
def test_the_reaper_only_kills_a_leader_whose_parent_is_gone(tmp_path, monkeypatch):
    """A live daemon's child is left ALONE — the two-daemon case.

    ``_is_orphan_leader`` is the whole safety property: a serve whose ppid is
    still a live daemon is somebody's, and reaping it would take a working
    board out from under that daemon.
    """
    # THIS process is a live parent: a child of it is not an orphan.
    child = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"],
                             start_new_session=True)
    try:
        time.sleep(0.2)
        assert bd_serve._is_orphan_leader(child.pid, child.pid) is False
        # Not a group leader => this module never spawned it (an operator's
        # own `bd serve`), so it is not ours to kill.
        assert bd_serve._is_orphan_leader(child.pid, child.pid + 999) is False
    finally:
        child.kill()
        child.wait()

    # And a REAL orphan: a child whose parent has exited is re-parented.
    # The intermediate's OWN stdout is a pipe this side holds open, so the
    # orphan must not inherit it — otherwise reading to EOF blocks on a
    # process that is still alive (the first version of this test hung 30s
    # here). Read the one line and stop.
    script = (
        "import subprocess, sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(30)'],"
        " start_new_session=True, stdin=subprocess.DEVNULL,"
        " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "print(p.pid, flush=True)\n"
    )
    bridge = subprocess.Popen([sys.executable, "-c", script],
                              stdout=subprocess.PIPE, text=True)
    orphan = int(bridge.stdout.readline().strip())
    bridge.stdout.close()
    bridge.wait(timeout=10)
    try:
        time.sleep(0.3)
        assert bd_serve._is_orphan_leader(orphan, orphan) is True, (
            "a serve whose parent exited was not recognised as an orphan "
            f"(ppid={bd_serve._parent_ppid(orphan)})")
    finally:
        with contextlib.suppress(OSError):
            os.kill(orphan, signal.SIGKILL)


def test_reap_orphans_kills_what_a_dead_daemon_left(tmp_path, monkeypatch):
    """The SIGKILLed-daemon path: no teardown ran, so boot does the sweep."""
    ref = _ref(tmp_path, "alpha")
    beads = Path(ref.db).parent
    _write(beads, board="alpha", pid=5555, pgid=5555)
    killed = []
    monkeypatch.setattr(bd_serve, "_is_orphan_leader",
                        lambda pid, pgid: pid == 5555 and pgid == 5555)
    # The record names a pid this test never started: the identity check
    # (start time, command line, cwd -- claunch-i852j) is pinned in
    # test_bd_serve_orphan_reclaim.py, and here it is held open.
    monkeypatch.setattr(bd_serve, "_not_the_recorded_serve", lambda *a: "")
    monkeypatch.setattr(
        bd_serve.beads_db, "listing",
        lambda root=None: [{"board": "alpha", "db": ref.db, "root": ref.root}],
    )

    reaped = bd_serve.reap_orphans(kill_group=lambda pgid: (killed.append(pgid), True)[1])

    assert killed == [5555]
    assert [r["board"] for r in reaped] == ["alpha"]
    assert bd_serve.read_record(beads, "alpha", dial=lambda _u: True) is None


def test_the_reaper_leaves_a_serve_that_is_not_an_orphan(tmp_path, monkeypatch):
    """Its parent is alive or its record is gone — either way, nothing to do."""
    ref = _ref(tmp_path, "alpha")
    beads = Path(ref.db).parent
    _write(beads, board="alpha", pid=6666, pgid=6666)
    killed = []
    monkeypatch.setattr(bd_serve, "_is_orphan_leader", lambda pid, pgid: False)
    monkeypatch.setattr(
        bd_serve.beads_db, "listing",
        lambda root=None: [{"board": "alpha", "db": ref.db, "root": ref.root}],
    )

    assert bd_serve.reap_orphans(kill_group=lambda pgid: (killed.append(pgid), True)[1]) == []
    assert killed == []
    # The record SURVIVES: that serve is somebody's, and dropping its address
    # would send every read of that board to the `bd` fallback for no reason.
    assert bd_serve.read_record(beads, "alpha", dial=lambda _u: True) is not None


# --------------------------------------------------------------------------- #
# a test must not serve a real board (claunch-k4trz)
# --------------------------------------------------------------------------- #
def test_a_marked_real_board_is_not_servable(tmp_path, monkeypatch):
    """The guard itself, measured on all four real boards this machine has.

    Without it a daemon started by pytest resolves the REAL registry (a board
    lives in a repository, not under the throwaway home) and starts a real
    ``bd serve`` on a real 1.4GB store, writing that board's address file.
    """
    monkeypatch.setenv(bd_serve.REAL_BOARDS_ENV, os.pathsep.join([
        "/home/yusanghyun/works/claunch/.beads",
        "/home/yusanghyun/works/gds6/.beads",
        "/home/yusanghyun/works/ecs-sample/.beads",
        "/home/yusanghyun/works/gds5/.beads",
    ]))
    for real in ("claunch", "gds6", "ecs-sample", "gds5"):
        assert bd_serve.is_real_board(f"/home/yusanghyun/works/{real}/.beads") is True
        assert bd_serve.servable(Path(f"/home/yusanghyun/works/{real}/.beads")) is False
    # A board a TEST builds is not marked, so the serve layer is still
    # measurable — the guard marks real boards, it does not switch the
    # feature off.
    assert bd_serve.is_real_board(tmp_path / ".beads") is False


def test_bootstrap_refuses_a_real_board_and_says_why(tmp_path, monkeypatch):
    """A real board gets a state row saying a test may not serve it."""
    root = tmp_path / "trees" / "realboard"
    beads = root / ".beads"
    beads.mkdir(parents=True)
    (beads / "beads.db").write_text("", encoding="utf-8")
    (beads / "metadata.json").write_text(json.dumps({"dolt_mode": "server"}),
                                         encoding="utf-8")
    (beads / "config.yaml").write_text("dolt:\n  shared-server: true\n",
                                       encoding="utf-8")
    ref = beads_db.BoardRef(name="realboard", db=str(beads / "beads.db"),
                            root=str(root))
    monkeypatch.setenv(bd_serve.REAL_BOARDS_ENV, str(beads))
    monkeypatch.setattr(bd_serve.beads_db, "listing",
                        lambda r=None: [{"board": "realboard", "db": ref.db,
                                         "root": ref.root}])
    monkeypatch.setattr(bd_serve.beads_db, "bd_serve_all", lambda doc=None: {})
    manager, spawned = _manager(tmp_path, serve=FakeServe())

    bd_serve.bootstrap(manager)

    assert spawned == [], "a real board was served under pytest"
    detail = manager.state("realboard").detail
    assert bd_serve.REAL_BOARDS_ENV in detail, detail


def test_stopping_a_board_whose_record_is_someone_elses_keeps_the_record(tmp_path):
    """The damage that started this round, in its exact shape.

    ``_stop`` cleared the address file whenever it had a directory — even when
    the record there belonged to a DIFFERENT board and so was none of its
    business. Measured on the real machine: a test daemon walked the registry
    and stopped board ``claunch-default`` while ``.beads/bd-serve.addr`` held
    board ``claunch``'s record, so ``read_record`` answered None (another
    board's record) and the record was deleted while that serve answered 200.

    A record that DOES name this board is still stopped and cleared — that is
    the adoption-after-restart path, and ``test_stop_all_stops_every_board_
    the_daemon_knows`` covers it.
    """
    ref = _ref(tmp_path, "alpha")
    beads = Path(ref.db).parent
    # The record names BETA, in alpha's directory: another board's record.
    _write(beads, board="beta", pid=1111, pgid=1111)
    manager, _ = _manager(tmp_path, serve=FakeServe())
    killed = []
    manager._killpg = lambda pgid: (killed.append(pgid), True)[1]
    manager._dirs["alpha"] = beads

    state = manager._stop("alpha", None, keep_setting=True)

    assert state.state == "stopped"
    assert killed == [], "signalled the group of another board's record"
    assert bd_serve.read_record(beads, "beta", dial=lambda _u: True) is not None, (
        "another board's record was deleted")
