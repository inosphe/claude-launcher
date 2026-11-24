"""The machine-wide shared-Dolt supervisor (``claunch beads service``).

What is pinned here, and why each was a real failure or a real trap:

**It is ONE process per machine.** Two daemons on one box must not race for
ownership of the shared server, so the supervisor takes a non-blocking
``flock`` and a second one exits with a sentence instead of waiting. A test
that only asserted "run() returns 0" would pass on an implementation that
took no lock at all; this one holds the lock from a second descriptor and
watches it refuse.

**A FREE port is not a squatted one.** The first version of the module
treated a missing ``dolt-server.pid`` as "somebody else owns 3308" and
refused to start on a fresh machine, where no pid file exists yet. So
``shared_pid_alive`` is asserted FALSE for missing/unreadable/dead/non-numeric
pid files and TRUE only for a live pid, and ``supervise(once=True)`` on a
down port is asserted to actually CALL the starter.

**A failing start is reported, not swallowed.** ``bd dolt start`` can print
why it failed on stderr; an operator with a supervisor that only said
"not answering" would have nothing to act on. The line has to carry the
child's own words.

``bd`` never runs: the port probe and the starter are injected.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from pathlib import Path

from claude_launcher import beads_service


@pytest.fixture()
def shared(tmp_path, monkeypatch):
    """Point the module's state directory at a throwaway path."""
    monkeypatch.setattr(beads_service, "shared_dir", lambda: tmp_path)
    return tmp_path


# --------------------------------------------------------------------------- #
# singleton
# --------------------------------------------------------------------------- #

def test_a_second_supervisor_is_refused(shared):
    fd = beads_service.acquire_singleton()
    try:
        with pytest.raises(beads_service.AlreadyRunning):
            beads_service.acquire_singleton()
    finally:
        import os
        os.close(fd)


def test_the_lock_is_released_with_its_descriptor(shared):
    import os

    fd = beads_service.acquire_singleton()
    os.close(fd)
    # A closed holder must let the next one in, or a crashed supervisor would
    # wedge the machine until reboot.
    again = beads_service.acquire_singleton()
    os.close(again)


# --------------------------------------------------------------------------- #
# shared_pid_alive
# --------------------------------------------------------------------------- #

def test_no_pid_file_is_not_a_live_server(shared):
    assert beads_service.shared_pid_alive() is False


def test_an_unreadable_pid_file_is_not_a_live_server(shared):
    (shared / "dolt-server.pid").write_text("not-a-number\n")
    assert beads_service.shared_pid_alive() is False


def test_a_dead_pid_is_not_a_live_server(shared):
    # PID 1 is alive on every POSIX box, so a pid that cannot exist is the
    # only safe "dead" value; use a very high one and skip if it somehow is.
    import os
    import sys

    dead = 2 ** 22 + 12345
    if sys.platform == "win32":
        # os.kill terminates on Windows; it is never a liveness probe there.
        from claude_launcher.daemon_client import process_alive

        if process_alive(dead):
            pytest.skip("a process with that pid exists")
    else:
        try:
            os.kill(dead, 0)
        except ProcessLookupError:
            pass
        except PermissionError:
            pytest.skip("a process with that pid exists")
        else:
            pytest.skip("a process with that pid exists")
    (shared / "dolt-server.pid").write_text(f"{dead}\n")
    assert beads_service.shared_pid_alive() is False


def test_our_own_pid_reads_alive(shared):
    import os

    (shared / "dolt-server.pid").write_text(f"{os.getpid()}\n")
    assert beads_service.shared_pid_alive() is True


# --------------------------------------------------------------------------- #
# supervise(once=True)
# --------------------------------------------------------------------------- #

#: An enumerator for the tests that are not about the bootstrap question.
#: Since the guard became machine-wide (``shared_server_boards``), a test that
#: injects only a port probe would fall through to the real registry, find
#: nothing, and take the bootstrap branch -- measuring a different thing than
#: it names. These tests say "a server board exists and is not the point".
def _server_enum(tmp_path):
    board = _board(tmp_path, "server")
    return lambda: [board]


def test_a_down_port_starts_the_server(shared, tmp_path):
    started = []

    def starter(from_dir):
        started.append(from_dir)
        return subprocess.CompletedProcess(["bd", "dolt", "start"], 0, "ok", "")

    lines = []
    rc = beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: False, starter=starter,
        enumerator=_server_enum(tmp_path))
    assert rc == 0
    assert started == [tmp_path / ".beads"], (
        "a down port did not reach the starter at the server board")
    assert any("starting the shared server" in ln for ln in lines)


def test_an_answering_port_does_not_start_again(shared):
    started = []

    def starter(from_dir):        # pragma: no cover - must not be called
        started.append(from_dir)
        raise AssertionError("starter ran though the port already answers")

    (shared / "dolt-server.pid").write_text(f"{__import__('os').getpid()}\n")
    lines = []
    beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: True, starter=starter)
    assert started == []
    assert any("answering" in ln for ln in lines)


def test_a_failed_start_reports_the_child_words(shared, tmp_path):
    def starter(from_dir):
        return subprocess.CompletedProcess(
            ["bd", "dolt", "start"], 1, "",
            'Error: operation "serve" not supported by the embedded-dolt backend')

    lines = []
    beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: False, starter=starter,
        enumerator=_server_enum(tmp_path))
    joined = "\n".join(lines)
    assert "start failed (1)" in joined
    assert "embedded-dolt backend" in joined, (
        "the child's own refusal is not on the line — an operator cannot act "
        "on a supervisor that only says 'not answering'")


def test_a_start_that_hangs_is_recorded_not_fatal(shared, tmp_path):
    def starter(from_dir):
        raise subprocess.TimeoutExpired(["bd", "dolt", "start"], 1.0)

    lines = []
    rc = beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: False, starter=starter,
        enumerator=_server_enum(tmp_path))
    assert rc == 0
    assert any("will retry" in ln for ln in lines)


def test_an_answering_port_with_a_dead_pid_warns(shared):
    lines = []
    beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: True, starter=lambda d: None)
    assert any("another program may own this port" in ln for ln in lines), (
        "the port answers but bd's pid is not running; silence would let a "
        "squatter read as our own server")


# --------------------------------------------------------------------------- #
# shared_server_verdict
# --------------------------------------------------------------------------- #

def test_a_closed_port_is_no_supervisor_whatever_the_pid_file_says():
    # A stale pid file outlives its process; a server we cannot reach is not
    # a server, and calling that "foreign" would send an operator hunting for
    # a squatter that is not there.
    for pid_alive in (lambda: True, lambda: False):
        assert beads_service.shared_server_verdict(
            port_probe=lambda: False, pid_alive=pid_alive
        ) == beads_service.NO_SUPERVISOR


def test_an_answering_port_with_the_recorded_pid_is_ok():
    assert beads_service.shared_server_verdict(
        port_probe=lambda: True, pid_alive=lambda: True
    ) == beads_service.OK


