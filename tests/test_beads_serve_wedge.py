"""A stuck ``bd serve`` is remembered, read around, and restarted (claunch-5709m).

The defect: a board's serve that accepted connections and never answered made
every ``/api/beads/<id>`` take the serve read limit twice in a row (the detail
pane reads an issue's parent edges, then its children edges, one after the
other) and answer an EMPTY family, held for ``DEPS_TTL``. Nothing remembered
that the serve was stuck, so the next request paid it again.

The first half drives the real :class:`LocalBackend` against a socket that
accepts into its backlog and never replies -- the state the live board showed
(``ss -ltn`` Recv-Q 720). The second half drives :class:`ServeManager` with a
fake spawn and a fake SIGQUIT: no process is signalled or killed.
"""
import asyncio
import json
import os
import signal
import socket
import time
from pathlib import Path

import pytest

from claude_launcher import beads_db, cli_beads
from claude_launcher.daemon import bd_serve
from claude_launcher.daemon import beads as beads_mod

from test_beads_bd_serve import FakeServe, _manager, _ref, _write

LIMIT = 0.3


class _Hang:
    """Listens and never accepts: connect() succeeds into the backlog, and a
    read waits for an answer that never comes."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"

    def close(self):
        self.sock.close()


@pytest.fixture
def hang():
    srv = _Hang()
    yield srv
    srv.close()


@pytest.fixture(autouse=True)
def short_limit(monkeypatch):
    monkeypatch.setattr(beads_mod, "SERVE_LONG_WAIT", LIMIT)


def _board(tmp_path, monkeypatch, url):
    """A Board on its real LocalBackend; ``br`` answers a one-child family."""
    board = beads_mod.Board(None, root_for=lambda cwd: tmp_path,
                            bd_serve_for=lambda name: url)
    asked = []

    async def fake_br(root, args, **kw):
        asked.append(args)
        if args[:2] == ["dep", "list"] and "--direction" in args:
            if args[args.index("--direction") + 1] == "up":
                return [{"issue_id": "kid-1", "depends_on_id": args[2],
                         "type": "parent-child"}]
        return []

    monkeypatch.setattr(board, "br", fake_br)
    return board, asked


def test_a_stuck_serve_costs_one_wait_and_the_family_still_comes_back(
        tmp_path, monkeypatch, hang):
    """First request: the limit once (not twice), and the family read through
    br instead of the empty one. Second request: no wait at all."""
    board, asked = _board(tmp_path, monkeypatch, hang.url)

    t0 = time.monotonic()
    first = asyncio.run(board.family(tmp_path, "p-1"))
    first_took = time.monotonic() - t0

    assert [c["id"] for c in first["children"]] == ["kid-1"], first
    assert LIMIT * 0.8 <= first_took < LIMIT * 1.8, first_took

    asked.clear()
    t0 = time.monotonic()
    second = asyncio.run(board.family(tmp_path, "p-2"))
    second_took = time.monotonic() - t0

    assert second_took < 0.1, second_took
    assert asked, "the second request reads through br"
    assert not board.backend_for(tmp_path).serves(tmp_path)


def test_the_parent_read_that_times_out_is_answered_by_br_not_an_empty_list(
        tmp_path, monkeypatch, hang):
    """``family`` reads the parent direction first, and that is the read that
    meets the stuck serve. Its answer must come from ``br`` (here: ``c-1``
    has the parent ``p-0``), not be the empty list a failed read used to
    become -- the previous test's ``br`` gave nothing for that direction and
    so could not tell the two apart."""
    board = beads_mod.Board(None, root_for=lambda cwd: tmp_path,
                            bd_serve_for=lambda name: hang.url)

    async def fake_br(root, args, **kw):
        if args[:2] == ["dep", "list"] and "--direction" in args:
            direction = args[args.index("--direction") + 1]
            if direction == "down" and args[2] == "c-1":
                return [{"issue_id": "c-1", "depends_on_id": "p-0",
                         "type": "parent-child"}]
        return []

    monkeypatch.setattr(board, "br", fake_br)
    family = asyncio.run(board.family(tmp_path, "c-1"))
    assert [a["id"] for a in family["ancestors"]] == ["p-0"], family


def test_the_stuck_mark_is_reported_once_with_the_serve_url(
        tmp_path, monkeypatch, hang):
    board, _ = _board(tmp_path, monkeypatch, hang.url)
    seen = []
    board.backend_for(tmp_path).on_serve_wedged = lambda root, url: seen.append(url)
    asyncio.run(board.family(tmp_path, "p-1"))
    asyncio.run(board.family(tmp_path, "p-2"))
    assert seen == [hang.url]


def test_a_stuck_bulk_edge_read_falls_back_to_br_and_pays_one_wait(
        tmp_path, monkeypatch, hang):
    board, asked = _board(tmp_path, monkeypatch, hang.url)
    rows = [{"id": f"x-{i}", "dependency_count": 1} for i in range(250)]
    t0 = time.monotonic()
    asyncio.run(board.edges(tmp_path, rows))
    took = time.monotonic() - t0
    # three chunks of 100: only the first waits, the rest fail at once
    assert took < LIMIT * 2.5, took
    assert any(a[:2] == ["dep", "list"] for a in asked)


def test_the_mark_ends_with_its_ttl_and_with_a_new_serve_address():
    now = [0.0]
    backend = beads_mod.LocalBackend(clock=lambda: now[0])
    urls = {"u": "http://127.0.0.1:41000"}
    backend.serve_url_for = lambda root: urls["u"]
    root = Path("/x")
    backend._mark_wedged(root, urls["u"])
    assert not backend.serves(root)
    # a restarted serve listens on a new port: trusted at once
    urls["u"] = "http://127.0.0.1:41001"
    assert backend.serves(root)
    urls["u"] = "http://127.0.0.1:41000"
    assert not backend.serves(root)
    # and the mark runs out
    now[0] += beads_mod.SERVE_WEDGE_TTL + 1
    assert backend.serves(root)


def test_a_failing_hook_does_not_fail_the_read():
    backend = beads_mod.LocalBackend()
    backend.serve_url_for = lambda root: "http://127.0.0.1:41000"

    def boom(root, url):
        raise RuntimeError("nope")

    backend.on_serve_wedged = boom
    backend._mark_wedged(Path("/x"), "http://127.0.0.1:41000")
    assert not backend.serves(Path("/x"))


# --------------------------------------------------------------------------- #
# the daemon's recovery: dump, then restart
# --------------------------------------------------------------------------- #
def _running(tmp_path, *, send_quit, spawned_serve, clock=None, snapshot=None):
    """A manager that adopted board ``alpha``'s serve (pid 999) and will
    spawn ``spawned_serve`` on a restart."""
    ref = _ref(tmp_path)
    beads = Path(ref.db).parent
    _write(beads, pid=999, pgid=999, url="http://127.0.0.1:45200")
    spawned, killed = [], []

    def spawn(argv, cwd, env):
        spawned.append(argv)
        return spawned_serve() if callable(spawned_serve) else spawned_serve

    kwargs = dict(spawn=spawn, dial=lambda u: True, binary="bd",
                  kill_group=lambda pgid: (killed.append(pgid), True)[1],
                  send_quit=send_quit, sleep=lambda s: None,
                  # pid 999 is fake: its /proc entry, if any, is someone
                  # else's process (claunch-qc7oq's snapshot reads /proc).
                  snapshot=snapshot or (lambda pid, pgid: ""),
                  # pid 999 is fake: the adopt step's process check
                  # (claunch-szrmi) would refuse it.
                  identity=lambda record, beads_dir: "")
    if clock is not None:
        kwargs["clock"] = clock
    manager = bd_serve.ServeManager(**kwargs)
    state = manager.start("alpha", ref)
    assert state.state == "running" and state.pid == 999, state
    return manager, ref, beads, spawned, killed


def _quit_writing(beads, text="SIGQUIT: quit\ngoroutine 1 [running]:\nmain.accept()\n"):
    sent = []

    def send_quit(pid):
        sent.append(pid)
        with open(bd_serve.log_path(beads), "a", encoding="utf-8") as fh:
            fh.write(text)
        return True

    return send_quit, sent


def test_recovery_keeps_the_thread_dump_then_restarts(tmp_path, monkeypatch):
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45300\n"])
    beads = Path(_ref(tmp_path).db).parent
    quit_fn, sent = _quit_writing(beads)
    manager, ref, beads, spawned, killed = _running(
        tmp_path, send_quit=quit_fn, spawned_serve=fresh)

    outcome = manager.recover_wedged("alpha", ref, "http://127.0.0.1:45200")

    assert outcome == "restarted"
    assert sent == [999]
    dumps = sorted(beads.glob(bd_serve.WEDGE_DUMP_PREFIX + "*.txt"))
    assert len(dumps) == 1
    assert "goroutine 1 [running]" in dumps[0].read_text()
    assert spawned, "a new serve was started"
    assert manager.state("alpha").url == "http://127.0.0.1:45300"
    assert killed == [999], "the old group was cleared by the restart"


def test_a_serve_that_exits_on_sigquit_is_restarted_like_any_stopped_one(
        tmp_path, monkeypatch):
    """Go writes the stacks and exits on SIGQUIT: the restart then finds a
    dead process and a group that is already gone."""
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45301\n"])
    beads = Path(_ref(tmp_path).db).parent
    quit_fn, _ = _quit_writing(beads)
    manager, ref, beads, spawned, _ = _running(
        tmp_path, send_quit=quit_fn, spawned_serve=fresh)
    manager._killpg = lambda pgid: True          # the group is already gone
    assert manager.recover_wedged("alpha", ref, "") == "restarted"
    assert manager.state("alpha").state == "running"


def test_the_dump_waits_for_the_log_to_stop_growing(tmp_path, monkeypatch):
    """Go writes the stacks in several chunks; the file must hold all of
    them, not the first one that mentions a goroutine."""
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45303\n"])
    beads = Path(_ref(tmp_path).db).parent
    log_file = bd_serve.log_path(beads)
    chunks = ["goroutine 1 [running]:\nmain.accept()\n",
              "goroutine 2 [select]:\nmain.serve()\n",
              "goroutine 3 [IO wait]:\nnet.read()\n"]
    sent = []

    def send_quit(pid):
        sent.append(pid)
        with open(log_file, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(chunks[0])
        return True

    pending = list(chunks[1:])
    ticks = [0.0]

    def sleep(_s):
        ticks[0] += 0.1
        if pending:
            with open(log_file, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(pending.pop(0))

    manager, ref, beads, _, _ = _running(
        tmp_path, send_quit=send_quit, spawned_serve=fresh,
        clock=lambda: ticks[0])
    manager._sleep = sleep
    assert manager.recover_wedged("alpha", ref, "") == "restarted"
    dump = sorted(beads.glob(bd_serve.WEDGE_DUMP_PREFIX + "*.txt"))[0].read_text()
    for chunk in chunks:
        assert chunk in dump, dump


def test_a_log_with_crlf_reaches_the_dump_with_one_line_ending(tmp_path, monkeypatch):
    """The dump is a copy of the serve's log, not a rewrite of it.

    claunch-67um8: the log's text was read as bytes and decoded, so it already
    carried ``\\r\\n``; ``write_text`` then translated each ``\\n`` again on a
    platform whose text mode does that, and the dump held ``\\r\\r\\n``. Only a
    log written the way a Windows child writes it shows this, so the log here
    holds real CRLF bytes.
    """
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45305\n"])
    beads = Path(_ref(tmp_path).db).parent
    log_file = bd_serve.log_path(beads)
    stacks = b"goroutine 1 [running]:\r\nmain.accept()\r\n"

    def send_quit(pid):
        with open(log_file, "ab") as fh:
            fh.write(stacks)
        return True

    manager, ref, beads, _, _ = _running(
        tmp_path, send_quit=send_quit, spawned_serve=fresh)
    manager._sleep = lambda _s: None
    assert manager.recover_wedged("alpha", ref, "") == "restarted"
    dump = sorted(beads.glob(bd_serve.WEDGE_DUMP_PREFIX + "*.txt"))[0]
    raw = dump.read_bytes()
    assert b"\r\r\n" not in raw, raw
    assert b"goroutine 1 [running]:\r\nmain.accept()\r\n" in raw, raw


def test_a_failed_signal_still_restarts_without_a_dump(tmp_path, monkeypatch):
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45302\n"])
    manager, ref, beads, _, _ = _running(
        tmp_path, send_quit=lambda pid: False, spawned_serve=fresh)
    assert manager.recover_wedged("alpha", ref, "") == "restarted"
    assert not list(beads.glob(bd_serve.WEDGE_DUMP_PREFIX + "*.txt"))


def test_restarts_of_one_board_are_spaced_apart(tmp_path, monkeypatch):
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    now = [1000.0]
    def fresh():
        return FakeServe(lines=["bd serve: listening on http://127.0.0.1:45303\n"])

    manager, ref, _, spawned, _ = _running(
        tmp_path, send_quit=lambda pid: False, spawned_serve=fresh,
        clock=lambda: now[0])
    assert manager.recover_wedged("alpha", ref, "") == "restarted"
    n = len(spawned)
    assert manager.recover_wedged("alpha", ref, "") == "too-soon"
    assert len(spawned) == n
    now[0] += bd_serve.WEDGE_RESTART_MIN_INTERVAL + 1
    assert manager.recover_wedged("alpha", ref, "") == "restarted"


def test_a_report_about_an_address_that_is_no_longer_current_is_stale(
        tmp_path, monkeypatch):
    fresh = FakeServe(lines=[])
    manager, ref, _, spawned, _ = _running(
        tmp_path, send_quit=lambda pid: False, spawned_serve=fresh)
    out = manager.recover_wedged("alpha", ref, "http://127.0.0.1:41999")
    assert out == "stale"
    assert not spawned


def test_a_board_this_manager_does_not_serve_is_left_alone(tmp_path):
    manager, _ = _manager(tmp_path, serve=None)
    assert manager.recover_wedged("alpha", _ref(tmp_path), "") == "stale"


def test_dumps_are_pruned_to_the_newest_few(tmp_path, monkeypatch):
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45304\n"])
    beads = Path(_ref(tmp_path).db).parent
    for i in range(bd_serve.WEDGE_DUMP_KEEP + 3):
        (beads / f"{bd_serve.WEDGE_DUMP_PREFIX}2020010{i}T000000Z.txt").write_text("old")
    quit_fn, _ = _quit_writing(beads)
    manager, ref, beads, _, _ = _running(
        tmp_path, send_quit=quit_fn, spawned_serve=fresh)
    manager.recover_wedged("alpha", ref, "")
    kept = sorted(beads.glob(bd_serve.WEDGE_DUMP_PREFIX + "*.txt"))
    assert len(kept) == bd_serve.WEDGE_DUMP_KEEP
    assert any("goroutine" in p.read_text() for p in kept)


def test_a_process_that_is_not_bd_serve_is_never_signalled(monkeypatch):
    """The safety half of the dump: a reused pid must not be signalled.

    It runs on every platform, because the refusal it checks comes before the
    signal is chosen — the platform never enters into it.
    """
    sent = []
    monkeypatch.setattr(bd_serve.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(bd_serve, "_proc_cmdline", lambda pid: ["/usr/bin/vim", "x"])
    assert bd_serve._send_quit_to_serve(4242, "bd") is False
    assert sent == []


@pytest.mark.skipif(
    getattr(signal, "SIGQUIT", None) is None,
    reason="the Go thread dump is SIGQUIT's; win32 has no SIGQUIT and no "
           "equivalent that dumps instead of terminating (claunch-67um8)")
def test_sigquit_is_sent_only_to_a_bd_serve_process(monkeypatch):
    sent = []
    monkeypatch.setattr(bd_serve.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(bd_serve, "_proc_cmdline", lambda pid: ["/usr/bin/vim", "x"])
    assert bd_serve._send_quit_to_serve(4242, "bd") is False
    monkeypatch.setattr(bd_serve, "_proc_cmdline", lambda pid: ["bd", "serve", "--addr", "x"])
    assert bd_serve._send_quit_to_serve(4242, "bd") is True
    assert [p for p, _ in sent] == [4242]


def test_without_sigquit_nothing_is_signalled_and_the_board_still_restarts(
        tmp_path, monkeypatch):
    """win32: the dump is skipped, the restart is not.

    ``_send_quit_to_serve`` answers ``False`` rather than raising, so
    ``recover_wedged`` still restarts the serve — it just takes no dump. This
    is the branch a Windows daemon runs, so it is checked on every platform by
    making the signal absent.
    """
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    monkeypatch.delattr(bd_serve.signal, "SIGQUIT", raising=False)
    fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45306\n"])
    manager, ref, beads, spawned, _ = _running(
        tmp_path, send_quit=lambda pid: bd_serve._send_quit_to_serve(pid, "bd"),
        spawned_serve=fresh)
    assert bd_serve._send_quit_to_serve(999, "bd") is False
    assert manager.recover_wedged("alpha", ref, "") == "restarted"
    assert spawned, "the restart does not depend on the dump"
    assert not list(beads.glob(bd_serve.WEDGE_DUMP_PREFIX + "*.txt"))



# --------------------------------------------------------------------------- #
# claunch-qc7oq: the drain survives a high descriptor; a missing dump says why
# --------------------------------------------------------------------------- #
def _high_fd_or_skip(fd: int, target: int = 1500) -> int:
    """Duplicate ``fd`` to ``target`` (above FD_SETSIZE, 1024), raising the
    soft descriptor limit to reach it; skip when the hard limit forbids it."""
    resource = pytest.importorskip("resource")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft <= target:
        if hard != resource.RLIM_INFINITY and hard <= target:
            pytest.skip(f"RLIMIT_NOFILE hard limit {hard} is below fd {target}")
        resource.setrlimit(resource.RLIMIT_NOFILE, (target + 1, hard))
    return os.dup2(fd, target)


@pytest.mark.skipif(os.name == "nt",
                    reason="the drain reads a Windows pipe by iteration, never "
                           "through a selector (ServeDrain._pump)")
def test_a_drain_reads_a_pipe_numbered_above_fd_setsize(tmp_path):
    """The defect: ``select.select`` refuses a descriptor of 1024 or more with
    ValueError, the pump took that as the end, and nothing read the serve's
    stderr again -- every board's log stopped and the SIGQUIT dump went into
    an unread pipe. A pipe numbered 1500 must still reach the log."""
    r, w = os.pipe()
    high = _high_fd_or_skip(r)
    os.close(r)
    stream = os.fdopen(high, "rb", buffering=0)
    log_file = tmp_path / "bd-serve.log"
    drain = bd_serve.ServeDrain(stream, log_file).start()
    try:
        os.write(w, b"goroutine 1 [running]:\nmain.accept()\n")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if log_file.exists() and "main.accept()" in log_file.read_text():
                break
            time.sleep(0.02)
        assert drain.error == ""
        assert "goroutine 1 [running]:" in log_file.read_text()
    finally:
        os.close(w)
        drain.close()


@pytest.mark.skipif(os.name == "nt",
                    reason="the selector path is POSIX-only (ServeDrain._pump)")
def test_a_drain_that_cannot_watch_its_pipe_says_so(tmp_path, monkeypatch, caplog):
    """A drain that stops on an error leaves the child's stderr unread; that
    must reach the daemon log instead of ending silently."""
    class Broken:
        def register(self, *a, **k):
            raise ValueError("filedescriptor out of range in select()")

        def close(self):
            pass

    monkeypatch.setattr(bd_serve.selectors, "DefaultSelector", Broken)
    r, w = os.pipe()
    stream = os.fdopen(r, "rb", buffering=0)
    drain = bd_serve.ServeDrain(stream, tmp_path / "bd-serve.log")
    with caplog.at_level("WARNING", logger=bd_serve.log.name):
        drain.start()
        drain._thread.join(timeout=5)
    os.close(w)
    assert "out of range" in drain.error
    assert any("stderr drain" in rec.getMessage() and "no reader" in rec.getMessage()
               for rec in caplog.records), caplog.text
    drain.close()


def test_a_refused_signal_names_the_command_line(tmp_path, monkeypatch, caplog):
    """(a) of the issue: the signal was never sent. The log says so and says
    what the pid turned out to be."""
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    monkeypatch.setattr(bd_serve.signal, "SIGQUIT", 3, raising=False)
    monkeypatch.setattr(bd_serve, "_proc_cmdline",
                        lambda pid: ["node", "/opt/bd/bin/bd.js", "serve"])
    fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45310\n"])
    manager, ref, _, _, _ = _running(
        tmp_path, send_quit=lambda pid: False, spawned_serve=fresh)
    with caplog.at_level("WARNING", logger=bd_serve.log.name):
        assert manager.recover_wedged("alpha", ref, "") == "restarted"
    text = caplog.text
    assert "SIGQUIT not sent" in text and "bd.js serve" in text, text


def test_a_signal_answered_by_nothing_is_told_apart(tmp_path, monkeypatch, caplog):
    """(b) of the issue: the signal went out and nothing reached the log."""
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45311\n"])
    ticks = [0.0]
    manager, ref, _, _, _ = _running(
        tmp_path, send_quit=lambda pid: True, spawned_serve=fresh,
        clock=lambda: ticks[0])

    def sleep(_s):
        ticks[0] += 0.5

    manager._sleep = sleep
    with caplog.at_level("WARNING", logger=bd_serve.log.name):
        assert manager.recover_wedged("alpha", ref, "") == "restarted"
    assert "SIGQUIT sent to pid 999; nothing reached" in caplog.text, caplog.text


def test_a_snapshot_is_kept_when_the_signal_yields_nothing(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45312\n"])
    manager, ref, beads, _, _ = _running(
        tmp_path, send_quit=lambda pid: False, spawned_serve=fresh,
        snapshot=lambda pid, pgid: f"pid {pid}: bd serve\n  thread 1: state S wchan pipe_write\n")
    with caplog.at_level("WARNING", logger=bd_serve.log.name):
        assert manager.recover_wedged("alpha", ref, "") == "restarted"
    dumps = sorted(beads.glob(bd_serve.WEDGE_DUMP_PREFIX + "*.txt"))
    assert len(dumps) == 1
    body = dumps[0].read_text()
    assert "# process snapshot (before SIGQUIT)" in body
    assert "wchan pipe_write" in body
    assert "process snapshot" in caplog.text and "thread dump not taken" in caplog.text


def test_snapshot_and_dump_share_one_file(tmp_path, monkeypatch):
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45313\n"])
    beads = Path(_ref(tmp_path).db).parent
    quit_fn, _ = _quit_writing(beads)
    manager, ref, beads, _, _ = _running(
        tmp_path, send_quit=quit_fn, spawned_serve=fresh,
        snapshot=lambda pid, pgid: "pid 999: bd serve\n")
    assert manager.recover_wedged("alpha", ref, "") == "restarted"
    body = sorted(beads.glob(bd_serve.WEDGE_DUMP_PREFIX + "*.txt"))[0].read_text()
    assert body.index("# process snapshot") < body.index("goroutine 1 [running]")


def test_a_snapshot_that_raises_does_not_stop_the_restart(tmp_path, monkeypatch):
    """The snapshot is evidence; the restart is the recovery. A failure in
    the first must never cost the second."""
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45314\n"])

    def boom(pid, pgid):
        raise RuntimeError("proc vanished")

    manager, ref, _, spawned, _ = _running(
        tmp_path, send_quit=lambda pid: False, spawned_serve=fresh, snapshot=boom)
    assert manager.recover_wedged("alpha", ref, "") == "restarted"
    assert spawned


def test_a_dump_step_that_raises_does_not_stop_the_restart(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(beads_db, "set_bd_serve", lambda *a, **k: None)
    fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45315\n"])

    def boom(pid):
        raise RuntimeError("unexpected")

    manager, ref, _, spawned, _ = _running(
        tmp_path, send_quit=boom, spawned_serve=fresh)
    with caplog.at_level("WARNING", logger=bd_serve.log.name):
        assert manager.recover_wedged("alpha", ref, "") == "restarted"
    assert spawned
    assert "the dump step raised" in caplog.text


def test_no_proc_means_no_snapshot(monkeypatch):
    """Windows and macOS have no /proc: the snapshot is skipped quietly."""
    monkeypatch.setattr(bd_serve.os.path, "isdir", lambda p: False)
    assert bd_serve._proc_snapshot(os.getpid(), os.getpid(), "bd") == ""


def test_a_pid_that_is_not_a_serve_is_not_described(monkeypatch):
    monkeypatch.setattr(bd_serve.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(bd_serve, "_proc_cmdline", lambda pid: ["/usr/bin/vim", "x"])
    assert bd_serve._proc_snapshot(4242, 4242, "bd") == ""


@pytest.mark.skipif(not Path("/proc/self/task").is_dir(), reason="needs Linux /proc")
def test_the_snapshot_reads_threads_and_stays_within_its_bounds(monkeypatch):
    monkeypatch.setattr(bd_serve, "_looks_like_serve", lambda argv, binary: True)
    me = os.getpid()
    text = bd_serve._proc_snapshot(me, os.getpgid(me), "bd")
    assert f"pid {me}:" in text and "thread " in text and "wchan" in text
    assert len(text) <= bd_serve.WEDGE_SNAPSHOT_MAX_BYTES
    ticks = iter([0.0] + [10.0] * 100000)
    cut = bd_serve._proc_snapshot(me, os.getpgid(me), "bd", budget=1.0,
                                  clock=lambda: next(ticks))
    assert "budget used up" in cut
