"""The adopt step reads the serve's identity before owning it (claunch-szrmi).

``ServeManager.start`` adopts a serve whose address record still answers, so a
daemon restart does not orphan or double its own serve. Answering is not
identity: the record's pid may be reused, or the serve may be another live
daemon's child, and ownership is what a stop kills. An answering serve that
fails the check is READ through its address and never owned: no adopt, no
spawn over its record, no group signal on stop, no SIGQUIT on recovery. The
mark is looked at again: a serve that stops answering is released and the
board served again; one whose owner has exited since is adopted.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from claude_launcher import beads_db
from claude_launcher.daemon import bd_serve


class FakeServe:
    def __init__(self, pid: int, url: str):
        self.pid = pid
        self.stdout = [f"bd serve listening on {url}\n"]
        self.stderr = ""
        self._code = None

    def poll(self):
        return self._code

    def kill(self):
        self._code = -9

    def wait(self, timeout=None):
        return self._code


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(beads_db, "clear_bd_serve", lambda board: True)
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda board, url: url)
    monkeypatch.setattr(bd_serve, "_bd_version", lambda binary: "1.3.4")
    monkeypatch.setattr(bd_serve, "_pgid_of", lambda proc: proc.pid)
    monkeypatch.setattr(bd_serve, "_proc_start", lambda pid: None)


def _ref(tmp_path, board="alpha", tree="shared"):
    root = tmp_path / "trees" / tree
    beads = root / ".beads"
    beads.mkdir(parents=True, exist_ok=True)
    return beads_db.BoardRef(name=board, db=str(beads / "beads.db"), root=str(root))


def _write(beads: Path, **over) -> None:
    record = {"url": "http://127.0.0.1:45200", "pid": 999, "pgid": 999,
              "board": "alpha", "started_at": "2026-12-12T04:00:00Z",
              "bd_version": "1.3.4"}
    record.update(over)
    bd_serve.write_record(beads, record)


def _manager(*, identity, dial=lambda url: True, serves=()):
    spawned, killed, quits = [], [], []
    queue = list(serves)

    def spawn(argv, cwd, env):
        spawned.append(argv)
        return queue.pop(0)

    manager = bd_serve.ServeManager(
        spawn=spawn, dial=dial, binary="bd", identity=identity,
        kill_group=lambda pgid: (killed.append(pgid), True)[1],
        send_quit=lambda pid: (quits.append(pid), False)[1],
        sleep=lambda s: None)
    return manager, spawned, killed, quits


FOREIGN = "it started at tick 5, the record's serve at 4 (pid reused)"


def test_an_answering_serve_that_fails_the_check_is_read_not_adopted(tmp_path):
    ref = _ref(tmp_path)
    beads = Path(ref.db).parent
    _write(beads)
    manager, spawned, killed, _ = _manager(identity=lambda r, d: FOREIGN)

    state = manager.start("alpha", ref)

    assert state.state == "running"
    assert state.url == "http://127.0.0.1:45200", "the board must still be read"
    assert state.pid is None and state.pgid is None
    assert FOREIGN in state.detail
    assert spawned == [], "a spawn would overwrite a live serve's record"
    assert "alpha" not in manager._adopted


def test_stop_and_stop_all_never_signal_an_external_serve(tmp_path):
    ref = _ref(tmp_path)
    beads = Path(ref.db).parent
    _write(beads)
    for how in ("stop", "stop_all"):
        manager, _spawned, killed, _ = _manager(identity=lambda r, d: FOREIGN)
        manager.start("alpha", ref)
        if how == "stop":
            state = manager.stop("alpha")
            assert state.state == "stopped" and "left running" in state.detail
        else:
            manager.stop_all()
        assert killed == [], f"{how} signalled a serve this daemon does not own"
        assert bd_serve.read_record(beads, "alpha", dial=lambda u: True) is not None, (
            f"{how} cleared an external serve's record")


def test_a_serve_that_passes_the_check_is_adopted_and_stopped_as_before(tmp_path):
    ref = _ref(tmp_path)
    beads = Path(ref.db).parent
    _write(beads)
    manager, spawned, killed, _ = _manager(identity=lambda r, d: "")

    state = manager.start("alpha", ref)
    assert state.pid == 999 and "adopted" in state.detail and spawned == []
    manager.stop("alpha")
    assert killed == [999]


def test_an_alias_shares_an_external_serve_instead_of_spawning(tmp_path):
    ref = _ref(tmp_path, "claunch")
    beads = Path(ref.db).parent
    _write(beads, board="claunch")
    manager, spawned, killed, _ = _manager(
        identity=lambda r, d: FOREIGN,
        serves=[FakeServe(9001, "http://127.0.0.1:45001")])

    manager.start("claunch", ref)
    alias = manager.start("claunch-default", _ref(tmp_path, "claunch-default"))

    assert spawned == [], "the alias spawned and overwrote the external record"
    assert alias.url == "http://127.0.0.1:45200" and "shares" in alias.detail
    record = json.loads((beads / bd_serve.ADDR_FILE).read_text())
    assert (record["board"], record["pid"]) == ("claunch", 999)
    manager.stop_all()
    assert killed == []


def test_recovery_never_sigquits_an_external_serve_that_still_answers(tmp_path):
    ref = _ref(tmp_path)
    _write(Path(ref.db).parent)
    manager, spawned, killed, quits = _manager(identity=lambda r, d: FOREIGN)
    manager.start("alpha", ref)

    assert manager.recover_wedged("alpha", ref, "http://127.0.0.1:45200") == "stale"
    assert quits == [] and killed == [] and spawned == []


def test_an_external_serve_that_stops_answering_is_released_and_replaced(tmp_path):
    """Parent's request 2 (th-1cfd58 m-e1fb926a): the board must not stay
    "running, no pid" forever once the external serve is gone."""
    for how in ("recover", "start"):
        ref = _ref(tmp_path, tree=how)
        _write(Path(ref.db).parent)
        answering = {"old": True}

        def dial(url):
            return answering["old"] if url.endswith(":45200") else True

        manager, spawned, killed, quits = _manager(
            identity=lambda r, d: FOREIGN, dial=dial,
            serves=[FakeServe(4321, "http://127.0.0.1:45001")])
        manager.start("alpha", ref)
        answering["old"] = False

        if how == "recover":
            outcome = manager.recover_wedged("alpha", ref, "http://127.0.0.1:45200")
            assert outcome == "restarted"
        else:
            manager.start("alpha", ref)
        state = manager.state("alpha")

        assert state.pid == 4321 and state.url == "http://127.0.0.1:45001", (how, state)
        assert len(spawned) == 1
        assert killed == [] and quits == [], f"{how} signalled a serve it did not own"
        assert "alpha" not in manager._external
        # Now it IS ours, and a stop kills it.
        manager.stop("alpha")
        assert set(killed) == {4321}, how


def test_a_stop_after_release_does_not_signal_the_dead_serves_group(tmp_path):
    ref = _ref(tmp_path)
    _write(Path(ref.db).parent)
    answering = {"on": True}
    manager, _spawned, killed, _ = _manager(
        identity=lambda r, d: FOREIGN, dial=lambda u: answering["on"])
    manager.start("alpha", ref)
    answering["on"] = False

    manager.stop("alpha")

    assert killed == [], "the released serve's pgid may name someone else by now"


def test_an_external_serve_whose_owner_exited_is_adopted_on_the_next_look(tmp_path):
    """Parent's note (m-71b80baf): a restart whose old daemon was still alive
    at this boot leaves our serve external; once that daemon is gone, the
    next start/stop adopts it so the teardown stops it."""
    ref = _ref(tmp_path)
    _write(Path(ref.db).parent)
    verdict = {"why": "its parent 4242 is another live claunch daemon"}
    manager, spawned, killed, _ = _manager(identity=lambda r, d: verdict["why"])
    manager.start("alpha", ref)
    assert "alpha" in manager._external

    verdict["why"] = ""
    state = manager.start("alpha", ref)
    assert state.pid == 999 and "alpha" in manager._adopted and spawned == []
    manager.stop_all()
    assert killed == [999]


def test_an_operators_serve_from_the_setting_is_read_and_never_stopped(tmp_path):
    """The ``addr`` route: an operator runs ``bd serve`` and gives the address.
    No record names it (only this module writes records), so nothing can
    prove it ours; it stays readable and is never stopped or signalled."""
    ref = _ref(tmp_path)
    manager, _spawned, killed, quits = _manager(identity=lambda r, d: "")

    state = manager.adopt("alpha", ref, "http://127.0.0.1:47000")
    assert state.state == "running" and state.url == "http://127.0.0.1:47000"
    assert manager.recover_wedged("alpha", ref, "http://127.0.0.1:47000") == "stale"
    manager.stop_all()

    assert killed == [] and quits == []


# --------------------------------------------------------------------------- #
# the shipped check
# --------------------------------------------------------------------------- #
def _on_a_proc_platform(monkeypatch):
    """Stand in for a platform with /proc, so the identity and parent checks
    below run on Windows too: there `_identity_readable()` is False and
    `_not_ours_to_adopt` returns "" before reaching them (claunch-qc7oq.1)."""
    monkeypatch.setattr(bd_serve, "_identity_readable", lambda: True)


def _passes_identity(monkeypatch):
    _on_a_proc_platform(monkeypatch)
    monkeypatch.setattr(bd_serve, "_not_the_recorded_serve", lambda *a: "")


def test_a_serve_parented_by_another_live_daemon_is_not_ours(tmp_path, monkeypatch):
    _passes_identity(monkeypatch)
    monkeypatch.setattr(bd_serve, "_parent_ppid", lambda pid: 7777)
    monkeypatch.setattr(bd_serve, "_is_a_daemon", lambda pid: pid == 7777)
    why = bd_serve._not_ours_to_adopt({"pid": 999}, tmp_path, "bd")
    assert "7777" in why and "live claunch daemon" in why


def test_a_serve_parented_by_this_daemon_is_ours(tmp_path, monkeypatch):
    """Parent's request 3: this process is not "another" daemon."""
    _passes_identity(monkeypatch)
    me = os.getpid()
    monkeypatch.setattr(bd_serve, "_parent_ppid", lambda pid: me)
    monkeypatch.setattr(bd_serve, "_is_a_daemon", lambda pid: True)
    assert bd_serve._not_ours_to_adopt({"pid": 999}, tmp_path, "bd") == ""