def test_an_answering_port_with_a_foreign_process_is_foreign_owner():
    # The measured failure this exists for: an orphaned `dolt sql-server`
    # held 3308 for 3h19m with its config directory deleted, so `ss`/`lsof`
    # could not name it. A port-only check calls that healthy.
    assert beads_service.shared_server_verdict(
        port_probe=lambda: True, pid_alive=lambda: False
    ) == beads_service.FOREIGN_OWNER


def test_an_answering_port_with_no_pid_file_is_foreign_owner(shared):
    # No pid file at all, but something answers: a fresh machine has no pid
    # file AND no listener, so a listener without one is a stranger. The real
    # shared_pid_alive is used here -- no injection -- so the missing-file
    # branch is the one under test.
    assert not (shared / "dolt-server.pid").exists()
    assert beads_service.shared_server_verdict(
        port_probe=lambda: True
    ) == beads_service.FOREIGN_OWNER


def test_the_three_verdicts_are_distinct():
    # supervise branches on these literals; a typo shared between two of them
    # would silently merge "start the server" with "warn about a squatter".
    literals = {beads_service.OK, beads_service.NO_SUPERVISOR,
                beads_service.FOREIGN_OWNER}
    assert len(literals) == 3


# --------------------------------------------------------------------------- #
# board mode and startup refusal (the B rule, claunch-tma4m)
# --------------------------------------------------------------------------- #

def _board(tmp_path, mode):
    """A ``.beads/`` whose metadata.json says which backend it reads."""
    beads = tmp_path / ".beads"
    beads.mkdir(parents=True, exist_ok=True)
    (beads / "metadata.json").write_text(json.dumps({"dolt_mode": mode}))
    return beads


def test_a_server_mode_board_is_recognised_by_its_metadata(tmp_path):
    assert beads_service.board_uses_shared_server(_board(tmp_path, "server"))


def test_an_embedded_board_is_not_server_mode(tmp_path):
    assert not beads_service.board_uses_shared_server(_board(tmp_path, "embedded"))


def test_a_missing_metadata_file_is_not_server_mode(tmp_path):
    # A board that cannot say it uses the server must not be the reason a
    # daemon refuses to start -- else a half-migrated checkout could not be
    # repaired by starting the daemon to repair it.
    assert not beads_service.board_uses_shared_server(tmp_path / ".beads")


def test_valid_json_without_the_key_is_not_server_mode(tmp_path):
    # The same rule as a missing file, one step in: `{}` is a HALF-WRITTEN
    # metadata.json (valid JSON, no dolt_mode). A "not embedded" test would
    # read it as server mode and refuse to start the daemon, which is the
    # exact failure the neighbouring test forbids -- the repair the operator
    # needs is the daemon that the refusal would not let them start.
    #
    # Pinned because the mutant `!= "embedded"` survives every other case:
    # server -> True/True, embedded -> False/False, missing -> False/False,
    # and only {} splits (False/True).
    beads = tmp_path / ".beads"
    beads.mkdir(parents=True, exist_ok=True)
    (beads / "metadata.json").write_text("{}")
    assert not beads_service.board_uses_shared_server(beads)


def test_an_unknown_backend_name_is_not_server_mode(tmp_path):
    # Widened past the one mutant: only the literal "server" opens the gate.
    # A future `dolt_mode: proxied` or a typo must not make a daemon refuse
    # to start, and only an equality test gets that right by construction.
    for mode in ("proxied", "Server", "server ", "", None):
        beads = tmp_path / f".beads-{mode!r}"
        beads.mkdir()
        (beads / "metadata.json").write_text(json.dumps({"dolt_mode": mode}))
        assert not beads_service.board_uses_shared_server(beads), mode


def test_unparseable_metadata_is_not_server_mode(tmp_path):
    beads = tmp_path / ".beads"
    beads.mkdir()
    (beads / "metadata.json").write_text("{not json")
    assert not beads_service.board_uses_shared_server(beads)


def test_an_embeddeddolt_directory_is_not_mistaken_for_a_file(tmp_path):
    # The board is an `embeddeddolt` DIRECTORY beside beads.db, so a
    # file-existence check answers False for a healthy board. This pins that
    # the mode question is asked of metadata.json, not of the path shape.
    beads = _board(tmp_path, "server")
    (beads / "embeddeddolt").mkdir()
    assert beads_service.board_uses_shared_server(beads)


def test_all_embedded_starts_without_a_word(shared):
    # B: with every board embedded, a missing server blocks nothing and is
    # not even worth a warning -- that is today's normal state.
    def boom():
        raise AssertionError("the verdict must not be asked when no board "
                             "reads through the server")

    beads_dirs = [_board(shared / "a", "embedded")]
    assert beads_service.startup_refusal(
        beads_dirs, port_probe=boom, pid_alive=boom) is None


def test_a_server_board_with_no_supervisor_refuses(tmp_path):
    reason = beads_service.startup_refusal(
        [_board(tmp_path, "server")],
        port_probe=lambda: False, pid_alive=lambda: False)
    assert reason is not None
    assert "nothing answers" in reason
    assert "claunch beads service" in reason


def test_a_server_board_on_a_foreign_port_refuses(tmp_path):
    reason = beads_service.startup_refusal(
        [_board(tmp_path, "server")],
        port_probe=lambda: True, pid_alive=lambda: False)
    assert reason is not None
    assert "stranger" in reason or "not the one in" in reason


def test_a_server_board_with_our_own_server_starts(tmp_path):
    assert beads_service.startup_refusal(
        [_board(tmp_path, "server")],
        port_probe=lambda: True, pid_alive=lambda: True) is None


def test_one_server_board_among_embedded_ones_still_refuses(tmp_path):
    # The rule is "any board", so an embedded neighbour must not launder a
    # server-mode board's requirement.
    beads_dirs = [_board(tmp_path / "a", "embedded"),
                  _board(tmp_path / "b", "server")]
    assert beads_service.startup_refusal(
        beads_dirs, port_probe=lambda: False, pid_alive=lambda: False
    ) is not None


def test_the_two_refusals_say_different_things(tmp_path):
    # An operator paged by "no supervisor" looks for a stopped service; by
    # "foreign owner" they look for a squatter. One sentence for both would
    # send every page to the wrong place.
    beads_dirs = [_board(tmp_path, "server")]
    absent = beads_service.startup_refusal(
        beads_dirs, port_probe=lambda: False, pid_alive=lambda: False)
    foreign = beads_service.startup_refusal(
        beads_dirs, port_probe=lambda: True, pid_alive=lambda: False)
    assert absent != foreign


# --------------------------------------------------------------------------- #
# the seam: supervise must pass the pid probe it was given
# --------------------------------------------------------------------------- #

