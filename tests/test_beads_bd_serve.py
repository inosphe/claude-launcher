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
import threading
import time
from pathlib import Path

import pytest

from claude_launcher import beads_db
from claude_launcher.daemon import bd_serve

POSIX = os.name != "nt"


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


def _manager(tmp_path, *, serve=None, dial=lambda url: True, clock=None):
    """A manager whose spawn hands back ``serve`` and whose dial is scripted.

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

    kwargs = {"spawn": spawn, "dial": dial, "binary": "bd",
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


def test_bootstrap_starts_only_boards_with_a_setting(tmp_path, monkeypatch):
    from claude_launcher import store, workspaces

    root = tmp_path / "trees" / "alpha"
    (root / ".beads").mkdir(parents=True)
    row = workspaces.Workspace(name="alpha", path=str(root))
    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: [row])
    doc = {"beads": {"bd_serve": {"alpha": "http://127.0.0.1:45199"}}}
    monkeypatch.setattr(store, "load", lambda: doc)

    started = []

    class Recorder(bd_serve.ServeManager):
        def start(self, board, ref):
            started.append(board)
            return bd_serve.ServeState(board=board, state="running")

    bd_serve.bootstrap(Recorder(spawn=lambda *a: None, dial=lambda _u: True))
    assert started == ["alpha"]


def test_bootstrap_starts_nothing_without_the_section(tmp_path, monkeypatch):
    from claude_launcher import store

    monkeypatch.setattr(store, "load", lambda: {})
    started = []

    class Recorder(bd_serve.ServeManager):
        def start(self, board, ref):
            started.append(board)
            return bd_serve.ServeState(board=board)

    bd_serve.bootstrap(Recorder(spawn=lambda *a: None, dial=lambda _u: True))
    assert started == []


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