def test_an_orphan_or_unreadable_parent_is_ours(tmp_path, monkeypatch):
    _passes_identity(monkeypatch)
    monkeypatch.setattr(bd_serve, "_is_a_daemon", lambda pid: False)
    for ppid in (1, None):
        monkeypatch.setattr(bd_serve, "_parent_ppid", lambda pid, p=ppid: p)
        assert bd_serve._not_ours_to_adopt({"pid": 999}, tmp_path, "bd") == ""


def test_a_failed_identity_is_the_answer_whatever_the_parent(tmp_path, monkeypatch):
    _on_a_proc_platform(monkeypatch)
    monkeypatch.setattr(bd_serve, "_not_the_recorded_serve", lambda *a: "reused")
    monkeypatch.setattr(bd_serve, "_parent_ppid", lambda pid: os.getpid())
    assert bd_serve._not_ours_to_adopt({"pid": 999}, tmp_path, "bd") == "reused"


def test_a_platform_without_proc_adopts_as_before(tmp_path, monkeypatch):
    """Windows has no /proc to answer either question and no reaper: refusing
    there would leave every serve of the previous daemon life unstoppable, so
    the adopt stays as it was before the check."""
    monkeypatch.setattr(bd_serve, "_identity_readable", lambda: False)
    monkeypatch.setattr(bd_serve, "_not_the_recorded_serve", lambda *a: "no /proc stat")
    monkeypatch.setattr(bd_serve, "_parent_ppid", lambda pid: 7777)
    monkeypatch.setattr(bd_serve, "_is_a_daemon", lambda pid: True)
    assert bd_serve._not_ours_to_adopt({"pid": 999}, tmp_path, "bd") == ""