def test_a_healthy_server_logs_no_warning(shared):
    # The existing OK-path test only asserts "answering" is present, so a
    # supervise that hardwired `pid_alive` to False would log a FALSE
    # warning on every poll and still pass it. That is the failure this
    # pins: a server emitting a false warning each poll buries the true one,
    # which is exactly how the orphaned dolt held 3308 for 3h19m.
    lines = []
    rc = beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: True, pid_alive=lambda: True,
        starter=lambda d: None)
    assert rc == 0
    assert any("answering" in ln for ln in lines)
    assert not any("WARNING" in ln for ln in lines), (
        f"a live recorded pid must not warn; got {lines!r}")


def test_supervise_uses_the_pid_probe_it_was_handed(shared):
    # The seam has two halves and both can regress independently: the probe
    # can be replaced inside supervise, or it can be dropped on the way into
    # shared_server_verdict (which would then read the real pid file). This
    # asserts the INJECTED answer reaches the verdict: a dead injected probe
    # must produce the foreign-owner warning, and a live one must not.
    dead = []
    beads_service.supervise(
        shared, once=True, out=dead.append,
        port_probe=lambda: True, pid_alive=lambda: False,
        starter=lambda d: None)
    assert any("another program may own this port" in ln for ln in dead), (
        "a dead injected pid probe must reach the verdict as foreign_owner")

    live = []
    beads_service.supervise(
        shared, once=True, out=live.append,
        port_probe=lambda: True, pid_alive=lambda: True,
        starter=lambda d: None)
    assert not any("another program may own this port" in ln for ln in live)


# --------------------------------------------------------------------------- #
# a start that cannot succeed is not retried (claunch-pujx6, 후속 ④)
# --------------------------------------------------------------------------- #
#
# Measured 2026-11-20: with every board embedded, ``bd dolt start`` answered
# "not supported in embedded mode (no Dolt server)" and the supervisor printed
# that line every poll for 5m49s -- no exit code, no warning. A deployment
# step that was forgotten wore the shape of a harmless log line.
#
# The first version of this branch asked ``any_board_uses_shared_server`` --
# "does ANY registered board use the server?" -- and was wrong in both
# directions, which the four tests below pin by name. The daemon's question is
# the whole machine's; the supervisor's is the one board ``bd`` will run in,
# because ``start_server`` passes ``cwd=from_dir``.

def _probe(tmp_path, mode):
    """A ``board_probe`` answering one fixed board, whatever ``from_dir``."""

    def probe(from_dir):
        return _board(tmp_path, mode)

    return probe


def test_no_server_board_exits_on_the_first_pass(shared, tmp_path):
    # The regression test. Before the split this looped forever, so a test
    # that only asserted "returns non-zero" would hang instead of failing:
    # the starter here raises, so an implementation that reaches it fails
    # loudly on the first pass rather than sleeping through the poll.
    calls = []

    def starter(from_dir):
        calls.append(from_dir)
        raise AssertionError(
            "bd must not be called when the board already answers the "
            "question -- and reaching it here means the loop was entered")

    lines = []

    def wait(seconds):          # pragma: no cover - must not be reached
        raise AssertionError("the bootstrap refusal must not poll")

    rc = beads_service.supervise(
        shared, once=False, poll=0.01, out=lines.append,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=starter, board_probe=_probe(tmp_path, "embedded"),
        wait=wait)
    assert rc == beads_service.BOOTSTRAP_REQUIRED_EXIT
    assert rc != 0
    assert calls == [], (
        "the failure is already known from the board; calling the starter "
        "only adds 'bd said no' noise to the operator's log")


def test_the_bootstrap_branch_says_the_command_to_run(shared, tmp_path):
    # An operator reads one line at the end of a service log. "not answering"
    # would leave them probing 3308; the next action has to be in the line.
    #
    # ``wait`` raises rather than returning: what this test reads is the
    # MESSAGE, and reaching the poll at all means the refusal did not happen.
    # Without an injected wait the ``poll=3600.0`` below is a real sleep, so a
    # change that removed the early return made this test HANG instead of fail
    # -- a third outcome besides red and green, and one that mutation testing
    # cannot read. Measured: with the guard ignored, ``wait=lambda s: None``
    # still hangs (an instant wait just spins the loop), while a raising wait
    # stops it on the first pass.
    lines = []

    def wait(seconds):          # pragma: no cover - must not be reached
        raise AssertionError("the bootstrap refusal must not poll")

    beads_service.supervise(
        shared, once=False, poll=3600.0, out=lines.append,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=lambda d: None, board_probe=_probe(tmp_path, "embedded"),
        wait=wait)
    joined = "\n".join(lines)
    assert "bd init --shared-server" in joined
    assert "no board reads through the shared Dolt server" in joined


def test_a_server_board_still_polls_through_a_failed_start(shared, tmp_path):
    # The other half of the split, and the reason it is a branch and not a
    # removal: when the board IS in server mode the failure can be transient
    # (the server died, the board is fine), so the loop must keep retrying.
    # ``once=True`` proves the starter ran and the pass completed normally;
    # the rc must be 0, not the bootstrap code.
    started = []

    def starter(from_dir):
        started.append(from_dir)
        return subprocess.CompletedProcess(["bd", "dolt", "start"], 1, "",
                                           "connection refused")

    lines = []
    rc = beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=starter, board_probe=_probe(tmp_path, "server"))
    assert rc == 0
    assert started == [tmp_path / ".beads"], (
        "a server-mode board must still reach 'bd'")
    assert any("start failed (1)" in ln for ln in lines)


def test_an_unknown_board_keeps_the_old_behaviour(shared):
    # ``None`` is "the board could not be read", and turning that into a
    # refusal would stop a machine whose board nobody managed to resolve. It
    # is also the default: every caller that predates this argument keeps the
    # polling behaviour it had.
    started = []

    def starter(from_dir):
        started.append(from_dir)
        return subprocess.CompletedProcess(["bd", "dolt", "start"], 1, "", "x")

    lines = []
    rc = beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: False, pid_alive=lambda: False, starter=starter,
        # Neither the registry nor the hint can name a board: bd is still
        # asked, because the question was never answered.
        enumerator=lambda: None, board_probe=lambda from_dir: None)
    assert rc == 0
    assert started == [shared], (
        "an unreadable registry must still let bd try -- refusing on a read "
        "failure is the collapse this pins")


def test_a_lookup_that_failed_is_unknown_not_embedded(shared):
    # ``None`` from the ENUMERATOR is a registry read that failed. Collapsing
    # it onto "no server board" is the collapse the correction forbids: it
    # would refuse a machine whose registry merely could not be read, and the
    # refusal is a hard stop (exit 5 in the foreground). An EMPTY list is the
    # different, known answer and is covered by
    # ``test_an_embedded_machine_with_no_server_board_still_stops``.
    started = []

    def starter(from_dir):
        started.append(from_dir)
        return subprocess.CompletedProcess(["bd", "dolt", "start"], 1, "", "x")

    lines = []
    rc = beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=starter, enumerator=lambda: None,
        board_probe=lambda from_dir: None)
    assert rc == 0, "a registry read failure must not become the exit-5 refusal"
    assert started == [shared]
    assert not any("bd init --shared-server" in ln for ln in lines), (
        "an unreadable registry must not print the bootstrap instruction -- "
        "nobody knows yet whether the bootstrap is missing")


