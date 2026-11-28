"""The shared-server init gate: who holds it, and the window that gets past.

``bd init --shared-server`` needs an EXCLUSIVE flock on
``~/.beads/shared-server/dolt.gate.lock`` and gives up after 5.1 s
(claunch-7wrri). Every ``bd serve`` holds it SHARED for its lifetime, and so
does every ``bd`` query against a shared-server board, briefly.

Nothing here runs ``bd``, binds a port, or touches the real board. The
holders are ``/proc/locks`` lines in a temp file, the attempts are scripted
callables, and the pauser is a recorder. That is the isolation recipe
worker-bdserve used and it is the only one that can exist: shared-server
mode pins 3308 machine-wide, so a real isolated init is not available.

What is pinned, and what each one costs when it is missing:

**The holder reader.** A ``/proc/locks`` line names the lock by
``major:minor:inode`` in hex. Formatting the device in decimal finds nothing
and reports "no holder" for a lock that is plainly held -- the exact
misreading that turns a refusal into "does not reproduce".

**The retry's three bounds.** A brief holder is waited out; a resident one
stops the loop early instead of burning the budget; a real failure (a taken
database name) is returned at once instead of being retried as if it were a
race.

**The window.** ``resume`` runs in ``finally`` -- on success, on a refused
init, and when the attempt itself raised. A pause that is not resumed turns
one init into a machine with its serves stopped.

**The setting survives a pause**, and the record does not: a record names a
pid, and after a pause that pid is dead.
"""

from __future__ import annotations

import asyncio
import os
from typing import List, Optional
from pathlib import Path

import pytest

from claude_launcher import beads_gate, beads_db
from claude_launcher.daemon import bd_serve

REFUSAL = (
    "bd init refuses to run over live bd activity on this workspace:\n"
    "workspacegate: ~/.beads/shared-server/dolt.gate.lock (exclusive mode) "
    "held by another process"
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _lockfile(tmp_path: Path) -> Path:
    path = tmp_path / "shared-server" / beads_gate.GATE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    return path


#: One VERBATIM line from this machine's ``/proc/locks``, held 2026-11-21
#: while a real ``flock -s`` was taken on a temp file::
#:
#:     FLOCK  ADVISORY  READ 1681722 08:30:7021863 0 EOF
#:
#: The field this module reads is the sixth. It is copied, not formatted,
#: because the first fixture formatted it itself with the same wrong base as
#: the code -- both were hex for the inode, the kernel's is decimal, and the
#: pair agreed with each other while agreeing with nothing real. A fixture
#: built by the function under test proves only that it is self-consistent.
KERNEL_LINE = "327: FLOCK  ADVISORY  READ {pid} {ident} 0 EOF"


def _kernel_ident(st: os.stat_result) -> str:
    """What the kernel WOULD print for ``st``: hex dev, decimal inode."""
    return "%02x:%02x:%d" % (os.major(st.st_dev), os.minor(st.st_dev),
                             st.st_ino)


def _locks_file(tmp_path: Path, path: Path, holders) -> Path:
    """A ``/proc/locks`` image naming ``path``'s inode, in the kernel's format.

    ``holders`` is ``[(pid, mode), ...]``. A pid that does not exist writes a
    line whose process is gone (no ``/proc/<pid>/cmdline``), which is the
    short-lived case. The identity is built to the kernel's own spelling and
    the line keeps the kernel's own shape, so a code change that drifts from
    either one fails here instead of agreeing with the fixture.
    """
    ident = _kernel_ident(os.stat(path))
    lines = []
    for n, (pid, mode) in enumerate(holders, start=1):
        line = KERNEL_LINE.format(pid=pid, ident=ident)
        head, rest = line.split(" FLOCK", 1)
        lines.append(f"{n}: FLOCK{rest}\n")
    out = tmp_path / "locks"
    out.write_text("".join(lines))
    return out


class Recorder:
    """A pauser that records the calls and answers a scripted token."""

    def __init__(self, boards=("alpha",), why="") -> None:
        self.paused = 0
        self.resumed = 0
        self.boards = list(boards)
        self.why = why
        self.seen = None

    def pause_all(self, token=None):
        self.paused += 1
        token = token if token is not None else beads_gate.Paused()
        token.boards = list(self.boards)
        token.urls = {b: "http://127.0.0.1:1" for b in self.boards}
        token.why = self.why
        return token

    def resume(self, token):
        self.resumed += 1
        self.seen = token


def _run(attempt, *, holder_lines=(), tmp_path=None, **kw):
    """``run_init`` with a synthetic lock image and no real waiting."""
    lock = _lockfile(tmp_path) if tmp_path else None
    locks = None
    if lock is not None and holder_lines:
        locks = _locks_file(tmp_path, lock, holder_lines)
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)

    clock = kw.pop("clock", None) or (lambda: 0.0)
    return beads_gate.run_init(
        attempt, pauser=kw.pop("pauser", Recorder()),
        lock_path=lock, locks_path=locks, sleep=sleep, clock=clock, **kw), sleeps


# --------------------------------------------------------------------------- #
# the holder reader
# --------------------------------------------------------------------------- #
POSIX = os.name != "nt"

#: The tests below build a ``/proc/locks`` image (``os.major``/``os.minor``
#: for the device, ``fcntl.flock`` for a real line), and neither exists on
#: Windows. There is nothing to stand in for them: since a4c08e0b9 the gate
#: answers "no visible holder" on Windows instead of reading a lock table,
#: so the holder behaviour these pin cannot be observed there.
POSIX_LOCK_TABLE = pytest.mark.skipif(
    not POSIX,
    reason="builds a Linux /proc/locks image (os.major, fcntl); on Windows "
           "the gate reports no visible holder since a4c08e0b9")