def test_an_unreadable_proc_on_a_proc_platform_still_refuses(tmp_path, monkeypatch):
    """The Windows exception keys on the platform, never on a failed read: on
    a /proc platform a stat that cannot be read (EACCES) still refuses."""
    monkeypatch.setattr(bd_serve, "_identity_readable", lambda: True)
    monkeypatch.setattr(bd_serve, "_proc_stat", lambda pid: None)
    why = bd_serve._not_ours_to_adopt({"pid": 999, "pgid": 999}, tmp_path, "bd")
    assert why and "cannot be read" in why


def test_a_platform_with_proc_runs_the_check(monkeypatch):
    assert bd_serve._identity_readable() is (os.name != "nt")


def test_a_raising_check_refuses_ownership(tmp_path):
    ref = _ref(tmp_path)
    _write(Path(ref.db).parent)

    def boom(record, beads_dir):
        raise OSError("EACCES")

    manager, spawned, _killed, _ = _manager(identity=boom)
    state = manager.start("alpha", ref)
    assert state.pid is None and "EACCES" in state.detail and spawned == []


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_the_shipped_check_refuses_a_live_process_that_is_not_bd_serve(tmp_path, monkeypatch):
    """End to end with a REAL process behind the record: a session leader
    whose command line is not ``bd serve`` (a reused pid, in effect). The
    default manager reads it, does not adopt it, and its stop leaves it alive."""
    monkeypatch.undo()                              # the real _proc_start
    monkeypatch.setattr(beads_db, "clear_bd_serve", lambda board: True)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            start_new_session=True)
    try:
        ref = _ref(tmp_path)
        beads = Path(ref.db).parent
        _write(beads, pid=proc.pid, pgid=proc.pid,
               proc_start=bd_serve._proc_start(proc.pid))
        killed = []
        manager = bd_serve.ServeManager(
            spawn=lambda *a: pytest.fail("spawned beside an answering serve"),
            dial=lambda url: True, binary="bd",
            kill_group=lambda pgid: (killed.append(pgid), True)[1])

        state = manager.start("alpha", ref)
        assert state.pid is None, state
        assert "is not `bd serve`" in state.detail, state.detail
        manager.stop_all()
        assert killed == []
        time.sleep(0.05)
        assert proc.poll() is None, "the foreign process was stopped"
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