def test_a_server_board_beside_an_embedded_from_dir_does_not_refuse(shared, tmp_path):    # THE regression test for the correction (2962dd9d), and the exact
    # inversion of what this file asserted before it. A machine with a server
    # board A registered and ``--from`` pointing at an embedded board B must
    # NOT refuse: there is one machine-wide server, ``bd dolt start`` from A
    # brings it up, and B's backend does not decide that. The old guard asked
    # about B alone and stopped the bootstrap that was already done.
    started = []

    def starter(from_dir):
        started.append(from_dir)
        return subprocess.CompletedProcess(["bd", "dolt", "start"], 0, "", "")

    server = _board(tmp_path / "a", "server")
    beads_service.supervise(
        shared, once=True, out=lambda ln: None,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=starter, enumerator=lambda: [server],
        board_probe=_probe(tmp_path / "b", "embedded"))
    assert started == [server], (
        "a registered server board must be started even when --from names an "
        "embedded one -- refusing there is the (A) direction of the old bug")


def test_an_embedded_machine_with_no_server_board_still_stops(shared, tmp_path):
    # The other side of the same correction: with NO server board anywhere,
    # ``bd dolt start`` really is hopeless, so the foreground supervisor must
    # still say so and stop. Without this the fix could be "never refuse",
    # which would put back the silent infinite retry.
    calls = []

    def starter(from_dir):
        calls.append(from_dir)
        raise AssertionError("no server board means bd must not be called")

    def wait(seconds):          # pragma: no cover - must not be reached
        raise AssertionError(
            "no server board means the refusal must not poll")

    rc = beads_service.supervise(
        shared, once=False, poll=0.01, out=lambda ln: None,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=starter,
        enumerator=lambda: [_board(tmp_path / "a", "embedded")],
        board_probe=_probe(tmp_path / "b", "embedded"),
        stop_when_bootstrap_missing=True,
        wait=wait)
    assert rc == beads_service.BOOTSTRAP_REQUIRED_EXIT
    assert calls == []


def test_a_server_from_dir_outside_the_registry_is_not_refused(shared, tmp_path):
    # The reviewer's case (B), still valid after the correction. ``bd`` runs
    # with ``cwd=from_dir`` and would have succeeded, so refusing here would
    # block a start that works. The registry is EMPTY and only the hint names
    # a server board -- which is why ``board_of`` stays in the candidate set.
    started = []

    def starter(from_dir):
        started.append(from_dir)
        return subprocess.CompletedProcess(["bd", "dolt", "start"], 0, "", "")

    rc = beads_service.supervise(
        shared, once=True, out=lambda ln: None,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=starter, enumerator=lambda: [],
        board_probe=_probe(tmp_path, "server"))
    assert rc == 0
    assert started == [tmp_path / ".beads"], (
        "a server-mode from_dir must reach 'bd' even when no registry names it")


# --------------------------------------------------------------------------- #
# which board does bd resolve from from_dir (the predicate itself)
# --------------------------------------------------------------------------- #

def test_board_of_names_the_beads_dir_under_the_root(tmp_path):
    # The plain layout, and the one every other branch assumes. ``bd`` runs
    # with ``cwd=from_dir``, so ``<from_dir>/.beads`` is the board its answer
    # is about.
    repo = tmp_path / "repo"
    _board(repo, "server")
    assert beads_service.board_of(repo) == repo / ".beads"


@pytest.mark.parametrize("mode", ["server", "embedded"])
@pytest.mark.parametrize("depth", [0, 1, 3])
def test_board_of_walks_up_the_way_bd_does(tmp_path, mode, depth):
    # ``bd`` started in ``repo/src/deep`` finds ``repo/.beads``; a predicate
    # that read ``from_dir / ".beads"`` would answer "embedded" for a
    # server-mode board one level up and refuse a start that would have
    # succeeded. Both axes are covered because the wrong predicate is green
    # on exactly the root case: ``depth=0`` passes for it and ``depth>0``
    # does not.
    repo = tmp_path / "repo"
    _board(repo, mode)
    here = repo
    for n in range(depth):
        here = here / f"d{n}"
        here.mkdir()

    found = beads_service.board_of(here)

    assert found == repo / ".beads", (
        "bd walks up from cwd; a board above from_dir is the board it runs in")
    assert beads_service.board_uses_shared_server(found) is (mode == "server")


def test_board_of_follows_an_override_the_plain_rule_would_miss(tmp_path):
    # ``beads.boards.<name>`` can move a registered workspace's board out of
    # ``<root>/.beads``. Reading ``from_dir / ".beads"`` by hand would then
    # describe a board bd is not running in -- the same class of error as the
    # one this whole section exists to stop.
    from claude_launcher import beads_db

    repo = tmp_path / "repo"
    repo.mkdir()
    _board(repo, "embedded")
    moved = tmp_path / "elsewhere" / "beads.db"
    moved.parent.mkdir()
    beads_db.set_db("w", str(moved))
    try:
        # Registered as workspace "w" so ``workspaces.owning`` claims the
        # directory and the override applies.
        from claude_launcher import workspaces

        workspaces.add(str(repo), "w")
        assert beads_service.board_of(repo) == moved.parent
    finally:
        beads_db.clear_db("w")
        try:
            workspaces.remove("w")
        except Exception:  # noqa: BLE001 - already gone is fine
            pass


def test_board_of_is_none_for_a_directory_no_rule_claims(tmp_path, monkeypatch):
    # A scratch directory derives no board. ``None`` here means "unknown",
    # and ``supervise`` keeps retrying rather than refusing on it.
    from claude_launcher import cli_beads

    monkeypatch.setattr(cli_beads, "resolve", lambda cwd=None: None)
    assert beads_service.board_of(tmp_path) is None


def test_board_of_is_none_when_the_resolver_raises(tmp_path, monkeypatch):
    from claude_launcher import cli_beads

    def boom(*a, **kw):
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(cli_beads, "resolve", boom)
    assert beads_service.board_of(tmp_path) is None


# --------------------------------------------------------------------------- #
# the CLI reaches the decision (the wiring a predicate swap can hide)
# --------------------------------------------------------------------------- #
#
# A reviewer mutated ``run()`` to stop passing the board to ``supervise`` and
# the suite stayed green: nothing crossed the CLI boundary, so every test
# above was proving the function in isolation. Swapping the predicate for a
# resolved-from-``from_dir`` one removes the argument that mutation touched,
# which would silently retire the axis rather than cover it. This test walks
# ``run()`` itself, so the path an operator's ``claunch beads service`` takes
# is measured by something.