@pytest.mark.skipif(not POSIX, reason="/proc/locks is the Linux holder source")
def test_the_holder_reader_finds_a_real_flock_on_a_real_file(tmp_path):
    """**No fixture.** A real ``flock -s`` on a real file, read from the real
    ``/proc/locks``, must come back with our own pid.

    This is the test the first version did not have, and its absence is why
    the inode base bug shipped: the fixture was built by the same wrong
    format as the code, so the pair was self-consistent and green while the
    module found zero holders on every real lock. Checked against the kernel
    itself, a wrong format cannot hide.
    """
    import subprocess
    import time

    lock = tmp_path / "real.lock"
    lock.write_text("")
    child = subprocess.Popen(["flock", "-s", str(lock), "sleep", "10"])
    try:
        deadline = time.time() + 5.0
        found = []
        while time.time() < deadline:
            found = beads_gate.holders(lock)
            if found:
                break
            time.sleep(0.05)
        assert found, "a real shared flock was held and no holder was found"
        assert [h.pid for h in found] == [child.pid]
        assert found[0].mode == "READ"
        assert found[0].command, "a live holder's cmdline must be readable"
    finally:
        child.kill()
        child.wait(timeout=5)


@pytest.mark.skipif(not POSIX, reason="/proc/locks is the Linux holder source")
def test_the_lock_identity_is_hex_dev_and_decimal_inode(tmp_path):
    """The base split, measured against the kernel's own line for the file.

    Read from ``/proc/locks`` rather than computed twice: the whole failure
    was a format the code and its fixture agreed on and the kernel did not.
    """
    import subprocess
    import time

    lock = tmp_path / "id.lock"
    lock.write_text("")
    child = subprocess.Popen(["flock", "-s", str(lock), "sleep", "10"])
    try:
        ident = beads_gate.lock_ident(lock)
        st = os.stat(lock)
        assert ident == "%02x:%02x:%d" % (
            os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
        deadline = time.time() + 5.0
        line = ""
        while time.time() < deadline:
            for raw in open("/proc/locks"):
                parts = raw.split()
                if len(parts) > 5 and parts[4] == str(child.pid):
                    line = raw
                    break
            if line:
                break
            time.sleep(0.05)
        assert line, "the kernel never printed our flock"
        assert line.split()[5] == ident, (
            f"the module builds {ident}; the kernel printed {line.split()[5]}")
    finally:
        child.kill()
        child.wait(timeout=5)


@POSIX_LOCK_TABLE
def test_a_holder_that_exited_is_still_reported(tmp_path):
    """A short-lived holder vanishes before cmdline is read; it still counts.

    Dropping it would let the refusal say "no holder visible" about a lock
    that was held -- the error that made the first probe report a premise it
    had not tested.
    """
    lock = _lockfile(tmp_path)
    locks = _locks_file(tmp_path, lock, [(999999, "WRITE")])
    found = beads_gate.holders(lock, locks=locks)
    assert len(found) == 1
    assert found[0].command == ""
    assert "gone" in found[0].describe()


@POSIX_LOCK_TABLE
def test_another_files_lock_is_not_ours(tmp_path):
    lock = _lockfile(tmp_path)
    other = tmp_path / "elsewhere.lock"
    other.write_text("")
    locks = _locks_file(tmp_path, other, [(11, "READ")])
    assert beads_gate.holders(lock, locks=locks) == []


@POSIX_LOCK_TABLE
def test_one_lock_listed_twice_is_one_holder(tmp_path):
    """The same lock at two ordinals is one holder (claunch-q9iu1).

    ``/proc/locks`` is not read in one go: one ``read()`` returns about a
    page (4044 of 84027 bytes, measured), and the kernel's lock list can
    change between reads. A lock can then be listed again at a later ordinal.
    Measured in scratch with one real ``flock -s`` (one fd) and other
    processes churning flocks: ``351: ... 787733 ...`` and ``365: ... 787733
    ...`` for one lock, and ``holders()`` returned the pid twice in 714 of
    5000 calls. The reader names processes, so a pid counts once.
    """
    lock = _lockfile(tmp_path)
    locks = _locks_file(tmp_path, lock, [(4242, "READ"), (4242, "READ")])
    assert [h.pid for h in beads_gate.holders(lock, locks=locks)] == [4242]


def test_a_missing_proc_locks_answers_empty_not_an_error(tmp_path):
    lock = _lockfile(tmp_path)
    assert beads_gate.holders(lock, locks=tmp_path / "nope") == []


# --------------------------------------------------------------------------- #
# what counts as a refusal
# --------------------------------------------------------------------------- #
def test_the_gate_refusal_is_recognised_in_bd_s_own_words():
    assert beads_gate.is_refusal(1, REFUSAL)
    assert beads_gate.is_refusal(1, "", REFUSAL)


def test_a_real_failure_is_not_a_refusal():
    assert not beads_gate.is_refusal(
        1, "Error: database \"x\" already exists")
    assert not beads_gate.is_refusal(0, "", "")


# --------------------------------------------------------------------------- #
# the window
# --------------------------------------------------------------------------- #
@POSIX_LOCK_TABLE
def test_a_brief_holder_is_waited_out_then_the_init_succeeds(tmp_path):
    answers = [(1, "", REFUSAL), (0, "made", "")]
    calls = []

    def attempt():
        calls.append(1)
        return answers[len(calls) - 1]

    pauser = Recorder()
    result, sleeps = _run(attempt, holder_lines=[(1, "READ")], tmp_path=tmp_path,
                          pauser=pauser)
    assert result[0] == 0
    assert len(calls) == 2
    assert sleeps == [beads_gate.BACKOFF[0]]
    assert pauser.paused == 1
    assert pauser.resumed == 1


@POSIX_LOCK_TABLE
def test_a_resident_holder_stops_the_loop_early(tmp_path):
    """Same holder every time means waiting is pointless; say so at once."""
    calls = []

    def attempt():
        calls.append(1)
        return 1, "", REFUSAL

    pauser = Recorder()
    with pytest.raises(beads_gate.GateRefused) as caught:
        _run(attempt, holder_lines=[(7, "WRITE")], tmp_path=tmp_path,
             pauser=pauser)
    assert len(calls) == beads_gate.IDENTICAL_ABORT
    assert "resident" in str(caught.value)
    assert caught.value.attempts == beads_gate.IDENTICAL_ABORT
    assert pauser.resumed == 1


def test_every_try_being_refused_runs_out_of_tries(tmp_path):
    def attempt():
        return 1, "", REFUSAL

    with pytest.raises(beads_gate.GateRefused) as caught:
        _run(attempt, tries=3, abort_after=99, tmp_path=tmp_path)
    assert caught.value.attempts == 3


def test_the_time_budget_stops_it_before_the_tries_do(tmp_path):  # noqa: D401
    """A clock that moves at the backoff rate must hit the cap, not the tries."""
    now = {"t": 0.0}

    def clock():
        return now["t"]

    def sleep(seconds):
        now["t"] += seconds

    calls = []

    def attempt():
        calls.append(1)
        return 1, "", REFUSAL

    with pytest.raises(beads_gate.GateRefused) as caught:
        beads_gate.run_init(attempt, pauser=Recorder(),
                            lock_path=tmp_path / "budget.lock",
                            locks_path=tmp_path / "none",
                            tries=99, cap=5.0, abort_after=99,
                            clock=clock, sleep=sleep)
    assert caught.value.attempts < 99
    assert "budget" in str(caught.value)


def test_a_real_failure_is_not_retried(tmp_path):
    calls = []

    def attempt():
        calls.append(1)
        return 1, "", "Error: prefix is already taken"

    result, sleeps = _run(attempt, tries=6, tmp_path=tmp_path)
    assert result[0] == 1
    assert len(calls) == 1
    assert sleeps == []


@POSIX_LOCK_TABLE
def test_the_refusal_names_the_holder_it_saw(tmp_path):
    with pytest.raises(beads_gate.GateRefused) as caught:
        _run(lambda: (1, "", REFUSAL), tries=1,
             holder_lines=[(31337, "READ")], tmp_path=tmp_path)
    message = str(caught.value)
    assert "31337" in message
    assert "READ" in message
    assert beads_gate.GATE_NAME in message


def test_no_visible_holder_says_so_rather_than_claiming_none(tmp_path):
    with pytest.raises(beads_gate.GateRefused) as caught:
        _run(lambda: (1, "", REFUSAL), tries=1, tmp_path=tmp_path)
    assert "no holder visible" in str(caught.value)


# --------------------------------------------------------------------------- #
# resume always runs
# --------------------------------------------------------------------------- #
def test_resume_runs_when_the_attempt_raises():
    pauser = Recorder()

    def attempt():
        raise RuntimeError("the runner blew up")

    with pytest.raises(RuntimeError):
        beads_gate.run_init(attempt, pauser=pauser, lock_path=None)
    assert pauser.paused == 1
    assert pauser.resumed == 1


def test_resume_runs_after_a_successful_init(tmp_path):
    pauser = Recorder()
    result, _ = _run(lambda: (0, "ok", ""), tmp_path=tmp_path, pauser=pauser)
    # The exit code and stdout are the init's own; stderr carries the note
    # about what the window did (F4), so compare the first two fields.
    assert result[0] == 0
    assert result[1] == "ok"
    assert pauser.resumed == 1


def test_resume_runs_after_every_try_was_refused(tmp_path):
    pauser = Recorder()
    with pytest.raises(beads_gate.GateRefused):
        _run(lambda: (1, "", REFUSAL), tries=2, abort_after=99,
             tmp_path=tmp_path, pauser=pauser)
    assert pauser.resumed == 1


# --------------------------------------------------------------------------- #
# the pause keeps the setting and drops the record
# --------------------------------------------------------------------------- #
def _serve_fixture(tmp_path, monkeypatch):
    from claude_launcher import store

    doc = {}
    monkeypatch.setattr(store, "load", lambda: dict(doc))
    monkeypatch.setattr(store, "update",
                        lambda m: (m(doc), doc)[1])

    class Proc:
        pid = 4321

        def __init__(self):
            self._code = None
            # ``_await_address`` reads stdout on a thread and wants the
            # line that names the address; without one it reports a failed
            # start and the pause test measures the wrong branch.
            self.stdout = ["bd serve listening on http://127.0.0.1:45199\n"]

        def poll(self):
            return self._code

        def kill(self):
            self._code = -9

        def wait(self, timeout=None):
            return self._code

    served = {"proc": Proc(), "urls": ["http://127.0.0.1:45199"]}

    def spawn(argv, cwd, extra_env):
        return Proc()

    def dial(url):
        return True

    manager = bd_serve.ServeManager(
        spawn=spawn, dial=dial, binary="bd",
        kill_group=lambda pgid: True, ready_timeout=10.0,
        clock=lambda: 0.0, sleep=lambda _s: None)

    root = tmp_path / "trees" / "alpha"
    beads = root / ".beads"
    beads.mkdir(parents=True, exist_ok=True)
    ref = beads_db.BoardRef(name="alpha", db=str(beads / "beads.db"),
                            root=str(root))
    return manager, ref, beads


def test_pause_keeps_the_setting_and_drops_the_record(tmp_path, monkeypatch):
    manager, ref, beads = _serve_fixture(tmp_path, monkeypatch)
    state = manager.start("alpha", ref)
    assert state.state == "running"
    beads_db.set_bd_serve("alpha", state.url or "")
    assert beads_db.bd_serve_url("alpha")

    paused = manager.pause("alpha")
    assert paused.state == "stopped"
    # The setting is what the operator asked for; it survives.
    assert beads_db.bd_serve_url("alpha")
    # The record names a pid that is now dead; it goes.
    assert not (beads / bd_serve.ADDR_FILE).exists()


def test_stop_still_drops_the_setting(tmp_path, monkeypatch):
    """The control for the test above: pause is the only one that keeps it."""
    manager, ref, beads = _serve_fixture(tmp_path, monkeypatch)
    state = manager.start("alpha", ref)
    beads_db.set_bd_serve("alpha", state.url or "")
    manager.stop("alpha")
    assert beads_db.bd_serve_url("alpha") is None


def test_resume_starts_it_again_from_the_board_name(tmp_path, monkeypatch):
    manager, ref, beads = _serve_fixture(tmp_path, monkeypatch)
    manager.start("alpha", ref)
    manager.pause("alpha")
    state = manager.resume("alpha")
    assert state.state == "running"
    assert beads_db.bd_serve_url("alpha") == state.url


# --------------------------------------------------------------------------- #
# the drain
# --------------------------------------------------------------------------- #
def test_the_drain_waits_for_in_flight_reads():
    async def scenario():
        drain = beads_gate.BoardDrain()
        await drain.enter()
        closing = asyncio.ensure_future(drain.close(timeout=5.0))
        await asyncio.sleep(0)
        assert not closing.done()
        await drain.leave()
        assert await closing is True

    asyncio.run(scenario())


def test_a_read_that_arrives_during_the_window_waits():
    from claude_launcher import beads_gate as gate

    async def scenario():
        drain = gate.BoardDrain()
        await drain.close(timeout=1.0)
        park = asyncio.ensure_future(drain.enter())
        await asyncio.sleep(0)
        assert not park.done()
        drain.reopen()
        await park
        assert drain.inflight == 1

    asyncio.run(scenario())


def test_the_drain_gives_up_after_its_timeout():
    async def scenario():
        drain = beads_gate.BoardDrain()
        await drain.enter()
        assert await drain.close(timeout=0.01) is False

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# the routes
# --------------------------------------------------------------------------- #
_BEARER = {"Authorization": "Bearer sekrit"}


def _app(tmp_path, manager):
    """A real app with an injected serve manager, as a test double."""
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    sm = SessionManager(idle_threshold=0.5, scrollback=200,
                        restore_default=True)
    mm = MeshManager(sm, root=tmp_path / "mesh")
    app = build_app(sm, "sekrit", started_at=__import__("time").monotonic(),
                    mesh=mm, beads=__import__(
                        "claude_launcher.daemon.beads", fromlist=["Board"]
                    ).Board())
    app["bd_serve"] = manager
    return TestClient(TestServer(app))


def test_the_pause_route_hands_back_a_token_and_the_boards(tmp_path, monkeypatch):
    manager, ref, beads = _serve_fixture(tmp_path, monkeypatch)
    manager.start("alpha", ref)
    beads_db.set_bd_serve("alpha", "http://127.0.0.1:45199")

    import asyncio

    from claude_launcher.daemon import bd_serve as mod

    # The pauser's board list is the settings file's; a synthetic one keeps
    # this test off the real registry.
    monkeypatch.setattr(mod.ServePauser, "_configured",
                        staticmethod(lambda: [ref]))

    async def run():
        client = _app(tmp_path, manager)
        await client.start_server()
        try:
            resp = await client.post("/api/beads/gate/pause", json={},
                                     headers=_BEARER)
            assert resp.status == 200, await resp.text()
            doc = await resp.json()
            assert doc["boards"] == ["alpha"]
            assert doc["token"]
            token = doc["token"]
            assert manager.state("alpha").state == "stopped"
            # The setting survives the pause: that is the whole point.
            assert beads_db.bd_serve_url("alpha")

            resp = await client.post("/api/beads/gate/resume",
                                     json={"token": token}, headers=_BEARER)
            assert resp.status == 200
            assert (await resp.json())["resumed"] == ["alpha"]
            assert manager.state("alpha").state == "running"
            # A second resume is the ordinary retry shape, not an error page.
            resp = await client.post("/api/beads/gate/resume",
                                     json={"token": token}, headers=_BEARER)
            assert resp.status == 404
        finally:
            await client.close()

    asyncio.run(run())


def test_a_pause_that_finds_nothing_running_answers_an_empty_token(tmp_path, monkeypatch):
    manager, ref, beads = _serve_fixture(tmp_path, monkeypatch)

    async def run():
        client = _app(tmp_path, manager)
        await client.start_server()
        try:
            resp = await client.post("/api/beads/gate/pause", json={},
                                     headers=_BEARER)
            doc = await resp.json()
            assert doc["boards"] == []
            assert doc["token"]
        finally:
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the call sites
# --------------------------------------------------------------------------- #
def test_an_embedded_init_does_not_ask_the_pauser(monkeypatch):
    """An embedded init takes no gate lock, so nothing should be paused."""
    from claude_launcher import cli_beads

    calls = []

    class Pauser:
        def pause_all(self, token=None):
            calls.append("pause")
            return beads_gate.Paused()

        def resume(self, token):
            calls.append("resume")

    plan = cli_beads.InitPlan(argv=["bd", "init"], cwd=".", shared_server=False)
    code = cli_beads._init_with_gate(
        plan, lambda argv, cwd: (0, "ok", ""), pauser=Pauser())
    assert code[0] == 0
    assert calls == []


def test_a_shared_server_init_does_ask_it(monkeypatch):
    from claude_launcher import cli_beads

    calls = []

    class Pauser:
        def pause_all(self, token=None):
            calls.append("pause")
            return beads_gate.Paused(boards=["alpha"])

        def resume(self, token):
            calls.append("resume")

    plan = cli_beads.InitPlan(argv=["bd", "init"], cwd=".", shared_server=True)
    code = cli_beads._init_with_gate(
        plan, lambda argv, cwd: (0, "ok", ""), pauser=Pauser())
    assert code[0] == 0
    assert calls == ["pause", "resume"]


def test_a_gate_refusal_reaches_the_caller_as_a_failure(monkeypatch):
    """``create_board`` reports it through its own error path, not a raise.

    The migrate executor's revert runs on a non-zero answer; an exception
    from here would skip the revert that promises the board is intact.

    **The retry schedule is asserted; the wait is not taken.** ``run_init``
    already accepts the ``clock`` and ``sleep`` it waits with, so this test
    hands it a resident holder and a frozen clock and then reads the schedule
    itself -- three attempts, two gaps, and the ``abort_after`` reason -- not
    just the answer 15.5 s later (claunch-j27nu). It is also what makes the
    cost stable: the wait used to be driven by the machine's real
    ``/proc/locks``, so a quiet machine met an empty (hence identical) holder
    set and aborted after 3 tries in 1.58 s, while a busy one saw the holder
    set churn and spent all 6 tries, 16.11 s, in the same sweep. The 10x
    difference was other sessions' ``bd`` calls.
    """
    from claude_launcher import cli_beads

    class Pauser:
        def pause_all(self, token=None):
            return beads_gate.Paused()

        def resume(self, token):
            return None

    resident = beads_gate.Holder(pid=31337, mode="WRITE", command="bd serve")
    monkeypatch.setattr(beads_gate, "holders", lambda *a, **k: [resident])
    gate = beads_gate.run_init
    attempts = []
    sleeps = []

    def fast_gate(attempt, *, pauser, **kw):
        """``run_init`` as the caller invokes it, with its wait made free."""
        kw.setdefault("sleep", sleeps.append)
        kw.setdefault("clock", lambda: 0.0)
        return gate(attempt, pauser=pauser, **kw)

    monkeypatch.setattr(beads_gate, "run_init", fast_gate)

    def runner(argv, cwd):
        attempts.append(1)
        return 1, "", REFUSAL

    plan = cli_beads.InitPlan(argv=["bd", "init"], cwd=".", shared_server=True)
    code, out, err = cli_beads._init_with_gate(plan, runner, pauser=Pauser())
    assert code == 1
    assert "stayed held" in err
    # A resident holder is not a race: IDENTICAL_ABORT refusals, then report.
    assert len(attempts) == beads_gate.IDENTICAL_ABORT, attempts
    assert sleeps == list(beads_gate.BACKOFF[:beads_gate.IDENTICAL_ABORT - 1]), \
        sleeps
    assert "resident rather than racing" in err


# --------------------------------------------------------------------------- #
# the daemon's read path goes through the door
# --------------------------------------------------------------------------- #
def _server_board(root: Path) -> None:
    """Make ``root``'s board read as a shared-server one, the way bd writes it.

    Both files, because that is what the judgement reads: ``metadata.json``'s
    ``dolt_mode`` and ``config.yaml``'s ``dolt.shared-server``. Writing only
    one produces ``mismatch``, which is neither embedded nor server.
    """
    import json

    beads = root / ".beads"
    beads.mkdir(parents=True, exist_ok=True)
    (beads / "metadata.json").write_text(json.dumps({"dolt_mode": "server"}))
    (beads / "config.yaml").write_text("dolt:\n    shared-server: true\n")


class _Recorder_Drain:
    """A drain that records enter/leave instead of going through asyncio."""

    def __init__(self) -> None:
        self.entered = 0
        self.left = 0

    async def enter(self):
        self.entered += 1

    async def leave(self):
        self.left += 1


def _daemon_board(root: Path, drain):
    from claude_launcher.daemon import beads as beads_mod

    class Br:
        def __init__(self):
            self.calls = []

        def __call__(self, argv, cwd):
            self.calls.append(list(argv))
            return 0, "[]", ""

    br = Br()

    async def runner(argv, cwd):
        return 0, "[]", ""

    board = beads_mod.Board(runner, root_for=lambda cwd: root if cwd else None,
                            drain=drain)
    return board, br


def test_a_shared_server_read_goes_through_the_drain(tmp_path):
    root = tmp_path / "repo"
    _server_board(root)
    drain = _Recorder_Drain()
    board, _ = _daemon_board(root, drain)

    async def run():
        await board.br(root, ["list", "--json"])

    asyncio.run(run())
    assert drain.entered == 1
    assert drain.left == 1


def test_an_embedded_read_does_not(tmp_path):
    """The control: an embedded board's calls take no gate lock, so parking
    them behind the door would stop working boards for nothing."""
    root = tmp_path / "repo"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "beads.db").write_bytes(b"")
    import json

    (root / ".beads" / "metadata.json").write_text(
        json.dumps({"dolt_mode": "embedded"}))
    drain = _Recorder_Drain()
    board, _ = _daemon_board(root, drain)

    async def run():
        await board.br(root, ["list", "--json"])

    asyncio.run(run())
    assert drain.entered == 0


