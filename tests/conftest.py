"""Shared fixtures: isolate every test in its own launcher home + config file."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import _bd_template
import _collect_only_args
import _no_disk_sync
import _run_reaper
from claude_launcher import config, harnesses, provider_presets, pytest_venv, test_tiers, test_window
from claude_launcher.daemon import bd_serve as beads_serve


def _real_board_dirs() -> list:
    """The ``.beads`` directories of every board this machine really has.

    Read from the daemon's own registry (``beads_db.listing``) rather than
    hard-coded, so a board registered later is covered without editing this
    file — the registry is what a test daemon leaks into.

    **Call this BEFORE the home fixture points the launcher at ``tmp_path``**
    (that is why the answer is cached at module scope, next to ``_REAL_HOMES``).
    Read after, it describes the throwaway config and returns nothing — the
    same arithmetic that produced this bug: a test daemon resolved the REAL
    registry from its cwd while the home it read was the test's.

    The registry is not the only source: this checkout's own board is a real
    board whether or not a home resolved it (``listing`` used to draw the
    retired ``claunch-default`` from the process's cwd, and a runner may start
    elsewhere — measured: a pytest started from a worktree, with a throwaway
    home inherited from a parent test, resolved NOTHING and marked NOTHING).
    So the structurally-known boards are added unconditionally.

    Deliberately tolerant: this runs once for EVERY test, including hundreds
    that never touch a board, so a registry that cannot be read (no ``bd``, a
    config mid-write) yields the boards it could read and never fails the
    session. An empty list leaves the variable empty, and empty means
    "nothing is marked" — the pre-fix behaviour, not a crash.
    """
    dirs = []
    try:
        from claude_launcher import beads_db

        for row in beads_db.listing():
            db = row.get("db")
            if not db or row.get("transport") == "remote":
                continue
            dirs.append(str(Path(db).parent))
    except Exception:                               # noqa: BLE001
        pass
    # Every checkout of THIS repository: the main one (which is where the live
    # daemon's board lives) and the worktree running these tests.
    try:
        from claude_launcher import worktree

        common = worktree.repo_root(str(Path(__file__).resolve().parent))
        if common:
            here = Path(common) / ".beads"
            if here.is_dir():
                dirs.append(str(here))
    except Exception:                               # noqa: BLE001
        pass
    here = Path(__file__).resolve().parents[1] / ".beads"
    if here.is_dir():
        dirs.append(str(here))
    return list(dict.fromkeys(dirs))


#: The real boards this pytest was started among. Computed HERE, before any
#: fixture moves the launcher home, and exported by ``home`` as
#: ``bd_serve.REAL_BOARDS_ENV`` (claunch-k4trz).
_REAL_BOARD_DIRS = _real_board_dirs()


#: The daemon instance variables a runner or session exports. Cleared once,
#: here, as well as per test by the ``home`` fixture: test modules snapshot
#: them when they are imported (tests/test_instance_manifest.py compares each
#: test's start against that snapshot), so a value still set at import time
#: would differ from the per-test cleared one (claunch-w5c4u: 23 errors).
#: A named instance's daemon also exports its manifest's bookkeeping
#: (applied name, previous values, port); left set, the first ``cli.main()``
#: of a worker undoes it and restores the pre-manifest launcher home over the
#: test's throwaway one (claunch-egr6y).
_DAEMON_INSTANCE_VARS = (
    "CLAUNCH_INSTANCE_BASE", "CLAUNCH_INSTANCE", "CLAUNCH_DAEMON",
    "CLAUNCH_INSTANCE_APPLIED", "CLAUNCH_INSTANCE_PREV", "CLAUNCH_DAEMON_PORT",
)
#: The homes this pytest was started with -- the machine's real ones, unless
#: a runner already handed it throwaway ones -- plus the built-in default and
#: the user's home directory (where the old ~/.claunch*.yaml live). Read before the
#: instance variables are cleared below. The ``home`` fixture exports them as
#: config.TEST_REAL_HOMES_ENV, so a test (or a process it starts) that
#: resolves one of them fails instead of writing there (claunch-gziru).
#:
#: The two machine-wide skill homes are on the list too (claunch-r0z6w.1.2).
#: ``install.cursor_home``/``devin_home`` are the only install targets outside
#: the launcher home, and the fixture's overrides keep a *test* out of them --
#: but the guard has to cover them as well, so a subprocess started with the
#: overrides unset is refused at resolution instead of writing into the
#: developer's real ``~/.cursor`` or devin config (the round-2 reviewer's probe
#: did exactly that).
_REAL_HOMES = os.pathsep.join(dict.fromkeys(
    str(Path(p).expanduser())
    for p in (
        str(config._DEFAULT_HOME),
        str(Path.home()),
        os.environ.get(config.LAUNCHER_HOME_ENV, ""),
        os.environ.get("CLAUNCH_INSTANCE_BASE", "").strip(),
        os.environ.get("CLAUNCH_CURSOR_HOME", "").strip()
        or str(Path.home() / ".cursor"),
        os.environ.get("CLAUNCH_DEVIN_HOME", "").strip() or (
            str(Path(os.environ["APPDATA"]) / "devin")
            if sys.platform == "win32" and os.environ.get("APPDATA")
            else str(Path.home() / ".config" / "devin")
        ),
    )
    if p
))

for _name in _DAEMON_INSTANCE_VARS:
    os.environ.pop(_name, None)

_test_window_grant = None
#: The grant this pytest reports its result into, and when it started
#: (claunch-8kald: the window's run history).
_report_grant_id = None
_session_started = 0.0
#: Where the result goes instead of the daemon, when the grant owner said so
#: (test_window.WINDOW_RESULT_FILE_ENV).
_result_file = None


def _pytest_window_class(args) -> str:
    """Classify pytest's collected scope before collection starts."""
    selected = [str(arg).replace("\\", "/").rstrip("/") for arg in args]
    if not selected or all(arg in (".", "tests") for arg in selected):
        return test_window.SWEEP
    return test_window.TARGETED