def test_run_reaches_the_bootstrap_refusal_from_the_arguments(
        shared, tmp_path, monkeypatch):
    # ``--foreground`` is the mode that stops with exit 5 (a person is
    # watching); the detached default says the sentence once and keeps polling
    # instead, which is pinned separately below. This one walks ``run()`` so
    # the path an operator's ``claunch beads service --foreground`` takes is
    # measured by something rather than only the function in isolation.
    repo = tmp_path / "repo"
    _board(repo, "embedded")
    monkeypatch.setattr(beads_service, "port_open", lambda: False)
    monkeypatch.setattr(beads_service, "shared_pid_alive", lambda: False)
    monkeypatch.setattr(beads_service, "board_beads_dirs", lambda: [repo / ".beads"])

    def no_bd(*a, **kw):
        raise AssertionError("no server board means bd must not be called")

    monkeypatch.setattr(beads_service, "start_server", no_bd)

    import argparse

    args = argparse.Namespace(from_dir=str(repo), poll=0.01, once=False,
                              foreground=True)

    def wait(seconds):          # pragma: no cover - must not be reached
        raise AssertionError("the bootstrap refusal must not poll")

    assert beads_service.run(args, wait=wait) == \
        beads_service.BOOTSTRAP_REQUIRED_EXIT


def test_run_without_foreground_detaches_instead_of_refusing(
        shared, tmp_path, monkeypatch):
    # The CLI default must NOT run the foreground loop, so the bootstrap
    # branch cannot stop it with 5: it detaches and the child is the one that
    # keeps polling. Injected ``spawn`` proves no process was started.
    repo = tmp_path / "repo"
    _board(repo, "embedded")
    spawned = []

    def fake_spawn(argv, log):
        # The real child writes its own pid after taking the lock; the parent
        # only reports success once it sees that, so the fake must too.
        spawned.append(argv)
        beads_service.pid_path().write_text("4242\n")
        return object()

    import argparse

    args = argparse.Namespace(from_dir=str(repo), poll=0.01, once=False,
                              foreground=False)
    rc = beads_service.detach(
        repo, args, spawn=fake_spawn,
        lock_held=lambda: False, pid_alive=lambda pid: pid == 4242,
        wait=lambda s: None,
        out=lambda line: None)
    assert rc == 0
    assert len(spawned) == 1, "the default mode must spawn exactly one child"
    assert "--foreground" in spawned[0], (
        "the child runs attached, or it would detach again")
    assert "--once" not in spawned[0], (
        "the child is the resident loop, not a single pass")
    assert "--keep-polling" in spawned[0], (
        "without this the child inherits --foreground's exit-5 bootstrap "
        "behaviour and dies silently the first time the bootstrap is missing")



# --------------------------------------------------------------------------- #
# self-detach (claunch-n5gau)
# --------------------------------------------------------------------------- #
#
# `claunch beads service` used to run only in the foreground: started from a
# terminal it shared that terminal's session (sid == the shell's pid, tty ==
# pts/16), so closing the window took the machine's only supervisor with it.
# Measured 2026-11-20 on pid 3262882 vs the daemon's 2670517 (`sid == own pid`,
# `tty == ?` for the daemon, neither for the supervisor).
#
# The ordering is the trap this section pins: the lock is taken by the CHILD.
# A parent that took it first would hold it while the child started, and the
# child would die with AlreadyRunning -- the exact failure the order avoids.

def _args(**kw):
    import argparse
    base = {"from_dir": None, "poll": 0.5, "once": False, "foreground": False}
    base.update(kw)
    return argparse.Namespace(**base)


def test_detach_returns_zero_and_records_the_childs_pid(shared, tmp_path):
    # Requirement 1: the return value is 0 and pid_path() names the child --
    # with no process actually started.
    spawned = []

    def fake_spawn(argv, log):
        spawned.append((argv, log))
        beads_service.pid_path().write_text("777\n")
        return object()

    lines = []
    rc = beads_service.detach(
        tmp_path, _args(), out=lines.append, spawn=fake_spawn,
        lock_held=lambda: False, pid_alive=lambda pid: pid == 777,
        wait=lambda s: None)
    assert rc == 0
    assert beads_service.pid_path().read_text().strip() == "777"
    assert len(spawned) == 1
    assert any("detached" in ln and "777" in ln for ln in lines), (
        "the operator needs the pid and the log path back on stdout")


def test_detach_does_not_report_success_it_did_not_observe(shared, tmp_path):
    # A child that dies immediately still lets Popen return happily. Reporting
    # 0 there would tell the operator a supervisor is running when it is not,
    # which is worse than the refusal.
    rc = beads_service.detach(
        tmp_path, _args(), out=lambda line: None,
        spawn=lambda argv, log: object(),      # never writes a pid
        lock_held=lambda: False, pid_alive=lambda pid: True,
        wait=lambda s: None, spawn_wait=0.01)
    assert rc == 1


def test_detach_refuses_without_spawning_when_the_lock_is_held(shared, tmp_path):
    # Requirement 5, and the reason the parent never takes the lock: a second
    # invocation creates NO process at all.
    spawned = []

    def boom(argv, log):        # pragma: no cover - must not be reached
        spawned.append(argv)
        raise AssertionError("a held lock must not start a child")

    rc = beads_service.detach(
        tmp_path, _args(), out=lambda line: None, spawn=boom,
        lock_held=lambda: True, pid_alive=lambda pid: True,
        wait=lambda s: None)
    assert rc == 1
    assert spawned == []


def test_a_stale_pid_file_does_not_read_as_a_running_child(shared, tmp_path):
    # A pid file left by an earlier supervisor names a pid that may have been
    # reused. It is removed before spawning, so "pid_path() exists" can only
    # mean the new child wrote it after taking the lock.
    beads_service.pid_path().write_text("999999\n")
    seen = {}

    def fake_spawn(argv, log):
        seen["existed_at_spawn"] = beads_service.pid_path().exists()
        return object()

    rc = beads_service.detach(
        tmp_path, _args(), out=lambda line: None, spawn=fake_spawn,
        lock_held=lambda: False, pid_alive=lambda pid: False,
        wait=lambda s: None, spawn_wait=0.01)
    assert rc == 1
    assert seen["existed_at_spawn"] is False, (
        "a stale pid file survived into the spawn window and could be read "
        "back as the child's")