def test_the_drain_is_left_even_when_the_read_raises(tmp_path):
    root = tmp_path / "repo"
    _server_board(root)
    drain = _Recorder_Drain()

    from claude_launcher.daemon import beads as beads_mod

    async def runner(argv, cwd):
        raise cli_beads.BeadsError("bd blew up")

    board = beads_mod.Board(runner, root_for=lambda cwd: root if cwd else None,
                            drain=drain)

    async def run():
        with pytest.raises(Exception):
            await board.br(root, ["list", "--json"])

    asyncio.run(run())
    assert drain.entered == 1
    assert drain.left == 1


# --------------------------------------------------------------------------- #
# F2 -- a pause that raises part-way is undone
# --------------------------------------------------------------------------- #
class _RaisingPauser:
    """Stops two boards, then raises, as `ServePauser.pause_all` can."""

    def __init__(self) -> None:
        self.stopped: List[str] = []
        self.rolled_back: Optional[List[str]] = None

    def pause_all(self, token=None):
        self.stopped.append("alpha")
        self.stopped.append("beta")
        raise RuntimeError("serve manager blew up on board gamma")

    def resume(self, token):
        self.rolled_back = list(token.boards)


def test_a_pause_that_raises_does_not_leave_serves_stopped():
    """The reviewer's F2: `pause_all()` used to sit above the `try`, so a
    raise left every serve it had stopped down with nothing to restart them.

    Two things have to hold, and the second is the one this module owns:
    the failure still reaches the caller, and the rollback happens.
    """
    from claude_launcher.daemon import bd_serve

    class Boom:
        def state(self, board):
            from claude_launcher.daemon.bd_serve import ServeState

            return ServeState(board=board, state="running",
                              url=f"http://127.0.0.1:1/{board}")

        def pause(self, board):
            paused.append(board)
            if board == "beta":
                raise RuntimeError("cannot stop beta")

        def resume(self, board):
            resumed.append(board)

    paused: List[str] = []
    resumed: List[str] = []
    refs = [
        beads_db.BoardRef(name=n, db=f"/tmp/{n}/.beads/beads.db",
                          root=f"/tmp/{n}")
        for n in ("alpha", "beta", "gamma")
    ]

    class FakeSettings:
        pass

    import claude_launcher.beads_db as bdb
    orig = bdb.bd_serve_url
    orig_listing = bdb.listing
    bdb.bd_serve_url = lambda name: f"http://127.0.0.1:1/{name}"
    try:
        pauser = bd_serve.ServePauser(Boom(), boards=lambda: refs)
        with pytest.raises(RuntimeError):
            pauser.pause_all()
    finally:
        bdb.bd_serve_url = orig
    # beta raised; alpha was already stopped and MUST be started again.
    # beta is on the rollback list too, on purpose: `pause` raised MID-call,
    # so whether it stopped anything is unknown, and `resume` on a still-
    # running board adopts it rather than duplicating it.
    assert paused == ["alpha", "beta"]
    assert resumed == ["alpha", "beta"]


