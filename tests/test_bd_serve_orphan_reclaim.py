"""A daemon that dies without its teardown leaves no ``bd serve`` behind
(claunch-i852j).

Two defects made one serve survive every boot sweep:

**One directory, two names, two serves.** The registry carries two boards on
one ``.beads`` (``claunch`` and the retired ``claunch-default`` on this machine). There is
one address file per directory, so the second ``start`` spawned its own serve
and overwrote the first one's record. The first serve then had no record
anywhere, and the boot reaper -- which only knows serves from their records --
could never find it (2026-11-24 17:08: five of six reaped, pid 2301616 left).
The alias now shares the serve its primary board started.

**A record is matched to its process before anything is signalled.** The
reaper's old test was "a group leader whose parent is not a live daemon"; a
pid the kernel handed to something else after the serve died passed it. The
process group, the kernel start time (``proc_start``), the command line and,
when it can be read, the working directory must all agree with the record. A
check that cannot be read refuses.

The end-to-end test runs a fake ``bd`` (a script answering the readiness route)
under a fake daemon process, SIGKILLs it, boots a second one, and counts the
first generation's serves by scanning ``/proc`` for the fake binary's path --
nothing on this machine but this test runs that path, and nothing here ever
reads or signals a real board's serve.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from claude_launcher import beads_db
from claude_launcher.daemon import bd_serve

POSIX = os.name != "nt" and Path("/proc/self/stat").exists()
posix_only = pytest.mark.skipif(not POSIX, reason="needs /proc and process groups")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
class FakeServe:
    """A ``Popen`` stand-in that prints an address and stays running."""

    def __init__(self, pid, url):
        self.pid = pid
        self.stdout = [f"bd serve: listening on {url}\n"]
        self.stderr = ""
        self._code = None

    def poll(self):
        return self._code

    def kill(self):
        self._code = -9

    def wait(self, timeout=None):
        return self._code


def _ref(tmp_path, board, tree="shared"):
    root = tmp_path / "trees" / tree
    beads = root / ".beads"
    beads.mkdir(parents=True, exist_ok=True)
    return beads_db.BoardRef(name=board, db=str(beads / "beads.db"), root=str(root))


def _manager(serves):
    """A manager whose spawns hand out ``serves`` in order; kills are recorded."""
    spawned, killed = [], []

    def spawn(argv, cwd, extra_env):
        spawned.append(argv)
        return serves[len(spawned) - 1]

    manager = bd_serve.ServeManager(
        spawn=spawn, dial=lambda url: True, binary="bd",
        kill_group=lambda pgid: (killed.append(pgid), True)[1])
    return manager, spawned, killed


@pytest.fixture(autouse=True)
def _no_settings_writes(monkeypatch):
    """The ``beads.bd_serve.<board>`` setting is not what these tests measure."""
    cleared = []
    monkeypatch.setattr(beads_db, "clear_bd_serve",
                        lambda board: (cleared.append(board), True)[1])
    monkeypatch.setattr(bd_serve, "_bd_version", lambda binary: "1.3.4")
    # A FakeServe leads no process group. On POSIX ``os.getpgid`` of its
    # made-up pid fails and reads 0; on Windows ``_pgid_of`` answers the pid
    # itself, and the stop would count a second group kill that no real
    # serve -- already gone after the record's group kill -- would get.
    real_pgid_of = bd_serve._pgid_of
    monkeypatch.setattr(bd_serve, "_pgid_of",
                        lambda proc: 0 if isinstance(proc, FakeServe) else real_pgid_of(proc))
    return cleared


def _dir_link(target: Path, link: Path) -> None:
    """A link to directory ``target``: a symlink, or on Windows without the
    symlink privilege (WinError 1314) a junction, which needs none."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError as exc:
        if os.name != "nt":
            pytest.skip(f"cannot create a symlink on this host: {exc}")
    import _winapi
    _winapi.CreateJunction(str(target), str(link))