def test_a_concurrent_parent_does_not_erase_the_pid_file(shared, tmp_path):
    # claunch-xo0bq. The lock check does not exclude a second parent: two
    # invocations can both see nobody holding the lock before either child has
    # taken it. The loser's unlink then deletes the pid file the winner's child
    # has just written, leaving a live supervisor with no pid file -- and the
    # loser reports "did not come up" while a supervisor is in fact running.
    #
    # The order below is the one measured in the issue:
    #   A: lock_held -> False
    #   B: lock_held -> False        (A's child has not taken the lock yet)
    #   A: unlink, spawn -> child takes the lock and writes its pid
    #   B: unlink                    <- this is the deletion that must not happen
    #   B: spawn -> AlreadyRunning
    #
    # Both parents are driven through ``detach`` with ``lock_held`` returning
    # False, which is exactly the interleaving; no threads are needed because
    # the bad ordering is in the sequence of calls, not in the timing.
    def spawn_a(argv, log):
        beads_service.pid_path().write_text("1001\n")
        return object()

    def spawn_b(argv, log):     # B's child dies with AlreadyRunning
        return object()

    alive = lambda pid: pid == 1001     # 1001 is A's child; it is running

    rc_a = beads_service.detach(
        tmp_path, _args(), out=lambda line: None, spawn=spawn_a,
        lock_held=lambda: False, pid_alive=alive,
        wait=lambda s: None, spawn_wait=0.01)
    assert rc_a == 0

    rc_b = beads_service.detach(
        tmp_path, _args(), out=lambda line: None, spawn=spawn_b,
        lock_held=lambda: False, pid_alive=alive,
        wait=lambda s: None, spawn_wait=0.01)

    assert beads_service.pid_path().exists(), (
        "the second parent deleted the pid file of the supervisor the first "
        "parent started; a live supervisor is now invisible")
    assert beads_service.pid_path().read_text().strip() == "1001", (
        "the survivor must still be A's child, not B's dead one")
    # B is not told it started a supervisor of its own, but it is also not
    # told the machine has none -- a live one is running.
    assert rc_b == 0, (
        "a concurrent parent whose child lost the lock should report that a "
        "supervisor is up (it read the live pid), not 'did not come up'")


def test_once_does_not_detach(shared, tmp_path, monkeypatch):
    # Requirement 2: --once is a single pass and starts no process.
    monkeypatch.setattr(beads_service, "port_open", lambda: False)
    monkeypatch.setattr(beads_service, "shared_pid_alive", lambda: False)
    monkeypatch.setattr(beads_service, "board_beads_dirs",
                        lambda: [_board(tmp_path, "server")])

    def boom(*a, **kw):         # pragma: no cover - must not be reached
        raise AssertionError("--once must not detach")

    monkeypatch.setattr(beads_service, "_popen_detached", boom)
    monkeypatch.setattr(beads_service, "start_server",
                        lambda d: subprocess.CompletedProcess(["bd"], 0, "", ""))
    assert beads_service.run(_args(from_dir=str(tmp_path), once=True)) == 0


def test_foreground_does_not_detach(shared, tmp_path, monkeypatch):
    # Requirement 3: --foreground stays attached and starts no process.
    monkeypatch.setattr(beads_service, "port_open", lambda: False)
    monkeypatch.setattr(beads_service, "shared_pid_alive", lambda: False)
    monkeypatch.setattr(beads_service, "board_beads_dirs",
                        lambda: [_board(tmp_path, "server")])

    def boom(*a, **kw):         # pragma: no cover - must not be reached
        raise AssertionError("--foreground must not detach")

    monkeypatch.setattr(beads_service, "_popen_detached", boom)
    monkeypatch.setattr(beads_service, "start_server",
                        lambda d: subprocess.CompletedProcess(["bd"], 0, "", ""))
    assert beads_service.run(
        _args(from_dir=str(tmp_path), once=True, foreground=True)) == 0


def test_once_still_exits_five_when_the_bootstrap_is_missing(
        shared, tmp_path, monkeypatch):
    # ``--once`` is not the same question as ``--foreground``: it asks "one
    # pass or many", not "is a person reading". The mode split introduced
    # ``stop_when_bootstrap_missing`` and folded ``--once`` into the
    # foreground arm, so a single pass with no server-mode board started
    # returning 0 where 7521c47a5 returned BOOTSTRAP_REQUIRED_EXIT.
    #
    # 0 is the dangerous answer here: a timer that runs ``--once`` reads it
    # as "the server is up", while the bootstrap makes ``bd dolt start`` fail
    # deterministically forever. That is the silent-never-comes-up failure
    # this whole branch exists to remove, so the exit code is pinned.
    #
    # Found by the reviewer (s7073-k) at a6536629d; nothing in the suite
    # covered it -- ``test_no_server_board_exits_on_the_first_pass`` calls
    # ``supervise(once=False)``.
    monkeypatch.setattr(beads_service, "port_open", lambda: False)
    monkeypatch.setattr(beads_service, "shared_pid_alive", lambda: False)
    # A registry that reads fine and holds no server-mode board: a known
    # "nothing", which is the refusal branch (None would mean "unknown").
    monkeypatch.setattr(beads_service, "board_beads_dirs",
                        lambda: [_board(tmp_path, "embedded")])
    started = []

    def boom(*a, **kw):         # pragma: no cover - must not be reached
        started.append(1)
        raise AssertionError("--once must not detach")

    monkeypatch.setattr(beads_service, "_popen_detached", boom)
    rc = beads_service.run(_args(from_dir=str(tmp_path), once=True))
    assert rc == beads_service.BOOTSTRAP_REQUIRED_EXIT
    assert started == [], "--once must not spawn a supervisor either"


def test_board_beads_dirs_answers_unknown_when_the_registry_cannot_be_read(
        monkeypatch):
    # ``None`` is not ``[]``, and this is the function that decides which one a
    # registry failure becomes. Swapping the ``return None`` for ``return []``
    # left the whole module green (reviewer s7073-k's D7), because every other
    # test replaces ``board_beads_dirs`` with a stub -- nothing exercised its
    # own failure path.
    #
    # The distinction is load-bearing: ``[]`` means "I looked, no registered
    # board reads through the server" and becomes the bootstrap refusal, while
    # ``None`` means "the registry could not be read" and keeps the supervisor
    # polling. A one-line change between them turns an unreadable config into a
    # permanently refused supervisor.
    import claude_launcher.workspaces as workspaces

    def boom(*a, **kw):
        raise RuntimeError("the registry could not be read")

    monkeypatch.setattr(workspaces, "list_all", boom)
    assert beads_service.board_beads_dirs() is None, (
        "a registry read that fails must be UNKNOWN (None), not an empty list "
        "-- [] would refuse the bootstrap on a config that could be repaired")

    monkeypatch.setattr(workspaces, "list_all", lambda *a, **kw: [])
    assert beads_service.board_beads_dirs() == [], (
        "a readable registry with no workspace is a known-empty, and that IS "
        "the refusal -- the two answers must not collapse")