def test_run_init_still_raises_when_the_pause_raises():
    with pytest.raises(RuntimeError):
        beads_gate.run_init(lambda: (0, "", ""), pauser=_RaisingPauser(),
                            lock_path=None)


# --------------------------------------------------------------------------- #
# F3 -- a window nobody closes opens itself
# --------------------------------------------------------------------------- #
def test_a_window_left_open_expires_and_admits_reads_again():
    """The reviewer's F3: a CLI killed between pause and resume left the
    drain shut forever, stopping every shared-server read in the daemon
    until a restart."""
    now = {"t": 0.0}

    async def scenario():
        drain = beads_gate.BoardDrain(ttl=10.0, clock=lambda: now["t"])
        await drain.close(timeout=0.1)
        assert drain.paused
        now["t"] = 11.0                     # the resume never arrived
        await asyncio.wait_for(drain.enter(), timeout=1.0)
        assert drain.inflight == 1
        # Expiry OPENS the window, so the next read is admitted at once.
        assert drain.paused is False

    asyncio.run(scenario())


def test_a_window_still_within_its_ttl_keeps_parking():
    """The control: before the TTL the door is still shut."""
    now = {"t": 0.0}

    async def scenario():
        drain = beads_gate.BoardDrain(ttl=100.0, clock=lambda: now["t"])
        await drain.close(timeout=0.1)
        now["t"] = 1.0
        park = asyncio.ensure_future(drain.enter())
        await asyncio.sleep(0.05)
        assert not park.done()
        drain.reopen()
        await asyncio.wait_for(park, timeout=1.0)

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# F4 -- the output says whether anything was paused
# --------------------------------------------------------------------------- #
def test_a_refusal_says_nothing_was_paused_when_there_was_no_daemon(tmp_path):
    """The SCOPE requires this sentence and the first version never printed
    it: `why` was carried in the token and read by nobody."""
    with pytest.raises(beads_gate.GateRefused) as caught:
        _run(lambda: (1, "", REFUSAL), tries=1, tmp_path=tmp_path,
             pauser=beads_gate.NoDaemonPauser())
    assert "nothing was paused" in str(caught.value)