def _spend_only_the_grant(config, grant) -> None:
    """Hold the run to the granted xdist width (claunch-8kald).

    The grant's width used to be advice that only the wrapper tools applied;
    a hand-typed ``-n 16`` spent sixteen workers whatever the arbiter said.
    """
    clamped = test_window.clamp_xdist_width(config.option, grant.advisory_n)
    if clamped:
        before, after = clamped
        print(
            f"claunch window: -n {before} cut to the granted width {after} "
            f"({grant.cls} grant {grant.grant_id})",
            file=sys.stderr,
        )


def pytest_configure(config):
    _collect_only_args.configure(config)


@pytest.hookimpl(tryfirst=True)
def pytest_ignore_collect(collection_path, config):
    """Build no node for a test file that is not an argument (claunch-j4mkm).

    Only when every argument names a file; see tests/_collect_only_args.py.
    Off with ``CLAUNCH_COLLECT_ONLY_ARGS=0``.
    """
    return _collect_only_args.ignore(collection_path, config)


def pytest_collection_modifyitems(items):
    """Put every test with a slow-tail source marker under the one tail marker.

    ``-m "not slow_tail"`` is then the whole difference between the cheap
    tiers and the full sweep (``claude_launcher/test_tiers.py``).
    """
    for item in items:
        if test_tiers.is_tail(m.name for m in item.iter_markers()):
            item.add_marker(getattr(pytest.mark, test_tiers.TAIL_MARKER))
        if sys.platform == "win32" and item.path.name.startswith(VM_TEST_PREFIXES):
            item.add_marker(_VM_ON_WINDOWS)


# The VM feature (daemon/vm*.py, tart guests) is developed and run on macOS
# only for now. On a Windows host its tests fail on POSIX-only behaviour
# (share paths with a drive colon, 0o600 file modes, dir_fd host traversal),
# so every tests/test_vm*.py and tests/test_cli_vm.py test is skipped on Windows
# (the CLI tests pin POSIX share paths such as '/p' and '/w').
# ROLL BACK when Windows hosts are supported: delete VM_TEST_PREFIXES,
# _VM_ON_WINDOWS and the two lines that use them in
# pytest_collection_modifyitems, then fix what fails on Windows.
VM_TEST_PREFIXES = ("test_vm", "test_cli_vm")
_VM_ON_WINDOWS = pytest.mark.skip(
    reason="VM feature is macOS-only for now; Windows support is not implemented "
    "(see VM_TEST_PREFIXES in tests/conftest.py to roll back)"
)


#: The pipe to this process's run reaper (tests/_run_reaper.py). Held for
#: the life of the process: when it closes -- at exit, or because the process
#: was killed -- the watcher kills whatever still carries this process's owner
#: mark (claunch-8o0my).
_run_watcher = None


def _watcher_roots(config) -> list:
    """The run's base temp, for the watcher's crash path (claunch-8o0my).

    A test that builds its child's environment from scratch leaves a process
    with no owner mark; only its argv names this run's base temp. The
    session-end check ends such a child on a normal exit, and nothing runs
    after SIGKILL -- so the watcher gets the roots too. The factory is created
    here if pytest has not built it yet: this hook may run before the tmpdir
    plugin's own session start."""
    try:
        factory = getattr(config, "_tmp_path_factory", None)
        if factory is None:
            from _pytest.tmpdir import TempPathFactory

            factory = TempPathFactory.from_config(config, _ispytest=True)
            config._tmp_path_factory = factory
        return [str(factory.getbasetemp())]
    except Exception as exc:                        # noqa: BLE001
        print(f"claunch-8o0my: base temp not known at start: {exc}", file=sys.stderr)
        return []


def _start_run_watcher(session=None) -> None:
    """Every pytest process, xdist workers included, gets its own watcher:
    each has its own owner mark (``PTYHOST_OWNER`` below) and its own base
    temp as the roots for the crash path."""
    global _run_watcher
    if _run_watcher is not None:
        return
    roots = _watcher_roots(session.config) if session is not None else []
    try:
        _run_watcher = _run_reaper.start_watcher(PTYHOST_OWNER, roots)
    except Exception as exc:                        # noqa: BLE001
        print(f"claunch-8o0my: run reaper not started: {exc}", file=sys.stderr)


#: What xdist workers found at their end, collected by the controller
#: (``pytest_testnodedown``) and printed with its own at ``pytest_unconfigure``:
#: a worker's stderr does not reach the terminal.
_worker_leftovers: list = []
_LEFTOVERS_KEY = "claunch_8o0my_leftovers"


def _end_leftover_processes(config) -> list:
    """Every process this pytest started that is still running at its end,
    described, after killing it (claunch-8o0my). A process counts when it
    carries this process's owner mark, or names a path under the run's base
    temp in its argv (the one a test that built its child's environment from
    scratch still leaves). One /proc scan when nothing is left; Linux only;
    an error here is printed and never fails the run."""
    try:
        basetemp = getattr(getattr(config, "_tmp_path_factory", None),
                           "_basetemp", None)
        roots = [str(basetemp)] if basetemp is not None else []
        found = _run_reaper.leftovers(PTYHOST_OWNER, roots)
        if found:
            _run_reaper.kill(PTYHOST_OWNER, roots)
        return found
    except Exception as exc:                        # noqa: BLE001
        print(f"claunch-8o0my: leftover-process check failed: {exc}", file=sys.stderr)
        return []