def test_the_cli_default_reaches_detach(shared, tmp_path, monkeypatch):
    # The one path the operator actually types: ``claunch beads service``
    # with neither ``--foreground`` nor ``--once``. Every other detach test
    # calls ``detach()`` itself, so the branch in ``run()`` that decides to
    # call it had no test of its own -- the reviewer (s7073-k) found that
    # replacing that branch with ``if False:`` still left the module green.
    #
    # So this walks ``run(_args())`` with the CLI defaults and pins that
    # ``_popen_detached`` was reached. ``detach`` is monkeypatched to record
    # rather than spawn, so no process starts and the lock is never taken.
    reached = []

    def fake_detach(from_dir, args, **kw):
        reached.append(from_dir)
        return 0

    monkeypatch.setattr(beads_service, "detach", fake_detach)
    monkeypatch.setattr(beads_service, "port_open", lambda: False)
    monkeypatch.setattr(beads_service, "shared_pid_alive", lambda: False)

    def boom(*a, **kw):         # pragma: no cover - must not be reached
        raise AssertionError(
            "the default mode must hand off to detach, not supervise")

    monkeypatch.setattr(beads_service, "supervise", boom)
    rc = beads_service.run(_args(from_dir=str(tmp_path)))
    assert rc == 0
    assert reached == [tmp_path.resolve()], (
        "the CLI default (no --foreground, no --once) must detach")


def test_the_bootstrap_sentence_is_said_once_when_detached(shared, tmp_path):
    # Requirement 4, the half whose meaning changed with ④. A detached
    # supervisor has nobody watching and nothing that restarts it, so stopping
    # with exit 5 would leave the machine with no supervisor even after the
    # bootstrap finally runs. It says the sentence ONCE and keeps polling --
    # the original defect was saying it every poll, not polling itself.
    #
    # The loop is bounded from inside ``wait``: each poll appends to ``out``,
    # so once four passes have been recorded the injected wait raises to leave.
    # That makes the count observable without sleeping for real.
    out_lines = []
    embedded = _board(tmp_path, "embedded")
    passes = []

    class Enough(Exception):
        pass

    def wait(seconds):
        passes.append(1)
        if len(passes) >= 4:
            raise Enough("four polling passes observed")

    with pytest.raises(Enough):
        beads_service.supervise(
            tmp_path, once=False, poll=0.0, out=out_lines.append,
            stop_when_bootstrap_missing=False,
            port_probe=lambda: False, pid_alive=lambda: False,
            starter=lambda d: None,
            enumerator=lambda: [embedded],
            board_probe=lambda d: None,
            wait=wait)

    joined = "\n".join(out_lines)
    assert "bd init --shared-server" in joined, (
        "the detached mode must still say what the operator has to do")
    assert joined.count("bd init --shared-server") == 1, (
        "the bootstrap instruction must be said exactly once, not every poll; "
        f"got {joined.count('bd init --shared-server')} in {len(passes)} passes")
    assert "starting the shared server" not in joined, (
        "with no server board the starter must not be called -- its answer is "
        "already known and only adds 'bd said no' noise")


def test_foreground_bootstrap_stops_on_the_first_pass(shared, tmp_path):
    # The other half of ④: the foreground mode stops with exit 5 rather than
    # polling, because a person is looking at that terminal. ``wait`` raises
    # if it is ever reached, so an implementation that kept polling fails
    # loudly instead of hanging the suite.
    out_lines = []
    embedded = _board(tmp_path, "embedded")

    def wait(seconds):          # pragma: no cover - must not be reached
        raise AssertionError("the foreground mode must not poll after a "
                             "bootstrap refusal")

    rc = beads_service.supervise(
        tmp_path, once=False, poll=0.0, out=out_lines.append,
        stop_when_bootstrap_missing=True,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=lambda d: None,
        enumerator=lambda: [embedded],
        board_probe=lambda d: None,
        wait=wait)
    assert rc == beads_service.BOOTSTRAP_REQUIRED_EXIT
    joined = "\n".join(out_lines)
    assert joined.count("bd init --shared-server") == 1


def test_the_from_board_is_preferred_when_it_is_itself_server_mode(shared, tmp_path):
    # The pick rule recorded on the issue (claunch-n5gau comment): when several
    # boards are in server mode, ``--from`` wins if it is one of them, because
    # the operator pointed at it and the log line should name the board they
    # meant. Any of them starts the same machine-wide server, so the rule only
    # has to be deterministic -- and this pins which way.
    a = _board(tmp_path / "a", "server")
    b = _board(tmp_path / "b", "server")
    started = []

    def starter(from_dir):
        started.append(from_dir)
        return subprocess.CompletedProcess(["bd"], 0, "", "")

    beads_service.supervise(
        shared, once=True, out=lambda ln: None,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=starter, enumerator=lambda: [a, b],
        board_probe=lambda d: b)
    assert started == [b], (
        "--from named b, which is itself in server mode; enumerator order "
        "would have picked a")


def test_the_first_enumerated_board_is_used_when_from_is_not_server_mode(
        shared, tmp_path):
    # The other arm of the same rule: ``--from`` resolves to an embedded board,
    # so it cannot be the one to start in; the registry's first server board
    # is used instead, and it is still a server board that gets started.
    a = _board(tmp_path / "a", "server")
    b = _board(tmp_path / "b", "server")
    started = []
    embedded = _board(tmp_path / "c", "embedded")

    def starter(from_dir):
        started.append(from_dir)
        return subprocess.CompletedProcess(["bd"], 0, "", "")

    beads_service.supervise(
        shared, once=True, out=lambda ln: None,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=starter, enumerator=lambda: [a, b],
        board_probe=lambda d: embedded)
    assert started == [a], (
        "an embedded --from board cannot be started in; the first server "
        "board in registry order is the deterministic answer")


# --------------------------------------------------------------------------- #
# the three-valued board mode (claunch-d4z32)
# --------------------------------------------------------------------------- #
def _board_both(tmp_path, *, metadata_mode, yaml_shared, name="b"):
    """A ``.beads/`` with EITHER file written, or both.

    ``None`` means "do not write that file at all", which is the state that
    makes the two files disagree -- the whole reason the verdict has three
    values.
    """
    import yaml as _yaml

    beads = tmp_path / name / ".beads"
    beads.mkdir(parents=True)
    if metadata_mode is not None:
        (beads / "metadata.json").write_text(
            json.dumps({"dolt_mode": metadata_mode}))
    if yaml_shared is not None:
        (beads / "config.yaml").write_text(
            _yaml.safe_dump({"dolt": {"shared-server": yaml_shared}}))
    return beads