def test_a_refusal_names_the_serves_it_paused(tmp_path):
    pauser = Recorder(boards=("alpha", "beta"))
    with pytest.raises(beads_gate.GateRefused) as caught:
        _run(lambda: (1, "", REFUSAL), tries=1, tmp_path=tmp_path,
             pauser=pauser)
    message = str(caught.value)
    assert "paused 2 serve(s)" in message
    assert "alpha" in message


def test_a_successful_init_s_silence_about_the_pause_is_not_silence(tmp_path):
    """A success carries the note too, on stderr, where the operator reads it."""
    pauser = beads_gate.NoDaemonPauser()
    result, _ = _run(lambda: (0, "made", ""), tmp_path=tmp_path, pauser=pauser)
    assert "nothing was paused" in result[2]


def test_the_refusal_wording_is_pinned(tmp_path):
    """The reword for the single-writer guard narrowed an assertion once; the
    operator-facing sentence is what a refusal is worth, so pin the whole
    shape rather than one fragment of it.

    The lock's PATH contains the hyphenated directory name, and that is
    fine -- it comes from ``gate_path()`` at runtime, not from a literal
    bound to a name, so the single-writer guard has nothing to read.

    **``lock_path`` is a temp file, never None.** ``None`` falls back to the
    machine's real gate lock, so this test failed whenever another session
    happened to hold it -- measured once in a combined run and green on the
    same tree a minute later, which is the shape of a test reading the live
    machine rather than its own fixture.
    """
    lock = _lockfile(tmp_path)
    with pytest.raises(beads_gate.GateRefused) as caught:
        beads_gate.run_init(
            lambda: (1, "", REFUSAL), pauser=beads_gate.NoDaemonPauser(),
            lock_path=lock, locks_path=tmp_path / "empty-locks",
            tries=1, abort_after=99, sleep=lambda _s: None)
    message = str(caught.value)
    assert message.startswith(
        "the gate for this shared board's init stayed held after 1 attempt(s)")
    assert "Holders: no holder visible." in message
    assert f"The gate is {beads_gate.GATE_NAME}" in message or \
        str(beads_gate.gate_path()) in message
    assert "a holder claunch does not own is not ours to stop" in message