def _print_leftovers(found: list) -> None:
    if not found:
        return
    print("\n".join([
        "",
        "=" * 78,
        f"claunch-8o0my: {len(found)} process(es) started by this test run were "
        "still running at its end; killed:",
        *("  " + line for line in found),
        "=" * 78,
    ]), file=sys.stderr, flush=True)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    _worker_leftovers.extend(getattr(node, "workeroutput", {}).get(_LEFTOVERS_KEY) or [])


def pytest_sessionstart(session):
    """Guard every direct pytest entry point, including unwrapped commands."""
    global _test_window_grant, _report_grant_id, _session_started, _result_file
    _start_run_watcher(session)
    if os.environ.get("PYTEST_XDIST_WORKER"):
        return
    _session_started = time.monotonic()
    # Run directories on /dev/shm whose pytest is gone (killed, crashed):
    # memory, so they are reclaimed here, never another live run's
    # (tests/_bd_template.py, claunch-jkpmf).
    _bd_template.reclaim_stale()
    stranger = pytest_venv.foreign_interpreter(
        session.config.rootpath, sys.prefix, sys.executable
    )
    if stranger:
        print(stranger, file=sys.stderr)
    # Only the direct child of a grant owner reports into that grant; a
    # pytest started by a test inside this run must not overwrite it.
    reporter = os.environ.pop(test_window.WINDOW_REPORT_ENV, None) == "1"
    _result_file = os.environ.pop(test_window.WINDOW_RESULT_FILE_ENV, None)
    cls = _pytest_window_class(session.config.args)
    inherited = test_window.inherited_grant()
    if inherited is not None:
        if cls == test_window.SWEEP and inherited.cls != test_window.SWEEP:
            raise pytest.UsageError(
                "a targeted parent grant cannot cover an exclusive sweep"
            )
        _spend_only_the_grant(session.config, inherited)
        _report_grant_id = inherited.grant_id if reporter else None
        return
    label = "pytest " + " ".join(str(arg) for arg in session.config.args)
    try:
        _test_window_grant = test_window.acquire(
            cls,
            label=label,
            workers=test_window.requested_xdist_width(session.config.option),
            borrow_args=list(session.config.invocation_params.args),
            verdict_signal=True,
        )
    except test_window.HumanVerdict as exc:
        # A person judged it before it ran (claunch-az237.8).
        pytest.exit(str(exc), returncode=exc.exit_code)
    except test_window.WindowUnavailable as exc:
        raise pytest.UsageError(str(exc)) from exc
    except test_window.RemoteResult as exc:
        # Another machine ran it (claunch-ohsyx): end as that run ended.
        test_window.replay_remote(session.config, exc.remote, result_file=_result_file)
        return
    _test_window_grant.install_environment()
    _spend_only_the_grant(session.config, _test_window_grant)
    test_window.install_verdict_handler(_test_window_grant)
    _report_grant_id = _test_window_grant.grant_id


def _report_to_the_window(session, exitstatus) -> None:
    global _report_grant_id
    grant_id, _report_grant_id = _report_grant_id, None
    if not test_window.reportable(grant_id):
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    result = test_window.pytest_result(
        exitstatus,
        getattr(reporter, "stats", {}) or {},
        getattr(session, "testscollected", 0),
        time.monotonic() - _session_started,
    )
    if _result_file:
        Path(_result_file).write_text(json.dumps(result), encoding="utf-8")
        return
    test_window.report_result(grant_id, result)


def _release_test_window() -> None:
    global _test_window_grant
    grant = _test_window_grant
    if grant is None:
        return
    _test_window_grant = None
    grant.release()
    if os.environ.get(test_window.WINDOW_GRANT_ENV) == grant.grant_id:
        os.environ.pop(test_window.WINDOW_GRANT_ENV, None)
        os.environ.pop(test_window.WINDOW_CLASS_ENV, None)
        os.environ.pop(test_window.WINDOW_WORKERS_ENV, None)


def _finish_bd_boards(config) -> None:
    """Give the run's /dev/shm directory back (tests/_bd_template.py)."""
    # The base temp as it was made, not ``getbasetemp()``: a run that made
    # none made no board either, and asking would create one.
    basetemp = getattr(getattr(config, "_tmp_path_factory", None),
                       "_basetemp", None)
    if basetemp is None:
        return
    try:
        _bd_template.finish_run(basetemp)
    except OSError:
        pass


def pytest_sessionfinish(session, exitstatus):
    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None and _run_watcher is not None:
        # An xdist worker: hand what it left to the controller, which prints.
        found = _end_leftover_processes(session.config)
        if found:
            workeroutput[_LEFTOVERS_KEY] = [
                f"[{os.environ.get('PYTEST_XDIST_WORKER', 'worker')}] {line}"
                for line in found]
    if not os.environ.get("PYTEST_XDIST_WORKER"):
        _finish_bd_boards(session.config)
        test_window.apply_verdict(session, _test_window_grant)
        _report_to_the_window(session, exitstatus)
    _release_test_window()


def pytest_unconfigure(config):
    # After sessionfinish, where xdist has already ended its workers (they
    # carry the controller's mark in their environment).
    if _run_watcher is not None and getattr(config, "workeroutput", None) is None:
        _print_leftovers(_worker_leftovers + _end_leftover_processes(config))
    # Sessionfinish is skipped by some early pytest failures. Release is
    # idempotent, so this is the process-exit backstop.
    _release_test_window()


@pytest.fixture(autouse=True)
def disk_sync_off(request, monkeypatch):
    """No test waits for SQLite commits or ``os.fsync`` to reach the disk.

    Every connection the test process opens runs with ``synchronous=OFF`` and
    ``os.fsync`` is a no-op until the test ends (tests/_no_disk_sync.py,
    claunch-brr7b). A test that checks durability itself carries
    ``@pytest.mark.durable_disk`` and keeps the real flushes. The name sorts
    before ``home`` so the connections that fixture's setup opens are covered
    too (pytest orders same-scope autouse fixtures by name).
    """
    if request.node.get_closest_marker(_no_disk_sync.MARKER) is None:
        _no_disk_sync.apply(monkeypatch)