# --------------------------------------------------------------------------- #
# aliases share one serve
# --------------------------------------------------------------------------- #
def test_an_alias_on_the_same_directory_shares_the_serve_instead_of_spawning(tmp_path):
    manager, spawned, _killed = _manager(
        [FakeServe(4321, "http://127.0.0.1:45001"), FakeServe(4322, "http://127.0.0.1:45002")])
    first = manager.start("claunch", _ref(tmp_path, "claunch"))
    second = manager.start("claunch-default", _ref(tmp_path, "claunch-default"))

    assert len(spawned) == 1, "the alias spawned a second serve on the same store"
    assert second.state == "running"
    assert second.url == first.url and second.pid == first.pid
    assert "shares board claunch" in second.detail
    # The one record still names the serve that holds it.
    record = json.loads((tmp_path / "trees/shared/.beads" / bd_serve.ADDR_FILE).read_text())
    assert record["board"] == "claunch" and record["pid"] == 4321


def test_the_alias_is_judged_by_resolved_path_not_by_spelling(tmp_path):
    manager, spawned, _killed = _manager(
        [FakeServe(4321, "http://127.0.0.1:45001"), FakeServe(4322, "http://127.0.0.1:45002")])
    manager.start("claunch", _ref(tmp_path, "claunch"))
    _dir_link(tmp_path / "trees", tmp_path / "link")
    beads = tmp_path / "link" / "shared" / ".beads"
    alias = beads_db.BoardRef(name="claunch-default", db=str(beads / "beads.db"),
                              root=str(beads.parent))
    manager.start("claunch-default", alias)
    assert len(spawned) == 1


def test_a_different_directory_still_gets_its_own_serve(tmp_path):
    manager, spawned, _killed = _manager(
        [FakeServe(4321, "http://127.0.0.1:45001"), FakeServe(4322, "http://127.0.0.1:45002")])
    manager.start("claunch", _ref(tmp_path, "claunch", tree="a"))
    other = manager.start("gds6", _ref(tmp_path, "gds6", tree="b"))
    assert len(spawned) == 2 and other.pid == 4322


def test_an_old_record_naming_the_alias_is_not_adopted(tmp_path):
    """Only a child THIS manager spawned is shared; a previous daemon's record
    in the same directory is the reaper's business, never kept alive."""
    ref = _ref(tmp_path, "claunch-default")
    bd_serve.write_record(Path(ref.db).parent, {
        "url": "http://127.0.0.1:45999", "pid": 999999, "pgid": 999999,
        "board": "claunch", "started_at": "2026-11-24T07:16:56Z", "bd_version": "1.3.4"})
    manager, spawned, _killed = _manager([FakeServe(4321, "http://127.0.0.1:45001")])
    state = manager.start("claunch-default", ref)
    assert len(spawned) == 1 and state.pid == 4321


def test_an_alias_shares_a_serve_this_boot_adopted(tmp_path):
    """The primary's serve was ADOPTED (a record that dialled), not spawned:
    the alias must share it too, not spawn a second serve and overwrite the
    adopted one's record (review of 3a5c2414a: adopted 424242, alias 9001)."""
    ref = _ref(tmp_path, "claunch")
    beads = Path(ref.db).parent
    bd_serve.write_record(beads, {
        "url": "http://127.0.0.1:45555", "pid": 424242, "pgid": 424242,
        "board": "claunch", "started_at": "2026-11-24T07:16:56Z", "bd_version": "1.3.4"})
    manager, spawned, _killed = _manager([FakeServe(9001, "http://127.0.0.1:45001")])
    adopted = manager.start("claunch", ref)
    alias = manager.start("claunch-default", _ref(tmp_path, "claunch-default"))

    assert adopted.pid == 424242 and "adopted" in adopted.detail
    assert spawned == [], "the alias spawned a second serve beside an adopted one"
    assert alias.pid == 424242 and alias.url == "http://127.0.0.1:45555"
    record = json.loads((beads / bd_serve.ADDR_FILE).read_text())
    assert (record["board"], record["pid"]) == ("claunch", 424242)


def test_a_serve_that_stopped_answering_is_not_shared(tmp_path):
    answering = {"on": True}
    spawned, killed = [], []
    serves = [FakeServe(4321, "http://127.0.0.1:45001"), FakeServe(4322, "http://127.0.0.1:45002")]

    def spawn(argv, cwd, extra_env):
        spawned.append(argv)
        return serves[len(spawned) - 1]

    manager = bd_serve.ServeManager(
        spawn=spawn, binary="bd",
        dial=lambda url: answering["on"] or url.endswith(":45002"),
        kill_group=lambda pgid: (killed.append(pgid), True)[1])
    manager.start("claunch", _ref(tmp_path, "claunch"))
    answering["on"] = False
    alias = manager.start("claunch-default", _ref(tmp_path, "claunch-default"))
    assert len(spawned) == 2 and alias.pid == 4322
    assert "shares" not in alias.detail