def test_run_init_resumes_what_a_half_done_pause_stopped():
    """The token belongs to ``run_init``, not to the pauser.

    A pauser that stops boards into the token it is handed and then raises
    cannot resume them itself -- it never returns. Nothing but the caller's
    own reference can undo that, which is why the token is built before the
    window opens. This is the mutation that survived when only
    ``ServePauser``'s internal rollback covered the case: move
    ``pause_all()`` out of the ``try`` and this test goes red.
    """
    resumed: List[str] = []

    class Halfway:
        def pause_all(self, token=None):
            token.boards.append("alpha")
            token.boards.append("beta")
            raise RuntimeError("stopped two, then broke")

        def resume(self, token):
            resumed.extend(token.boards)

    with pytest.raises(RuntimeError):
        beads_gate.run_init(lambda: (0, "", ""), pauser=Halfway(),
                            lock_path=None)
    assert resumed == ["alpha", "beta"]


# --------------------------------------------------------------------------- #
# both sides of the token contract
# --------------------------------------------------------------------------- #
def test_a_pauser_that_fills_the_token_it_was_given_is_what_resume_gets():
    """R7: the pauser must write into the CALLER's token, not a private copy.

    Without this, making `ServePauser` ignore its argument leaves every test
    green -- the behaviour is right today only because the object happens to
    be shared. The assertion is on object identity, which is the thing the
    contract is about: `run_init` keeps its own reference across the window.
    """
    seen: List[int] = []

    class Filling:
        def pause_all(self, token=None):
            token.boards.append("alpha")
            seen.append(id(token))
            return token

        def resume(self, token):
            seen.append(id(token))

    beads_gate.run_init(lambda: (0, "", ""), pauser=Filling(), lock_path=None)
    assert len(seen) == 2
    assert seen[0] == seen[1], "resume got a different token than pause filled"


