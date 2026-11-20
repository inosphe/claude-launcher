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

    dead = 2 ** 22 + 12345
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

def test_a_down_port_starts_the_server(shared):
    started = []

    def starter(from_dir):
        started.append(from_dir)
        return subprocess.CompletedProcess(["bd", "dolt", "start"], 0, "ok", "")

    lines = []
    rc = beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: False, starter=starter)
    assert rc == 0
    assert started == [shared], "a down port did not reach the starter"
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


def test_a_failed_start_reports_the_child_words(shared):
    def starter(from_dir):
        return subprocess.CompletedProcess(
            ["bd", "dolt", "start"], 1, "",
            'Error: operation "serve" not supported by the embedded-dolt backend')

    lines = []
    beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: False, starter=starter)
    joined = "\n".join(lines)
    assert "start failed (1)" in joined
    assert "embedded-dolt backend" in joined, (
        "the child's own refusal is not on the line — an operator cannot act "
        "on a supervisor that only says 'not answering'")


def test_a_start_that_hangs_is_recorded_not_fatal(shared):
    def starter(from_dir):
        raise subprocess.TimeoutExpired(["bd", "dolt", "start"], 1.0)

    lines = []
    rc = beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: False, starter=starter)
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
    rc = beads_service.supervise(
        shared, once=False, poll=0.01, out=lines.append,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=starter, board_probe=_probe(tmp_path, "embedded"))
    assert rc == beads_service.BOOTSTRAP_REQUIRED_EXIT
    assert rc != 0
    assert calls == [], (
        "the failure is already known from the board; calling the starter "
        "only adds 'bd said no' noise to the operator's log")


def test_the_bootstrap_branch_says_the_command_to_run(shared, tmp_path):
    # An operator reads one line at the end of a service log. "not answering"
    # would leave them probing 3308; the next action has to be in the line.
    lines = []
    beads_service.supervise(
        shared, once=False, poll=3600.0, out=lines.append,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=lambda d: None, board_probe=_probe(tmp_path, "embedded"))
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
    assert started == [shared], "a server-mode board must still reach 'bd'"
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
        port_probe=lambda: False, pid_alive=lambda: False, starter=starter)
    assert rc == 0
    assert started == [shared]


def test_a_lookup_that_failed_is_unknown_not_embedded(shared):
    # ``None`` from the probe is a read that failed. Collapsing it onto
    # "embedded" is the same defect one layer down: it would refuse a machine
    # whose board merely could not be read.
    started = []

    def starter(from_dir):
        started.append(from_dir)
        return subprocess.CompletedProcess(["bd", "dolt", "start"], 1, "", "x")

    lines = []
    rc = beads_service.supervise(
        shared, once=True, out=lines.append,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=starter, board_probe=lambda from_dir: None)
    assert rc == 0
    assert started == [shared]


def test_an_embedded_from_dir_among_server_boards_still_stops(shared, tmp_path):
    # The reviewer's case (A), pinned at the level it was wrong. A machine
    # with a server board registered somewhere is exactly the state the
    # migration reaches first, and an embedded ``from_dir`` still makes
    # ``bd dolt start`` refuse deterministically. Asking the machine-wide
    # question answered "server mode exists" and retried forever.
    calls = []

    def starter(from_dir):
        calls.append(from_dir)
        raise AssertionError("an embedded from_dir must not reach 'bd'")

    rc = beads_service.supervise(
        shared, once=False, poll=0.01, out=lambda ln: None,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=starter, board_probe=_probe(tmp_path, "embedded"))
    assert rc == beads_service.BOOTSTRAP_REQUIRED_EXIT
    assert calls == []


def test_a_server_from_dir_outside_the_registry_is_not_refused(shared, tmp_path):
    # The reviewer's case (B). ``bd`` runs with ``cwd=from_dir`` and would
    # have succeeded, so refusing here would block a start that works. The
    # probe answers the board ``bd`` resolves; the registry is not consulted.
    started = []

    def starter(from_dir):
        started.append(from_dir)
        return subprocess.CompletedProcess(["bd", "dolt", "start"], 0, "", "")

    rc = beads_service.supervise(
        shared, once=True, out=lambda ln: None,
        port_probe=lambda: False, pid_alive=lambda: False,
        starter=starter, board_probe=_probe(tmp_path, "server"))
    assert rc == 0
    assert started == [shared], (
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

def test_run_reaches_the_bootstrap_refusal_from_the_arguments(shared, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _board(repo, "embedded")
    monkeypatch.setattr(beads_service, "port_open", lambda: False)
    monkeypatch.setattr(beads_service, "shared_pid_alive", lambda: False)

    def no_bd(*a, **kw):
        raise AssertionError("an embedded board must not reach 'bd'")

    monkeypatch.setattr(beads_service, "start_server", no_bd)

    import argparse

    args = argparse.Namespace(from_dir=str(repo), poll=0.01, once=False)

    assert beads_service.run(args) == beads_service.BOOTSTRAP_REQUIRED_EXIT