@pytest.fixture
def create_waits(monkeypatch):
    """Every create and spawn the test makes answers with its arranged report
    (``"wait": true``), as before claunch-6qhv4.

    For the modules whose tests read what a create arranged -- the mesh it
    joined, the run it started, the issue it linked, the opening on the
    command line -- off the create's own answer, or a refusal that came back
    as a 400. The answer a create gives by default, before any of that is
    arranged, is tests/test_session_create_background.py's.
    """
    from claude_launcher.daemon import api

    monkeypatch.setattr(api, "_create_waits", lambda body: body.pop("wait", True) is not False)


@pytest.fixture
def loop_io_guard():
    """The ``forbid_loop_io`` context manager (tests/_loop_io_guard.py, claunch-0ephi.7).

    Not autouse: a test asks for it and enters it around the code under test.
    The block is entered in the test body, after the autouse fixtures, so its
    ``os.fsync`` wrap sits on top of the no-op from ``disk_sync_off``.
    """
    import _loop_io_guard  # imported here: conftest is copied alone into some scratch projects

    return _loop_io_guard.forbid_loop_io


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """Point the launcher at a throwaway home, config file and (empty) seed.

    Returns the launcher home directory. ``CLAUDE_LAUNCHER_SEED`` is an empty
    directory so seeding copies nothing (tests never touch the real ~/.claude).

    Autouse, because forgetting it is not a test failure — it is a write into
    the developer's real ``~/.claude-launcher``. ``claunch install --global``
    seeds the global workflow layer there, so a test that installs without
    this fixture quietly edits the machine it is running on, and then passes.
    ``CLAUDE_CONFIG_DIR`` is pointed away for the same reason: the global
    install writes skills and the user-scope ``.claude.json`` under it.
    """
    h = tmp_path / ".home"
    h.mkdir()
    # Dotted names, because this now runs for every test: a fixture that
    # claims `tmp_path/home` or `tmp_path/seed` collides with the tests that
    # build directories of those names themselves.
    seed = tmp_path / ".seed"
    seed.mkdir()
    monkeypatch.setenv("CLAUDE_LAUNCHER_HOME", str(h))
    monkeypatch.setenv("CLAUDE_LAUNCHER_SEED", str(seed))
    # From here on, resolving a real home is an error (claunch-gziru).
    monkeypatch.setenv(config.TEST_REAL_HOMES_ENV, _REAL_HOMES)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude-config"))
    # Devin is the one harness whose install target is not under any of the
    # paths above: its config home is machine-wide (see install.devin_home).
    # Left unset, a test that installs a devin profile would write the MCP
    # registration and five skill trees into the developer's real devin
    # config — and pass. Same reasoning as the two lines above it.
    monkeypatch.setenv("CLAUNCH_DEVIN_HOME", str(tmp_path / ".devin-home"))
    # Cursor Agent reads MCP servers and skills from ~/.cursor regardless of
    # its profile home (see install.cursor_home) -- the same exposure.
    monkeypatch.setenv("CLAUNCH_CURSOR_HOME", str(tmp_path / ".cursor-home"))
    # Provider presets ship inside the package. A test that writes one would
    # edit the source tree it is running from -- and pass, and then the next
    # full run would read a preset nobody committed. Directed at a throwaway
    # directory, and empty, so the shipped set never leaks into a test.
    monkeypatch.setenv(provider_presets.ENV_DIR, str(tmp_path / ".provider-presets"))
    # Metering fronts every API-key provider with a real proxy process; the
    # env-assembly tests would each start one against a made-up upstream.
    # Off by default here — the tests of the feature set it back to "1".
    monkeypatch.setenv("CLAUNCH_METERING", "0")
    # The delayed-sweep runner (and any session) exports the live daemon's
    # instance variables. CLAUNCH_INSTANCE_BASE wins over the launcher home in
    # paths.base_home(), so left set it points every instance path back at the
    # developer's real ~/.claude-launcher and overrides the home above
    # (claunch-llmi1: 24 failures in the delayed sweep, none in a shell).
    for name in _DAEMON_INSTANCE_VARS:
        monkeypatch.delenv(name, raising=False)
    # worktree.create puts a checkout under CLAUNCH_WORKTREE_DIR when it is an
    # absolute path: left set from the developer's shell, a test's checkouts
    # would land in that real directory (claunch-t9ska.3).
    monkeypatch.delenv("CLAUNCH_WORKTREE_DIR", raising=False)
    # mcp_surface.resolve_surface reads these two from the environment: a
    # session with tool search off (or an explicit eco surface) exports them,
    # and pytest started from that session would see the MCP server offer the
    # eco surface instead of the full toolsets (claunch-5yxha). A test that
    # wants a surface sets them itself.
    monkeypatch.delenv("ENABLE_TOOL_SEARCH", raising=False)
    monkeypatch.delenv("CLAUNCH_MCP_SURFACE", raising=False)
    # Harness availability is remembered per process (a miss for 30 s). A test
    # that asked about `pi` earlier in the same xdist worker leaves a miss that
    # hides the `shutil.which` patch of a later one (claunch-qpl.1.1).
    harnesses.reset_which_cache()
    # Workflow check commands say `python`. A runner that starts pytest by
    # absolute interpreter path has no `python` on PATH unless the venv's bin
    # directory is (the runner now adds it; this keeps a bare shell the same).
    monkeypatch.setenv(
        "PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""))
    # The basetemp root is C:/t on Windows whatever the launcher home is, and
    # the daemon's reaper deletes ended sessions' trees under it. A test that
    # boots the real daemon over a registry of made-up names would otherwise
    # delete real sessions' directories of the same names (claunch-4zc51.2).
    monkeypatch.setattr(
        "claude_launcher.daemon.basetemp_reaper.default_root",
        lambda: tmp_path / ".basetemp-root",
    )
    # The session constructor creates its $CLAUNCH_TEST_DIR under the same
    # root machinery; on Windows that root is the real C:/t whatever the
    # throwaway home above, so the directory a constructed Session would
    # make there is redirected with it (same hazard, same fix).
    monkeypatch.setattr(
        "claude_launcher.pytest_basetemp.session_test_dir",
        lambda name: tmp_path / ".test-output" / name,
    )
    # The HOME above is throwaway, but a BOARD is not under it: a board lives
    # in a repository, and a daemon started by a test resolves this machine's
    # real registry (``beads_db.listing``). A real board is server-mode, so the
    # boot's retroactive serve starts a real ``bd serve`` on a real 1.4GB
    # store, writes that board's ``bd-serve.addr``, and outlives the test
    # daemon (measured: two orphans, one overwriting the claunch board's
    # address file — claunch-k4trz). The home guard above cannot reach it, so
    # the boards get the same rule (claunch-gziru's shape, boards instead of
    # homes). MARKED, not disabled: ``bd_serve.servable`` still answers for
    # every board a test builds in ``tmp_path``, so a test of the serve layer
    # itself keeps measuring that layer.
    monkeypatch.setenv(
        beads_serve.REAL_BOARDS_ENV,
        os.pathsep.join(_REAL_BOARD_DIRS),
    )
    # The cflow responder lookup keeps its roster reading for a short TTL, in
    # a module-level dict keyed by session (responders.py, claunch-9ou8p). Two
    # tests commonly use the same session name against different rosters, and
    # a kept reading would answer the second one with the first one's mesh --
    # a valid pool for somebody else, which reads as a wrong answer rather
    # than a stale one. Every test starts with no kept readings.
    from claude_launcher.cflow import responders as _responders

    _responders.forget_roster_cache()
    return h


@pytest.fixture(autouse=True)
def run_state_cache():
    """Start every test with an empty run-state cache (claunch-52tf7).

    ``daemon.thread_gates`` reuses a run's status while the run's own files are
    unchanged, keyed by ``(cwd, scope)``. Two tests that build a run in the same
    path -- or one that a previous test already read -- would otherwise inherit
    the other's answer. Cleared before the test, not after: a test that fails
    still leaves the next one a clean cache.
    """
    from claude_launcher.daemon import thread_gates

    thread_gates.clear_run_state_cache()
    yield
    thread_gates.clear_run_state_cache()


@pytest.fixture(autouse=True)
def common_dir_cache():
    """Start every test with an empty ``common_dir_cached`` cache
    (claunch-9hb8z): a test that monkeypatches ``common_dir`` or builds a
    repository at a path an earlier test read must not get that reading."""
    from claude_launcher.cflow import landing as cflow_landing

    cflow_landing.clear_common_dir_cache()
    yield
    cflow_landing.clear_common_dir_cache()


#: This test process's mark on every PTY host started under it, directly or
#: by a daemon subprocess (``ptyhost.OWNER_ENV``, inherited through the
#: environment): the leak check below ends only hosts that carry it.
PTYHOST_OWNER = f"pytest-{os.getpid()}-{os.urandom(4).hex()}"
os.environ["CLAUNCH_PTYHOST_OWNER"] = PTYHOST_OWNER



@pytest.fixture
def vm_on(home):
    """The VM feature switched on (``daemon.vm_enabled``; off by default) in
    this test's throwaway config, for tests that drive the VM routes."""
    from claude_launcher import store
    store.set_daemon_field("vm_enabled", True)


def _owned_host_pids(root: Path) -> list:
    """Live PTY hosts under ``root`` (by their pid files) that this test
    process owns. A process counts only when its command line says it is the
    host for that directory (``client._is_host_process``): the owner mark is
    in this process's environment, so every program a test starts inherits
    it, and a pid file naming such a program (``sleep``) is not a host
    (claunch-2wbwt). Where /proc is there, the owner mark in the host's
    environment is required as well, so a host a daemon subprocess started
    is caught and another run's host is not. Where there is no /proc to read
    that environment from (macOS), a pid file under ``root`` is this test's
    own, so the command line alone decides."""
    from claude_launcher.daemon.ptyhost import client

    found = []
    try:
        pid_files = list(root.rglob("ptyhost.pid"))
    except OSError:
        return found
    have_proc = os.path.exists("/proc/self")
    for pid_file in pid_files:
        try:
            pid = int(pid_file.read_text(encoding="ascii").strip())
            if not client._is_host_process(pid, pid_file.parent):
                continue
            if not have_proc:
                found.append(pid)
                continue
            with open(f"/proc/{pid}/environ", "rb") as fh:
                env = fh.read().split(b"\0")
        except (OSError, ValueError):
            continue
        if f"CLAUNCH_PTYHOST_OWNER={PTYHOST_OWNER}".encode() in env:
            found.append(pid)
    return found


def _end_pid(pid: int) -> None:
    import signal

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


@pytest.fixture(autouse=True)
def ptyhost_leak_check(request):
    """Fail a test that leaves a PTY host running (claunch-xnnct).

    A host outlives the process that started it by design, and it is the
    parent of the session children; one left behind keeps running children
    nobody watches. Two records find them: the hosts this process started
    (``ptyhost.client.start_host`` keeps them), and the pid files under the
    test's ``tmp_path`` whose process carries this run's owner mark -- the
    one that also sees a host a daemon *subprocess* started. A leftover host
    is ended (SIGTERM ends its sessions first) and the test fails.
    """
    yield
    mod = sys.modules.get("claude_launcher.daemon.ptyhost.client")
    if mod is None:
        return
    started = list(mod._started)
    mod._started.clear()
    leaked = []
    for proc in started:
        # A host that was told to stop is a moment away from gone.
        try:
            proc.wait(timeout=3)
        except Exception:
            leaked.append(proc)
    for proc in leaked:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
            proc.wait(timeout=5)
    leaked_pids = [p.pid for p in leaked]
    tmp = request.node.funcargs.get("tmp_path") if hasattr(request.node, "funcargs") else None
    if tmp is not None:
        owned = _owned_host_pids(Path(tmp))
        # Same grace as above: a host told to stop removes its pid file last.
        deadline = time.monotonic() + 3
        while owned and time.monotonic() < deadline:
            time.sleep(0.1)
            owned = _owned_host_pids(Path(tmp))
        for pid in owned:
            _end_pid(pid)
        leaked_pids += [pid for pid in owned if pid not in leaked_pids]
    if leaked_pids:
        pytest.fail(f"PTY host(s) left running: {leaked_pids}")


@contextlib.contextmanager
def restored_cwd():
    """Put the process's directory back as it was when the block began.

    The daemon's boot moves the process to ``daemon_client.daemon_cwd()``
    (claunch-2yiij.1), and a test that runs ``daemon.__main__.main()`` in
    process takes that move with it. Left in place, every later test on the
    same worker starts in that directory instead of the one pytest gave it.
    """
    before = os.getcwd()
    try:
        yield before
    finally:
        try:
            moved = os.getcwd() != before
        except OSError:  # the directory the test moved to was removed
            moved = True
        if moved:
            os.chdir(before)


@contextlib.contextmanager
def restored_environ():
    """Put the process environment back as it was when the block began.

    The daemon's boot strips session variables from the real ``os.environ``
    (``session_env.scrub_in_place``), and a test that runs
    ``daemon.__main__.main()`` in process takes that removal with it: a later
    test on the same worker loses its window grant id (claunch-08dgt). The
    whole mapping is put back, not a list of keys, so a variable added to the
    scrub list later is restored too.
    """
    before = dict(os.environ)
    try:
        yield before
    finally:
        os.environ.clear()
        os.environ.update(before)


@pytest.fixture
def environ_restore(home):
    """A test that boots the daemon in process leaves ``os.environ`` as it
    found it (claunch-08dgt).

    Not autouse: only the tests that call ``daemon.__main__.main()`` take it,
    so the whole-mapping restore does not interleave with every other test's
    monkeypatch. It depends on ``home`` so the snapshot is taken after the
    isolation variables are set, and the restore runs before ``home``'s
    monkeypatch is undone.
    """
    with restored_environ() as before:
        yield before


@pytest.fixture(autouse=True)
def cwd_restore():
    """No test leaves the worker in another directory (claunch-2yiij.1)."""
    with restored_cwd():
        yield


@pytest.fixture(autouse=True)
def request_context_mode_restore():
    """No test leaves the worker in daemon mode (claunch-trh9f.16.2).

    ``daemon.__main__.main`` sets ``request_context``'s process-wide mode to
    ``daemon`` at boot (``daemon/__main__.py``), and several tests call that
    ``main`` in-process. The setting is a module global, so it survived the
    test and every later test on the same xdist worker branched on it: the
    delayed sweep's ``tests/test_restart_wait_mcp.py`` ran entirely in daemon
    mode and hit the HTTP early return eleven times, while the same module
    alone passed. Restore whatever mode the test found.
    """
    from claude_launcher import request_context

    before = request_context.mode()
    try:
        yield
    finally:
        request_context.set_mode(before)


@pytest.fixture(autouse=True)
def no_installed_gate_registry(monkeypatch):
    """No test inherits the gate registry an earlier test's app installed.

    ``build_app`` installs its ``gates.db`` process-wide
    (``gate_registry.install``, claunch-6vq2m.1) and uninstalls it only when
    the app is cleaned up; an app built and never served would leave the next
    test's rail reads comparing against a registry under a removed tmp_path.
    """
    monkeypatch.setattr("claude_launcher.daemon.gate_registry._ACTIVE", None)


@pytest.fixture(autouse=True)
def no_planner_for_the_milestone_clerk(monkeypatch):
    """The milestone clerk read is not put on the network by tests.

    ``milestone.state``/``assign``/``scope_rows`` read the gds6 clerk's check
    records (claunch-bf53p), one GET pair with a 3 s timeout each. A test whose
    fake epic names an address nothing listens on would wait that timeout on
    every step, and a machine that does answer would change the answer per
    test. So the read answers ``unset`` (no planner) here; tests of the read
    itself (``tests/test_milestone_clerk.py``) replace ``_read_clerk`` with
    their own answers after this fixture, which wins.
    """
    from claude_launcher import milestone, planner_http
    monkeypatch.setattr(milestone, "_read_clerk", lambda planner: {
        "results": {"state": "unset", "error": "test: not read", "body": None},
        "session": {"state": "unset", "error": "test: not read", "body": None}})
    # The prerequisite read (claunch-5lcol) is one more GET on the same
    # planner, 30 s timeout: it answers unset here too; tests of it replace
    # ``_read_preds`` after this fixture.
    monkeypatch.setattr(milestone, "_read_preds", lambda planner: {
        "state": "unset", "error": "test: not read", "body": None})
    planner_http.clerk_reset()
    yield
    planner_http.clerk_reset()


def _is_shared_server_init(argv) -> bool:
    """A creating ``bd init --shared-server`` aimed at the machine's server.

    ``--server-port N`` names a throwaway server (the migration and backup
    tests start one), so that argv is not the machine's server and passes.
    """
    words = [str(w) for w in (argv or ())]
    if any(w == "--server-port" or w.startswith("--server-port=")
           for w in words):
        return False
    return "init" in words and any(
        w == "--shared-server" or w.startswith("--shared-server=")
        for w in words)


@pytest.fixture(autouse=True)
def no_real_shared_server_init(monkeypatch):
    """No test forks a real ``bd init --shared-server``.

    Since claunch-f9sd1 every board claunch creates is made with
    ``--shared-server``, and that flag reaches the machine's ONE shared Dolt
    server (port 3308, ``~/.beads/shared-server``) -- the server the user's
    real boards live on -- whatever ``tmp_path`` the board's directory is in.
    A test that reached the real runner through an automatic creation path
    (``cli_beads.run``'s first command, the daemon's ``Board.create_board``)
    used to make an embedded board under its tmp_path; now it would make a
    database on the real server and hold its init gate.

    So the two runners that fork ``bd`` for real refuse that argv. A test
    that replaces a runner with its own recorder is unaffected; a test that
    needs a real shared-server init points ``bd`` at a throwaway server, as
    the migration's tests do with ``--server-port``.
    """
    from claude_launcher import cli_beads
    from claude_launcher.daemon import beads as daemon_beads

    real_cli = cli_beads._subprocess_runner
    real_daemon = daemon_beads._run_with_deadline

    def refuse(argv):
        raise AssertionError(
            f"a test forked a real shared-server bd init: {list(argv)} -- "
            "that reaches the machine's shared Dolt server; give the code "
            "under test a recording runner (tests/conftest.py "
            "no_real_shared_server_init)")

    def cli_runner(argv, cwd):
        if _is_shared_server_init(argv):
            refuse(argv)
        return real_cli(argv, cwd)

    async def daemon_runner(argv, cwd, deadline):
        if _is_shared_server_init(argv):
            refuse(argv)
        return await real_daemon(argv, cwd, deadline)

    monkeypatch.setattr(cli_beads, "_subprocess_runner", cli_runner)
    monkeypatch.setattr(daemon_beads, "_run_with_deadline", daemon_runner)


@pytest.fixture(autouse=True)
def no_real_supervisor_start(monkeypatch):
    """No test starts a real ``claunch beads service`` supervisor.

    Every shared-server board creation asks
    :func:`beads_service.ensure_supervisor` first (claunch-r59y7), and with
    nobody holding the machine's supervisor lock that DETACHES a resident
    process polling the machine's shared server -- one that outlives the
    test. Here it answers "a supervisor is running". The tests of the guard
    itself import the real function before this fixture replaces it
    (``tests/test_beads_supervisor_guard.py``).
    """
    from claude_launcher import beads_service

    monkeypatch.setattr(beads_service, "ensure_supervisor",
                        lambda *a, **k: None)


@pytest.fixture(autouse=True)
def no_machine_memory_reading():
    """No test is refused because the machine running it is short of memory.

    The daemon refuses new sessions, restores and sweeps at 80% memory in
    use and ends window holders at 90% (``daemon/memory_guard``, claunch-
    eqhdk/44qww/yl2gy). Read from the real machine, a suite run on a loaded
    host would fail every launch at random; the reading is "unknown" here,
    which the guard never refuses. Tests of the guard set their own reader.
    """
    from claude_launcher.daemon import memory_guard

    memory_guard.set_reader(lambda: None)
    yield
    memory_guard.set_reader(lambda: None)


@pytest.fixture(autouse=True)
def no_session_memory_hard_limit():
    """No session a test starts goes through ``systemd-run`` or a job object.

    The hard limit (``daemon/memory_limit``) wraps a harness in the
    platform's limit once its probe has passed; a probe run by one test (the
    Settings route asks for the backend's status) would put every later
    session of the run under a real systemd scope. Tests of the backends set
    their own.
    """
    from claude_launcher.daemon import memory_limit

    memory_limit.set_backend(memory_limit.NullBackend())
    yield
    memory_limit.set_backend(memory_limit.NullBackend())


@pytest.fixture(autouse=True)
def no_shared_run_index():
    """No test reads runs through a daemon run index another test installed.

    ``daemon/run_index.install`` sets a module-level index and a RunStore
    commit listener for the daemon's life; a test that starts the daemon in
    process would leave both to the next test of the worker."""
    from claude_launcher.daemon import run_cache, run_index

    run_index.uninstall()
    run_cache.uninstall()
    yield
    run_index.uninstall()
    run_cache.uninstall()


@pytest.fixture(autouse=True)
def no_linux_clipboard_reads(monkeypatch):
    """Keep the daemon's clipboard history off the developer's clipboard on Linux.

    Every app ``build_app`` makes samples the host clipboard once a second
    while it is served. On Linux a sample is a real process: powershell.exe on
    the Windows side under WSL (``daemon/clipboard.PowerShellBridge``), or
    wl-paste/xclip/xsel on a machine with a display. A hundred and more tests
    serve an app; each would start one and read the developer's clipboard.
    ``_read_linux`` is the one name every such sample goes through, so it
    reads nothing here. The bridge lookup answers None as well, for the tests
    that put the real ``_read_linux`` back to pin which route it takes.
    Windows reads in-process and is left as it was (claunch-lxwwf).
    """
    monkeypatch.setattr("claude_launcher.daemon.clipboard._read_linux", lambda: "")
    monkeypatch.setattr("claude_launcher.daemon.clipboard._wsl_bridge", lambda: None)


@pytest.fixture(autouse=True)
def no_reg_exe_shim(monkeypatch):
    """Launch commands are the commands themselves, on WSL as anywhere else.

    Under WSL both daemon sessions and ``claunch run`` start claude through
    the reg.exe shim (``wsl_reg_stub``), so a test that records a launch would
    see ``python -m claude_launcher.wsl_reg_stub ...`` in front of it only on
    a WSL machine. The tests of the shim itself set ``is_wsl`` back on.
    """
    monkeypatch.setattr("claude_launcher.wsl_reg_stub.is_wsl", lambda: False)


class _SpawnedShims(list):
    """The routing shim processes this test started."""

    def reap(self) -> None:
        for child in self:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
        self.clear()


@pytest.fixture(autouse=True)
def spawned_shims(monkeypatch):
    """No routing shim a test started outlives the test (claunch-19liw.2.5).

    A shim is a detached process (``start_new_session``), and ``routing.stop``
    finds shims through their records under the launcher home. The home is
    the test's ``tmp_path``: once pytest removed it, nothing could find the
    shim again, and two were left running for days (pids 1097158, 1176483,
    upstream https://fw.example.com). So every ``routing._spawn`` is tracked
    here by its process, and whatever is still running at teardown is
    terminated, whatever the records say.
    """
    from claude_launcher import routing

    # Only the daemon starts shims (routing.own_lifecycle). A test that runs
    # the daemon's ``main`` sets that for the whole worker process; each test
    # starts without it and the fixtures that stand in for the daemon set it.
    monkeypatch.setattr(routing, "_OWNER", False)
    tracked = _SpawnedShims()
    real = routing._spawn

    def _tracking(*args, **kwargs):
        child = real(*args, **kwargs)
        tracked.append(child)
        return child

    monkeypatch.setattr(routing, "_spawn", _tracking)
    yield tracked
    tracked.reap()


@pytest.fixture(scope="session")
def repo_template(tmp_path_factory):
    """Build a git repository once per worker, then copy it per test.

    ``git init`` + identity + one commit is five git processes, and on this
    machine each is ~100ms -- so a per-test ``repo`` fixture spent ~0.6s
    before the test began, across several hundred tests. A ``shutil``
    copy of the same tiny tree is a few milliseconds and the result is
    indistinguishable to git: nothing in a plain repository's ``.git`` is
    an absolute path (linked worktrees are, so never put one in a build).

    Usage, from a module's own fixture::

        @pytest.fixture
        def repo(tmp_path, repo_template):
            return repo_template("sweep", _build, tmp_path / "repo")

    ``key`` names the template (one per distinct ``build``); ``build(path)``
    fills an existing empty directory the first time only; ``dest`` is
    where this test's copy lands and is returned. Identity goes into the
    template's own config so a copy can commit without ``-c`` flags.

    ``exist_ok=True`` copies the template's entries into a ``dest`` that
    already exists (``tmp_path`` itself, which holds ``.home``). Use it
    instead of copying to a scratch directory and renaming the entries out:
    on Windows ``os.rename`` of a directory that was copied a moment earlier
    fails with ``PermissionError: [WinError 5]`` (claunch-5xqhd.3.4.2.1.2 --
    the ``world`` fixture failed 4-10 setups per run that way).
    """
    root = tmp_path_factory.mktemp("repo-templates")
    built: dict = {}

    def make(key: str, build, dest: Path, *, exist_ok: bool = False) -> Path:
        src = built.get(key)
        if src is None:
            src = root / key
            src.mkdir()
            build(src)
            built[key] = src
        if exist_ok:
            clash = [p.name for p in src.iterdir() if (dest / p.name).exists()]
            assert not clash, f"repo_template({key!r}) would overwrite {clash} in {dest}"
        shutil.copytree(src, dest, dirs_exist_ok=exist_ok)
        return dest

    return make


@pytest.fixture
def config_file(home):
    """Path to the live config file (``~/.claude-launcher/.claunch.yaml`` equivalent)."""
    return home / ".claunch.yaml"


@pytest.fixture
def daemon_config(home):
    """A config file in the test's home, for tests that boot a daemon: the
    daemon refuses to start in a home without one
    (``config.missing_config_error``)."""
    path = home / ".claunch.yaml"
    if not path.exists():
        path.write_text("version: 2\n", encoding="utf-8")
    return path


@pytest.fixture(scope="session", autouse=True)
def repo_history_guard(pytestconfig):
    """Refuse, for the whole session, any read of THIS repository's history.

    Autouse and session-scoped for the same reason ``home`` is autouse: the
    thing it prevents is not a test failure, it is a *silent* one. Both
    ``tools/sweep.py`` and ``tools/changed_tests.py`` hand a green receipt
    recorded for one commit to another commit with the same tree, and that is
    only correct while nothing in this suite can tell the two apart. See
    ``tests/_repo_history_guard.py`` for what counts as telling them apart --
    naming an object by its hash does not, and one test does that on purpose.

    Yielded so a test can prove the patch is really installed, and so a test
    that genuinely needs the real ``Popen`` can call ``uninstall()``.
    """
    from _repo_history_guard import Guard

    guard = Guard(Path(pytestconfig.rootpath)).install()
    try:
        yield guard
    finally:
        guard.uninstall()



@pytest.fixture
def marked_bd_on_path(tmp_path, monkeypatch):
    """Put a marked ``bd`` first on PATH, for a test that starts a REAL serve.

    Opt-in, not autouse (s7445-f, claunch-j27nu P1): every ``bd`` call under
    it passes through one ``exec``, and only a fixture that starts a real
    ``bd serve`` needs its command line to name the run. The wrapper
    (``_proc_tree.write_marked_wrapper``) re-executes the real binary in the
    same pid with argv[0] set to ``<tmp>/<SERVE_MARK>/bd``, so ``ps`` alone
    tells a serve this test left from a daemon's (claunch-4d3qx). The real
    ``bd`` refuses an unknown flag, which is why the mark is a path. A child
    process inherits the PATH, so a test daemon's serve is marked too.
    Yields the wrapper's path, or skips without ``bd`` or ``bash``.
    """
    import _proc_tree

    real = shutil.which("bd")
    if real is None or os.name == "nt":
        pytest.skip("no bd on PATH")
    try:
        wrapper = _proc_tree.write_marked_wrapper(tmp_path, os.path.realpath(real))
    except FileNotFoundError as exc:
        pytest.skip(str(exc))
    monkeypatch.setenv("PATH", f"{wrapper.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    yield wrapper