def test_a_pauser_that_returns_its_own_token_is_honoured(tmp_path):
    """R8: a pauser that ignores the argument still works.

    `run_init` accepts the returned token, so the older shape -- build your
    own, return it -- keeps its guarantee. Deleting that branch would make
    this test's `boards` vanish from the refusal.
    """
    class Own:
        def pause_all(self, token=None):
            return beads_gate.Paused(boards=["alpha"])

        def resume(self, token):
            assert token.boards == ["alpha"]

    with pytest.raises(beads_gate.GateRefused) as caught:
        beads_gate.run_init(lambda: (1, "", REFUSAL), pauser=Own(),
                            lock_path=_lockfile(tmp_path),
                            locks_path=tmp_path / "empty-locks",
                            tries=1, abort_after=99, sleep=lambda _s: None)
    assert "paused 1 serve(s): alpha" in str(caught.value)


def test_serve_pauser_fills_the_token_it_is_handed(tmp_path, monkeypatch):
    """R7, at the real implementation. The fake-pauser test above pins the
    caller's half of the contract; this pins `ServePauser`'s, which is the
    half that could silently keep a private copy and leave everything green.
    """
    from claude_launcher import store
    from claude_launcher.daemon import bd_serve

    doc = {}
    monkeypatch.setattr(store, "load", lambda: dict(doc))
    monkeypatch.setattr(store, "update", lambda m: (m(doc), doc)[1])

    class Proc:
        pid = 4321
        stdout = ["bd serve listening on http://127.0.0.1:45199\n"]

        def poll(self):
            return None

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 0

    manager = bd_serve.ServeManager(
        spawn=lambda a, c, e: Proc(), dial=lambda u: True, binary="bd",
        kill_group=lambda pgid: True, ready_timeout=10.0,
        clock=lambda: 0.0, sleep=lambda _s: None)
    root = tmp_path / "trees" / "alpha"
    beads = root / ".beads"
    beads.mkdir(parents=True)
    ref = beads_db.BoardRef(name="alpha", db=str(beads / "beads.db"),
                            root=str(root))
    manager.start("alpha", ref)
    beads_db.set_bd_serve("alpha", "http://127.0.0.1:45199")

    given = beads_gate.Paused()
    pauser = bd_serve.ServePauser(manager, boards=lambda: [ref])
    returned = pauser.pause_all(given)
    assert given.boards == ["alpha"], "the caller's token was not filled"
    assert returned is given