def test_stopping_the_alias_leaves_the_shared_serve_running(tmp_path, _no_settings_writes):
    manager, _spawned, killed = _manager([FakeServe(4321, "http://127.0.0.1:45001")])
    manager.start("claunch", _ref(tmp_path, "claunch"))
    manager.start("claunch-default", _ref(tmp_path, "claunch-default"))

    state = manager.stop("claunch-default")

    assert killed == []
    assert state.state == "stopped"
    assert manager.state("claunch").state == "running"
    assert (tmp_path / "trees/shared/.beads" / bd_serve.ADDR_FILE).exists()
    assert "claunch-default" in _no_settings_writes


def test_stop_all_kills_a_shared_serve_once_and_settles_both_names(tmp_path):
    for order in (("claunch", "claunch-default"), ("claunch-default", "claunch")):
        manager, _spawned, killed = _manager([FakeServe(4321, "http://127.0.0.1:45001")])
        manager.start(order[0], _ref(tmp_path, order[0]))
        manager.start(order[1], _ref(tmp_path, order[1]))

        manager.stop_all()

        # once: the alias owns no process (the fake's pgid reads as 0 here)
        assert len(killed) == 1, (order, killed)
        assert manager.state("claunch").state == "stopped"
        assert manager.state("claunch-default").state == "stopped"
        assert not (tmp_path / "trees/shared/.beads" / bd_serve.ADDR_FILE).exists()


def test_stopping_the_primary_tells_the_alias_its_serve_is_gone(tmp_path):
    manager, _spawned, killed = _manager([FakeServe(4321, "http://127.0.0.1:45001")])
    manager.start("claunch", _ref(tmp_path, "claunch"))
    manager.start("claunch-default", _ref(tmp_path, "claunch-default"))

    manager.stop("claunch")

    assert len(killed) == 1
    assert manager.state("claunch-default").state == "stopped"
    # A later stop of the alias has nothing left to kill.
    manager.stop("claunch-default")
    assert len(killed) == 1


# --------------------------------------------------------------------------- #
# the record is matched to its process
# --------------------------------------------------------------------------- #
def _fake_bd(tmp_path) -> Path:
    """A ``bd`` script: ``version`` prints one, ``serve`` answers readiness.

    ``serve`` also starts a child in its own group, the way ``bd serve`` starts
    ``bd db-proxy-child``, so a reap that kills only the leader shows up.
    """
    path = tmp_path / "bin" / "bd"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent("""\
        import http.server, subprocess, sys, time
        if sys.argv[1:2] == ["version"]:
            print("bd version 1.3.4"); sys.exit(0)
        if sys.argv[1:2] != ["serve"]:
            sys.exit(2)
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)",
                          sys.argv[0], "db-proxy-child"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.end_headers(); self.wfile.write(b"[]")
            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        print(f"bd serve: listening on http://127.0.0.1:{srv.server_port}", flush=True)
        srv.serve_forever()
        """))
    path.chmod(0o755)
    return path


def _spawn_fake_serve(binary: Path, cwd: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [str(binary), "serve", "--addr", "127.0.0.1:0"], cwd=str(cwd),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, start_new_session=True)


@pytest.fixture
def live_serve(tmp_path):
    """A running fake serve and the record that names it."""
    binary = _fake_bd(tmp_path)
    workspace = tmp_path / "ws"
    (workspace / ".beads").mkdir(parents=True)
    proc = _spawn_fake_serve(binary, workspace)
    try:
        # Everything after the spawn sits inside the try: a setup that raises
        # (an attribute the module under test lacks) must still kill the group.
        proc.stdout.readline()
        record = {
            "url": "http://127.0.0.1:1", "pid": proc.pid, "pgid": os.getpgid(proc.pid),
            "board": "alpha", "started_at": bd_serve._utc_now(), "bd_version": "1.3.4",
            "proc_start": bd_serve._proc_start(proc.pid),
        }
        yield record, workspace / ".beads", binary
    finally:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)