@pytest.mark.parametrize("label, metadata_mode, yaml_shared, expected", [
    # the three shapes measured on bd 1.3.4 -- see claunch-d4z32's comment
    ("embedded", "embedded", None, beads_service.BOARD_EMBEDDED),
    ("shared-server", "server", True, beads_service.BOARD_SERVER),
    ("--server --server-port 3391", "server", None,
     beads_service.BOARD_MODE_MISMATCH),
    # and the two disagreements, one file at a time
    ("yaml asks, metadata never recorded", "embedded", True,
     beads_service.BOARD_MODE_MISMATCH),
    ("metadata says server, yaml says no", "server", False,
     beads_service.BOARD_MODE_MISMATCH),
])
def test_the_five_board_shapes_decide_to_their_own_answers(
        tmp_path, label, metadata_mode, yaml_shared, expected):
    """**Both files are read, and disagreement is its own answer.**

    The measured facts this pins (bd 1.3.4, 2026-11-20):

    * a ``--server --server-port 3391`` board writes ``dolt_mode: "server"``
      and NO ``dolt.shared-server`` -- so metadata alone calls it a
      shared-server board, which it is not;
    * ``bd config set dolt.shared-server true`` writes only ``config.yaml``
      and leaves metadata alone -- the mirror image;
    * when both are present and disagree, ``bd`` obeys ``config.yaml``
      (measured: metadata naming 3391, yaml saying shared-server, bd dials
      3308).

    A boolean predicate cannot carry that, which is why the third value
    exists. Each row is a separate shape rather than a loop over "server",
    because the answer differs by WHICH file said it.
    """
    beads = _board_both(tmp_path, metadata_mode=metadata_mode,
                        yaml_shared=yaml_shared, name=label.replace(" ", "_"))
    assert beads_service.board_board_mode(beads) == expected, label


def test_a_mismatch_counts_as_server_for_the_daemons_refusal(tmp_path):
    """The bool predicate is CONSERVATIVE over the three-valued one.

    The B rule uses it to decide whether to refuse starting without a
    server. Refusing is recoverable (start the supervisor); reading boards
    through a stranger's server is not -- so a board that only MIGHT need
    the server is counted as needing it.
    """
    beads = _board_both(tmp_path, metadata_mode="server", yaml_shared=None)
    assert beads_service.board_board_mode(beads) == beads_service.BOARD_MODE_MISMATCH
    assert beads_service.board_uses_shared_server(beads) is True
    # And the truly-embedded board is not swept up by that.
    plain = _board_both(tmp_path, metadata_mode="embedded", yaml_shared=None,
                        name="plain")
    assert beads_service.board_uses_shared_server(plain) is False


def test_a_server_board_without_the_yaml_key_is_a_mismatch_not_a_server():
    """The defect this issue fixes, stated as the assertion that bleeds.

    Before claunch-d4z32, ``board_uses_shared_server`` returned True for a
    ``--server --server-port 3391`` board, so the daemon's B rule counted it
    as reading the machine-wide shared server and refused to start when 3308
    was empty. Every real board is embedded today, so the false positive
    could not fire -- and the boards this migration creates are exactly the
    ones that would make it fire.
    """
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        beads = _board_both(Path(tmp), metadata_mode="server",
                            yaml_shared=None)
        assert beads_service.board_board_mode(beads) != beads_service.BOARD_SERVER


def test_the_three_board_modes_are_distinct():
    # api.py's mode column and the migration's comparison both branch on
    # these literals; a typo shared between two would merge "on the server"
    # with "the files disagree".
    literals = {beads_service.BOARD_EMBEDDED, beads_service.BOARD_SERVER,
                beads_service.BOARD_MODE_MISMATCH}
    assert len(literals) == 3


# --------------------------------------------------------------------------- #
# the mode cache (claunch-pxir7.1)
# --------------------------------------------------------------------------- #
def _counting_yaml(monkeypatch):
    """Count the yaml reads :func:`board_board_mode` makes."""
    calls = []
    real = beads_service._config_says_shared_server

    def counted(beads_dir):
        calls.append(str(beads_dir))
        return real(beads_dir)

    monkeypatch.setattr(beads_service, "_config_says_shared_server", counted)
    return calls


def test_the_mode_is_read_once_while_the_two_files_stay_put(tmp_path, monkeypatch):
    """The point of the cache: the dashboard asks per session, the gate per
    ``br`` call, and neither should re-parse a yaml that did not change."""
    beads = _board_both(tmp_path, metadata_mode="server", yaml_shared=True)
    calls = _counting_yaml(monkeypatch)
    beads_service.forget_board_mode()
    for _ in range(5):
        assert beads_service.board_board_mode(beads) == beads_service.BOARD_SERVER
    assert len(calls) == 1


def test_a_yaml_only_change_is_read_on_the_next_ask(tmp_path, monkeypatch):
    """``bd config set dolt.shared-server true`` writes the yaml alone and
    behind claunch's back: no invalidation runs. The stat key must catch it,
    or the gate keeps answering "not shared-server" and skips the drain."""
    beads = _board_both(tmp_path, metadata_mode="server", yaml_shared=None)
    calls = _counting_yaml(monkeypatch)
    beads_service.forget_board_mode()
    assert beads_service.board_board_mode(beads) == beads_service.BOARD_MODE_MISMATCH
    (beads / "config.yaml").write_text("dolt:\n    shared-server: true\n")
    assert beads_service.board_board_mode(beads) == beads_service.BOARD_SERVER
    assert len(calls) == 2


def test_a_same_size_rewrite_within_one_tick_is_still_seen(tmp_path):
    """The key's weakest case: same size, same mtime. Forced here by putting
    the old mtime back, which is what a coarse clock would do."""
    import os

    beads = _board_both(tmp_path, metadata_mode="server", yaml_shared=True)
    beads_service.forget_board_mode()
    assert beads_service.board_board_mode(beads) == beads_service.BOARD_SERVER
    config = beads / "config.yaml"
    st = os.stat(config)
    text = config.read_text()
    flipped = text.replace("shared-server: true", "shared-server: fals")
    assert len(flipped) == len(text)
    config.write_text(flipped)
    os.utime(config, ns=(st.st_atime_ns, st.st_mtime_ns))
    # Undetectable by the key -- the documented limit, kept honest here.
    assert beads_service.board_board_mode(beads) == beads_service.BOARD_SERVER
    # ...and closed by the one writer claunch owns, which drops the entry.
    beads_service.write_board_mode(beads, shared_server=False)
    assert beads_service.board_board_mode(beads) == beads_service.BOARD_EMBEDDED


def test_write_board_mode_is_answered_by_the_very_next_ask(tmp_path):
    beads = tmp_path / ".beads"
    beads.mkdir()
    beads_service.forget_board_mode()
    assert beads_service.board_board_mode(beads) == beads_service.BOARD_EMBEDDED
    beads_service.write_board_mode(beads, shared_server=True)
    assert beads_service.board_board_mode(beads) == beads_service.BOARD_SERVER
    beads_service.write_board_mode(beads, shared_server=False)
    assert beads_service.board_board_mode(beads) == beads_service.BOARD_EMBEDDED


def test_a_board_that_did_not_exist_is_read_once_its_files_appear(tmp_path):
    """Absence is part of the key: "no board" must not outlive ``bd init``."""
    beads = tmp_path / ".beads"
    beads_service.forget_board_mode()
    assert beads_service.board_board_mode(beads) == beads_service.BOARD_EMBEDDED
    beads.mkdir()
    (beads / "metadata.json").write_text(json.dumps({"dolt_mode": "server"}))
    (beads / "config.yaml").write_text("dolt:\n    shared-server: true\n")
    assert beads_service.board_board_mode(beads) == beads_service.BOARD_SERVER