# --------------------------------------------------------------------------- #
# the flock guard (claunch-7wrri), pinned where retroactive serving could break it
# --------------------------------------------------------------------------- #
def _lock_line(lock: Path) -> str:
    """A ``/proc/locks`` line naming ``lock``, without holding it for ever.

    Built from a REAL flock (so the device/inode formatting is the kernel's,
    not a guess) and then dropped again: a line left behind would make every
    later read of this lock on this machine say "held", which is a test
    escaping its own fixture. The deferred-close is deliberate — ``flock``
    is released when the descriptor closes, so the line is read first.
    """
    import fcntl

    fd = os.open(str(lock), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        ident = beads_gate._lock_id(lock)
        for row in Path("/proc/locks").read_text(encoding="utf-8").splitlines():
            if ident and ident in row:
                return row
        return ""
    finally:
        os.close(fd)


def _held_table(lock: Path, table: Path) -> None:
    """A lock table with exactly ``lock``'s line in it — nothing else.

    Written rather than read: a test that pointed ``holders()`` at the real
    ``/proc/locks`` would see pytest's own descriptors and this machine's
    other processes, and would pass or fail on what else is running. The
    ONE line here is the fact the window has to remove.
    """
    line = _lock_line(lock)
    assert line, ("no flock for the fixture lock: /proc/locks cannot describe "
                  "it, so this test cannot say anything about the window")
    table.write_text(line + "\n", encoding="utf-8")


def _free_table(lock: Path, table: Path) -> None:
    """The same table with ``lock``'s line gone: the window's effect."""
    ident = beads_gate._lock_id(lock)
    keep = [row for row in table.read_text(encoding="utf-8").splitlines()
            if not (ident and ident in row)]
    table.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")


@POSIX_LOCK_TABLE
def test_a_shared_server_init_succeeds_with_every_board_served(tmp_path,
                                                               monkeypatch):
    """THE guard claunch-k4trz item 3 could have broken.

    claunch-7wrri fixed a livelock: ``bd serve`` holds ``dolt.gate.lock``
    SHARED for its whole life, and every ``bd`` read against a shared-server
    board takes it briefly, so ``bd init --shared-server`` — which needs it
    EXCLUSIVE and gives up in 5.1 s — was starved. The fix is the window:
    the daemon pauses every running serve, runs the init, and resumes.

    Item 3 makes EVERY server-mode board served, retroactively and by mode
    rather than by a setting, so the number of resident SHARED holders no
    longer depends on what an operator turned on. If that had grown past
    what the window closes, the init would start refusing on a machine where
    it used to work, and nothing would say why.

    Real ``bd`` cannot be run here (shared-server mode pins port 3308
    machine-wide), so this test stands in the two facts that decide it: the
    pause closes every holder, and the gate lock is held across the whole
    init call, not just before it.
    """
    from claude_launcher import beads_gate, cli_beads

    # THREE boards, all server-mode, all served — the shape item 3 creates.
    manager, ref, beads = _serve_fixture(tmp_path, monkeypatch)
    second = beads_db.BoardRef(
        name="beta", db=str(tmp_path / "b" / ".beads" / "beads.db"),
        root=str(tmp_path / "b"))
    third = beads_db.BoardRef(
        name="gamma", db=str(tmp_path / "g" / ".beads" / "beads.db"),
        root=str(tmp_path / "g"))
    for board_ref in (second, third):
        Path(board_ref.db).parent.mkdir(parents=True, exist_ok=True)
    for board_ref in (ref, second, third):
        assert manager.start(board_ref.name, board_ref).state == "running"
        beads_db.set_bd_serve(board_ref.name, "http://127.0.0.1:45199")
    assert sorted(manager.states()) == ["alpha", "beta", "gamma"]

    monkeypatch.setattr(bd_serve.ServePauser, "_configured",
                        staticmethod(lambda: [ref, second, third]))
    pauser = bd_serve.ServePauser(manager, drain=None, loop=None)

    lock = _lockfile(tmp_path)
    # The lock table is a FILE, not the machine's: a test that read the real
    # /proc/locks would pass on an idle box and fail on a busy one, and would
    # be measuring this machine rather than this code. `_held_table` writes
    # the shape the kernel writes, and `_free_table` writes the same file
    # with that line gone — the transition the window exists to make.
    locks = tmp_path / "proc-locks"
    _held_table(lock, locks)
    holders_during: List[bool] = []

    def runner(argv, cwd):
        # WHILE the init runs: every serve must be gone, and the lock must be
        # free. This is the whole content of "the window closed the holders".
        holders_during.append(
            [manager.state(b).state for b in ("alpha", "beta", "gamma")])
        assert beads_gate.holders(lock, locks=locks) == [], (
            "a gate lock holder survived the pause; ``bd init`` would be "
            "refused after 5.1 s exactly as it was before claunch-7wrri")
        return 0, "ok", ""

    # The pause is what makes the lock free, so the fake kernel drops the
    # line when the serves stop. `pause` is the only thing that can do it.
    original_pause = manager.pause

    def pause_and_release(board):
        state = original_pause(board)
        if not manager.states() or all(
                st.state == "stopped" for st in manager.states().values()):
            _free_table(lock, locks)
        return state

    monkeypatch.setattr(manager, "pause", pause_and_release)

    plan_ = cli_beads.InitPlan(argv=["bd", "init"], cwd=".", shared_server=True)
    code, out, err = cli_beads._init_with_gate(plan_, runner, pauser=pauser)
    assert code == 0, err
    assert holders_during == [["stopped", "stopped", "stopped"]], holders_during
    # AND every board came back: a pause that is not resumed turns one init
    # into a machine with its serves gone.
    assert [manager.state(b).state for b in ("alpha", "beta", "gamma")] == [
        "running", "running", "running"]