@posix_only
def test_the_start_time_read_from_stat_agrees_with_ps(live_serve):
    """``_proc_start`` pinned against an independent clock: ``ps``'s own
    start time for the same pid. A wrong /proc field index (18, 20) gives a
    number that is not seconds-since-boot of this process and misses by far
    more than the two seconds allowed here."""
    record, _beads, _binary = live_serve
    out = subprocess.run(["ps", "-o", "lstart=", "-p", str(record["pid"])],
                         capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"})
    if out.returncode != 0 or not out.stdout.strip():
        pytest.skip("ps cannot report lstart here")
    began_ps = time.mktime(time.strptime(out.stdout.strip(), "%a %b %d %H:%M:%S %Y"))
    began_stat = bd_serve._boot_time() + bd_serve._proc_start(record["pid"]) / os.sysconf("SC_CLK_TCK")
    assert abs(began_stat - began_ps) <= 2.0, (began_stat, began_ps)


@posix_only
def test_the_recorded_serve_passes_every_check(live_serve):
    record, beads, binary = live_serve
    assert bd_serve._not_the_recorded_serve(record, beads, str(binary)) == ""


@posix_only
def test_a_reused_pid_is_refused_by_its_start_time(live_serve):
    record, beads, binary = live_serve
    record["proc_start"] = record["proc_start"] - 1
    assert "pid reused" in bd_serve._not_the_recorded_serve(record, beads, str(binary))


@posix_only
def test_a_legacy_record_older_than_the_process_is_refused(live_serve):
    """No ``proc_start``: a process that started after the record was written
    is not the serve the record describes."""
    record, beads, binary = live_serve
    del record["proc_start"]
    assert bd_serve._not_the_recorded_serve(record, beads, str(binary)) == ""
    record["started_at"] = "2020-01-01T00:00:00Z"
    assert "pid reused" in bd_serve._not_the_recorded_serve(record, beads, str(binary))


@posix_only
def test_another_program_on_the_pid_is_refused(live_serve):
    record, beads, _binary = live_serve
    assert "not `bd-other serve`" in bd_serve._not_the_recorded_serve(
        record, beads, "/usr/bin/bd-other")


@posix_only
def test_a_readable_cwd_in_another_workspace_is_refused(live_serve, tmp_path):
    record, _beads, binary = live_serve
    elsewhere = tmp_path / "elsewhere" / ".beads"
    elsewhere.mkdir(parents=True)
    assert "not the board's workspace" in bd_serve._not_the_recorded_serve(
        record, elsewhere, str(binary))


@posix_only
def test_an_unreadable_cwd_falls_back_to_the_other_checks(live_serve, monkeypatch, tmp_path):
    """Measured: a sandboxed session gets EACCES on another tree's cwd while
    stat and cmdline read fine. Refusing on that would stop today's reap."""
    record, _beads, binary = live_serve
    monkeypatch.setattr(bd_serve, "_proc_cwd", lambda pid: None)
    elsewhere = tmp_path / "elsewhere" / ".beads"
    elsewhere.mkdir(parents=True)
    assert bd_serve._not_the_recorded_serve(record, elsewhere, str(binary)) == ""


@posix_only
@pytest.mark.parametrize("which", ["_proc_stat", "_proc_cmdline"])
def test_an_unreadable_stat_or_cmdline_refuses(live_serve, monkeypatch, which):
    record, beads, binary = live_serve
    monkeypatch.setattr(bd_serve, which, lambda pid: None)
    assert "cannot be read" in bd_serve._not_the_recorded_serve(record, beads, str(binary))


def _reap_one(monkeypatch, tmp_path, record, beads):
    bd_serve.write_record(beads, record)
    monkeypatch.setattr(bd_serve, "_is_orphan_leader", lambda pid, pgid: True)
    monkeypatch.setattr(bd_serve.beads_db, "listing", lambda root=None: [
        {"board": record["board"], "db": str(beads / "beads.db"), "root": str(beads.parent)}])
    killed = []
    reaped = bd_serve.reap_orphans(
        kill_group=lambda pgid: (killed.append(pgid), True)[1], binary="bd")
    return reaped, killed


@pytest.mark.parametrize("which", ["_proc_stat", "_proc_cmdline", "_boot_time"])
def test_a_check_that_raises_is_not_a_kill(monkeypatch, tmp_path, which):
    """An exception inside the identity check is caught -- and answers NO."""
    beads = tmp_path / "ws" / ".beads"
    beads.mkdir(parents=True)

    def boom(*_a):
        raise RuntimeError("cannot tell")

    monkeypatch.setattr(bd_serve, which, boom)
    record = {"url": "http://127.0.0.1:1", "pid": 5555, "pgid": 5555, "board": "alpha",
              "started_at": "2026-11-24T00:00:00Z", "bd_version": "1.3.4"}
    reaped, killed = _reap_one(monkeypatch, tmp_path, record, beads)
    assert (reaped, killed) == ([], [])
    assert (beads / bd_serve.ADDR_FILE).exists()


def test_a_record_for_a_board_not_registered_there_is_refused(monkeypatch, tmp_path):
    beads = tmp_path / "ws" / ".beads"
    beads.mkdir(parents=True)
    bd_serve.write_record(beads, {
        "url": "http://127.0.0.1:1", "pid": 5555, "pgid": 5555, "board": "copied",
        "started_at": "2026-11-24T00:00:00Z", "bd_version": "1.3.4"})
    monkeypatch.setattr(bd_serve, "_is_orphan_leader", lambda pid, pgid: True)
    monkeypatch.setattr(bd_serve, "_not_the_recorded_serve", lambda *a: "")
    monkeypatch.setattr(bd_serve.beads_db, "listing", lambda root=None: [
        {"board": "alpha", "db": str(beads / "beads.db"), "root": str(beads.parent)}])
    killed = []
    assert bd_serve.reap_orphans(kill_group=lambda p: (killed.append(p), True)[1]) == []
    assert killed == []


def test_the_reaper_reads_an_aliased_directory_once_under_either_name(monkeypatch, tmp_path):
    beads = tmp_path / "ws" / ".beads"
    beads.mkdir(parents=True)
    bd_serve.write_record(beads, {
        "url": "http://127.0.0.1:1", "pid": 5555, "pgid": 5555, "board": "claunch-default",
        "started_at": "2026-11-24T00:00:00Z", "bd_version": "1.3.4"})
    monkeypatch.setattr(bd_serve, "_is_orphan_leader", lambda pid, pgid: True)
    monkeypatch.setattr(bd_serve, "_not_the_recorded_serve", lambda *a: "")
    monkeypatch.setattr(bd_serve.beads_db, "listing", lambda root=None: [
        {"board": "claunch-default", "db": str(beads / "beads.db"), "root": str(beads.parent)},
        {"board": "claunch", "db": str(beads / "beads.db"), "root": str(beads.parent)}])
    killed = []
    reaped = bd_serve.reap_orphans(kill_group=lambda p: (killed.append(p), True)[1])
    assert killed == [5555]
    assert [r["board"] for r in reaped] == ["claunch-default"]


def test_a_record_under_the_retired_alias_is_reaped_after_its_row_is_gone(
    monkeypatch, tmp_path
):
    """The transition (claunch-58gv7): an older daemon wrote this directory's
    record under ``claunch-default`` and was SIGKILLed; the next boot no
    longer lists that name. The record is still this directory's serve, so it
    is reaped -- refusing it as another board's would leave the one serve the
    next ``start("claunch")`` cannot adopt, a second serve on one ``.beads``.
    The identity checks still decide; only the name test is widened."""
    beads = tmp_path / "ws" / ".beads"
    beads.mkdir(parents=True)
    bd_serve.write_record(beads, {
        "url": "http://127.0.0.1:1", "pid": 5555, "pgid": 5555,
        "board": beads_db.RETIRED_DEFAULT_BOARD,
        "started_at": "2026-11-24T00:00:00Z", "bd_version": "1.3.4"})
    monkeypatch.setattr(bd_serve, "_is_orphan_leader", lambda pid, pgid: True)
    monkeypatch.setattr(bd_serve, "_not_the_recorded_serve", lambda *a: "")
    monkeypatch.setattr(bd_serve.beads_db, "listing", lambda root=None: [
        {"board": "claunch", "db": str(beads / "beads.db"), "root": str(beads.parent)}])
    killed = []
    reaped = bd_serve.reap_orphans(kill_group=lambda p: (killed.append(p), True)[1])
    assert killed == [5555]
    assert [r["board"] for r in reaped] == [beads_db.RETIRED_DEFAULT_BOARD]
    assert not (beads / bd_serve.ADDR_FILE).exists()


# --------------------------------------------------------------------------- #
# end to end: SIGKILL a daemon, boot the next one, count what is left
# --------------------------------------------------------------------------- #
#: Run as ``python <this> <rows.json> <bd> claude_launcher.daemon.trial``. The
#: last argument puts ``claude_launcher.daemon`` on the command line, which is
#: what ``_is_a_daemon`` reads: while this process lives its serves are a live
#: daemon's, and once it is SIGKILLed they are orphans.
FAKE_DAEMON = textwrap.dedent("""\
    import json, signal, sys, time
    from claude_launcher import beads_db
    from claude_launcher.daemon import bd_serve
    rows = json.load(open(sys.argv[1]))
    beads_db.listing = lambda root=None: rows
    beads_db.bd_serve_all = lambda doc=None: {}
    beads_db.set_bd_serve = lambda name, url: url
    beads_db.clear_bd_serve = lambda name: True
    bd_serve.servable = lambda beads_dir: True
    manager = bd_serve.ServeManager(binary=sys.argv[2])
    def stop(*_a):
        manager.stop_all(); sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    bd_serve.bootstrap(manager)
    print(json.dumps({b: s.pid for b, s in manager.states().items()}), flush=True)
    while True:
        time.sleep(1)
    """)


def _processes_running(binary: Path) -> list:
    """Every live serve (and proxy child) of ``binary`` on this machine.

    Matched as ``<binary> serve`` / ``<binary> db-proxy-child`` -- the trial
    daemon names the binary on its own command line too, and is not a serve.
    """
    found = []
    name = str(binary).encode()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        with contextlib.suppress(OSError):
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            if any(a == name and argv[i + 1:i + 2] in ([b"serve"], [b"db-proxy-child"])
                   for i, a in enumerate(argv)):
                state = (entry / "stat").read_text().rsplit(")", 1)[1].split()[0]
                if state != "Z":
                    found.append(int(entry.name))
    return found


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


def _boot(tmp_path, rows_path, binary) -> tuple:
    script = tmp_path / "fake_daemon.py"
    script.write_text(FAKE_DAEMON)
    proc = subprocess.Popen(
        [sys.executable, str(script), str(rows_path), str(binary),
         "claude_launcher.daemon.trial"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
        env=dict(os.environ))
    line = proc.stdout.readline()
    assert line, "the trial daemon exited before it served anything"
    return proc, json.loads(line)


@posix_only
def test_a_sigkilled_daemon_leaves_no_serve_after_the_next_boot(tmp_path):
    binary = _fake_bd(tmp_path)
    shared = tmp_path / "trees" / "claunch" / ".beads"
    other = tmp_path / "trees" / "gds6" / ".beads"
    for d in (shared, other):
        d.mkdir(parents=True)
    rows = [  # two names on one directory, as this machine's registry has
        {"board": "claunch-default", "db": str(shared / "beads.db"), "root": str(shared.parent)},
        {"board": "claunch", "db": str(shared / "beads.db"), "root": str(shared.parent)},
        {"board": "gds6", "db": str(other / "beads.db"), "root": str(other.parent)},
    ]
    rows_path = tmp_path / "rows.json"
    rows_path.write_text(json.dumps(rows))

    first, first_pids = _boot(tmp_path, rows_path, binary)
    second = None
    try:
        first_gen = set(_processes_running(binary))
        # one serve per DIRECTORY (two leaders), each with its proxy child
        assert len({first_pids["claunch"], first_pids["claunch-default"]}) == 1, first_pids
        assert len(first_gen) == 4, sorted(first_gen)

        first.send_signal(signal.SIGKILL)
        first.wait(timeout=10)
        time.sleep(0.3)
        assert all(_alive(p) for p in first_gen), "SIGKILL took the serves with it"

        second, second_pids = _boot(tmp_path, rows_path, binary)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and any(_alive(p) for p in first_gen):
            time.sleep(0.1)
        left = sorted(p for p in first_gen if _alive(p))
        assert left == [], f"the previous generation's serves survived the boot: {left}"
        assert set(second_pids.values()).isdisjoint(first_gen)
        assert all(_alive(p) for p in second_pids.values())
    finally:
        for proc in (second, first):
            if proc is not None and proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=20)
        # Nothing this test started may outlive it.
        for pid in _processes_running(binary):
            with contextlib.suppress(OSError):
                os.killpg(os.getpgid(pid), signal.SIGKILL)
    assert _processes_running(binary) == []
