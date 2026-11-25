"""Who an MCP tool call acts for, once one process may serve many sessions (claunch-2tt2r).

Stage 1 of moving the MCP server into the daemon: every identity / env / cwd
read on the tool path goes through ``request_context``, and the state that was
"one per process" because a process was one session is keyed by session (or by
``(session, connection id)``). These tests pin the parts stage 1 can measure
without a daemon endpoint -- claunch-397do DESIGN ADDENDUM A7 (c), (e) and (f),
the 3b table, and the two process-mode guarantees the stdio server relies on
(values are read per call; one connection id per process). A7 (a), (b), (d)
need the endpoint and the actor header and belong to stage 2.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from claude_launcher import request_context as rc
from claude_launcher import reposync_flow, vm_mcp
from claude_launcher.cflow import mcp as cflow_mcp
from claude_launcher.cflow import state as cflow_state
from claude_launcher.cflow2 import reply_delta, start_failure, store as v2_store

ROOT = Path(__file__).resolve().parent.parent
CHECK = ROOT / "tools" / "check_mcp_env.py"


def _load_check():
    spec = importlib.util.spec_from_file_location("check_mcp_env_under_test", CHECK)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def daemon_mode():
    rc.set_mode(rc.DAEMON)
    try:
        yield
    finally:
        rc.set_mode(rc.PROCESS)


def _ctx(session: str, cwd: str, conn: str = "", **env: str) -> rc.RequestContext:
    return rc.RequestContext(session=session, cwd=cwd, env=dict(env),
                             connection_id=conn or f"conn-{session}")


# ------------------------------------------------------------ process mode

def test_process_mode_reads_the_environment_on_every_call(monkeypatch, tmp_path):
    # A cached value would keep the stdio server "unchanged" only until a
    # test (or a CLI) changed a variable after import.
    monkeypatch.setenv("CLAUNCH_SESSION", "s-first")
    assert rc.session() == "s-first"
    monkeypatch.setenv("CLAUNCH_SESSION", "s-second")
    assert rc.session() == "s-second"
    assert rc.getenv("CLAUNCH_SESSION") == "s-second"
    monkeypatch.delenv("CLAUNCH_SESSION")
    assert rc.session() == "" and rc.getenv("CLAUNCH_SESSION", "dflt") == "dflt"
    monkeypatch.setenv("SOME_VAR", "x")
    assert rc.environ()["SOME_VAR"] == "x"
    view = rc.environ_view()
    assert view["SOME_VAR"] == "x"
    monkeypatch.setenv("SOME_VAR", "y")
    assert view["SOME_VAR"] == "y"  # a view over os.environ, not a copy


def test_environ_view_is_read_only_in_both_modes(monkeypatch, tmp_path):
    # The docstring said read-only while process mode returned os.environ
    # itself, so a caller writing to it changed the process (claunch-2tt2r.1).
    monkeypatch.setenv("SOME_VAR", "x")
    with pytest.raises(TypeError):
        rc.environ_view()["SOME_VAR"] = "changed"
    assert os.environ["SOME_VAR"] == "x"
    rc.set_mode(rc.DAEMON)
    try:
        with rc.bind(_ctx("s-a", str(tmp_path), SOME_VAR="mine")):
            view = rc.environ_view()
            assert view["SOME_VAR"] == "mine" and view["CLAUNCH_SESSION"] == "s-a"
            with pytest.raises(TypeError):
                view["SOME_VAR"] = "changed"
    finally:
        rc.set_mode(rc.PROCESS)


def test_the_verify_shell_override_is_the_callers(daemon_mode, monkeypatch, tmp_path):
    # STAGE 2 INPUT 3: CLAUNCH_CFLOW_SHELL is a session's setting for its own
    # verify commands. In the daemon it must come from the request; read from
    # the daemon's environment it would silently ignore the session's value.
    from claude_launcher.cflow2 import runtime

    monkeypatch.setenv(runtime.SHELL_ENV, "/daemon/own/shell")
    with rc.bind(_ctx("s-a", str(tmp_path), **{runtime.SHELL_ENV: "/bin/dash"})):
        assert runtime.shell_command("true") == (["/bin/dash", "-c", "true"], False)
    with rc.bind(_ctx("s-b", str(tmp_path), **{runtime.SHELL_ENV: "cmd"})):
        assert runtime.shell_command("true") == ("true", True)
    with rc.call_scope(), pytest.raises(rc.NoRequestContext):
        runtime.shell_command("true")


def test_process_mode_reads_the_working_directory_on_every_call(monkeypatch, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    monkeypatch.chdir(a)
    assert rc.cwd() == str(a)
    monkeypatch.chdir(b)
    assert rc.cwd() == str(b)


def test_process_mode_getenv_is_byte_for_byte_os_environ(monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "  s7  ")
    assert rc.getenv("CLAUNCH_SESSION") == os.environ.get("CLAUNCH_SESSION") == "  s7  "
    assert rc.session() == "s7"


def test_one_connection_id_for_the_life_of_the_process(monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    first = rc.connection_key()
    assert first == ("s7", rc.PROCESS_CONNECTION_ID)
    assert rc.connection_key() == first


def test_the_v1_fence_keeps_its_one_process_one_conversation_meaning(monkeypatch):
    # Every reader still addresses ``cflow_mcp._seen_run`` as one value: in a
    # stdio server it is the process's fence, set once and read back.
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    cflow_mcp._seen_run = None
    cflow_mcp._seen_subs.clear()
    cflow_mcp._seen_run = "run-1"
    cflow_mcp._seen_subs["a"] = "sub-1"
    assert cflow_mcp._seen_run == "run-1"
    assert cflow_mcp._fence().run == "run-1"
    assert cflow_mcp._seen_subs == {"a": "sub-1"}
    cflow_mcp._seen_run = None
    cflow_mcp._seen_subs.clear()


# ------------------------------------------------------------ daemon mode (A7 c)

@pytest.mark.parametrize("read", [
    rc.current, rc.session, rc.cwd, rc.environ, rc.connection_key,
    lambda: rc.getenv("CLAUNCH_SESSION"),
])
def test_daemon_mode_without_a_context_raises(daemon_mode, monkeypatch, read):
    # Inside an MCP call (call_scope) an unbound read raises; outside every
    # call it is the daemon's own work and reads the daemon (plan decision
    # d-scope, claunch-2tt2r.1).
    monkeypatch.setenv("CLAUNCH_SESSION", "the-daemons-own")
    with rc.call_scope():
        with pytest.raises(rc.NoRequestContext):
            read()


def test_daemon_mode_outside_a_call_reads_the_daemon(daemon_mode, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "")
    monkeypatch.setenv("DAEMON_ONLY", "v")
    assert rc.session() == "" and rc.getenv("DAEMON_ONLY") == "v"
    with rc.call_scope():
        with rc.call_scope():
            assert rc.in_call_scope()
        assert rc.in_call_scope()  # nested scopes unwind one level at a time
    assert not rc.in_call_scope()


def test_reached_helpers_raise_instead_of_falling_back(daemon_mode, monkeypatch):
    # The fallbacks claunch-397do found: DEFAULT_SCOPE for both engines,
    # "terminal" for the reposync actor. None of them may be answered now.
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    for call in (cflow_state.current_scope, lambda: v2_store.normalize_scope(None),
                 reposync_flow.actor):
        with rc.call_scope(), pytest.raises(rc.NoRequestContext):
            call()


def test_reached_helpers_answer_the_bound_caller(daemon_mode, tmp_path):
    with rc.bind(_ctx("s-a", str(tmp_path))):
        assert cflow_state.current_scope() == "s-a"
        assert v2_store.normalize_scope(None).split("@")[0] == "s-a"
        assert reposync_flow.actor() == "s-a"
        assert rc.cwd() == str(tmp_path)
        assert rc.environ()["CLAUNCH_SESSION"] == "s-a"


def test_bind_restores_the_previous_context(daemon_mode, tmp_path):
    with rc.bind(_ctx("s-a", str(tmp_path))):
        with rc.bind(_ctx("s-b", str(tmp_path))):
            assert rc.session() == "s-b"
        assert rc.session() == "s-a"
    with rc.call_scope(), pytest.raises(rc.NoRequestContext):
        rc.session()


def test_mode_is_one_of_two():
    with pytest.raises(ValueError):
        rc.set_mode("both")


# ------------------------------------------------------------ 3b table

def test_two_connections_keep_their_own_v1_fence(daemon_mode, tmp_path):
    a1 = _ctx("s-a", str(tmp_path), "c1")
    a2 = _ctx("s-a", str(tmp_path), "c2")
    b = _ctx("s-b", str(tmp_path), "c1")
    with rc.bind(a1):
        cflow_mcp._seen_run = "run-a1"
    with rc.bind(a2):
        assert cflow_mcp._seen_run is None  # a second connection of A starts unfenced
        cflow_mcp._seen_run = "run-a2"
    with rc.bind(b):
        assert cflow_mcp._seen_run is None
    with rc.bind(a1):
        assert cflow_mcp._seen_run == "run-a1"
    cflow_mcp.forget_connection(("s-a", "c2"))
    with rc.bind(a1):
        assert cflow_mcp._seen_run == "run-a1"  # one connection ending keeps the other's
    for key in (("s-a", "c1"), ("s-b", "c1")):
        cflow_mcp.forget_connection(key)


def test_one_sessions_v1_lock_does_not_hold_another(daemon_mode, tmp_path):
    held = threading.Event()
    release = threading.Event()

    def hold_a():
        with rc.bind(_ctx("s-a", str(tmp_path))):
            with cflow_mcp._session_lock():
                held.set()
                release.wait(10)

    t = threading.Thread(target=hold_a)
    t.start()
    try:
        assert held.wait(5)
        with rc.bind(_ctx("s-b", str(tmp_path))):
            start = time.monotonic()
            got = cflow_mcp._session_lock().acquire(timeout=1)
            assert got and time.monotonic() - start < 1
            cflow_mcp._session_lock().release()
        with rc.bind(_ctx("s-a", str(tmp_path))):
            assert not cflow_mcp._session_lock().acquire(timeout=0.05)
    finally:
        release.set()
        t.join(10)


class _VmClient:
    def __init__(self):
        self.calls = []

    def post(self, path, body, timeout=None):
        self.calls.append((path, body))
        if path.endswith("/acquire"):
            return {"ok": True, "epoch": {"s-a": 4, "s-b": 9}[body["session"]]}
        return {"ok": True}

    def get(self, path, timeout=None):
        return {}


def test_a_vm_epoch_is_the_acquiring_sessions_only(daemon_mode, monkeypatch, tmp_path):
    client = _VmClient()
    monkeypatch.setattr(vm_mcp, "_client", lambda: client)
    vm_mcp._epochs.clear()
    with rc.bind(_ctx("s-a", str(tmp_path))):
        vm_mcp.call_tool("vm_acquire", {"vm": "v"})
    with rc.bind(_ctx("s-b", str(tmp_path))):
        vm_mcp.call_tool("vm_cua", {"vm": "v", "tool": "click", "arguments": {}})
    path, body = client.calls[-1]
    assert path == "/api/vm/v/call" and body["session"] == "s-b"
    assert body.get("epoch") is None  # B did not borrow A's lease
    with rc.bind(_ctx("s-a", str(tmp_path))):
        vm_mcp.call_tool("vm_cua", {"vm": "v", "tool": "click", "arguments": {}})
    assert client.calls[-1][1]["epoch"] == 4
    vm_mcp._epochs.clear()


def test_the_reply_delta_key_carries_the_connection(daemon_mode, tmp_path):
    args, payload = {"cwd": str(tmp_path)}, {"scope": "x", "run": "r1"}
    with rc.bind(_ctx("s-a", str(tmp_path), "c1")):
        ka = reply_delta._key(args, payload)
    with rc.bind(_ctx("s-b", str(tmp_path), "c1")):
        kb = reply_delta._key(args, payload)
    assert ka != kb and ka[:2] == ("s-a", "c1") and kb[:2] == ("s-b", "c1")
    assert reply_delta.consumer_name(ka) == reply_delta.consumer_name(kb)


def test_concurrent_start_failure_writes_never_tear_the_record(tmp_path):
    # The scratch name was ``.<pid>.tmp``: two threads of one process wrote
    # one scratch file.
    cwd = str(tmp_path)
    errors = []

    def write(i):
        try:
            start_failure.record(cwd, "s-a", workflow=f"wf-{i}", error=f"e{i}", session="s-a")
        except Exception as exc:  # noqa: BLE001 - the test counts them
            errors.append(repr(exc))

    threads = [threading.Thread(target=write, args=(i,)) for i in range(100)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    st = v2_store.RunStore(cwd, "s-a")
    rec = json.loads((st.dir / start_failure.FILE).read_text(encoding="utf-8"))
    assert rec["workflow"].startswith("wf-") and rec["error"] == "e" + rec["workflow"][3:]
    assert not [p for p in st.dir.iterdir() if p.name.endswith(".tmp")]


# ------------------------------------------------------------ A7 (e)

def test_two_sessions_interleaved_on_threads_never_mix(daemon_mode, monkeypatch, tmp_path):
    """Two sessions x 1000 calls each, interleaved on threads, over the state
    stage 1 keyed by session: the v1 fence, the per-session lock, the VM
    epochs and the reply-delta key. Nothing of one may be read by the other.
    Runs with the GIL off where the interpreter allows it (free-threaded 3.14);
    the assertion is the same either way."""
    client = _VmClient()
    monkeypatch.setattr(vm_mcp, "_client", lambda: client)
    vm_mcp._epochs.clear()
    n = 1000
    mixed = []
    barrier = threading.Barrier(2)

    def worker(session: str, epoch: int):
        ctx = _ctx(session, str(tmp_path / session), "c1")
        barrier.wait()
        for i in range(n):
            with rc.bind(ctx):
                with cflow_mcp._session_lock():
                    cflow_mcp._seen_run = f"{session}-{i}"
                    if cflow_mcp._seen_run != f"{session}-{i}":
                        mixed.append(("fence", session, i))
                vm_mcp._epochs[(session, "v")] = epoch
                if vm_mcp._epoch("v", {}) != epoch:
                    mixed.append(("epoch", session, i))
                key = reply_delta._key({}, {"scope": "x", "run": "r"})
                if key[0] != session or key[2] != str(tmp_path / session):
                    mixed.append(("delta", session, i))
                if rc.session() != session or rc.cwd() != str(tmp_path / session):
                    mixed.append(("context", session, i))

    ta = threading.Thread(target=worker, args=("s-a", 4))
    tb = threading.Thread(target=worker, args=("s-b", 9))
    ta.start()
    tb.start()
    ta.join(120)
    tb.join(120)
    assert mixed == []
    with rc.bind(_ctx("s-a", str(tmp_path), "c1")):
        assert cflow_mcp._seen_run == f"s-a-{n - 1}"
    with rc.bind(_ctx("s-b", str(tmp_path), "c1")):
        assert cflow_mcp._seen_run == f"s-b-{n - 1}"
    for key in (("s-a", "c1"), ("s-b", "c1")):
        cflow_mcp.forget_connection(key)
    vm_mcp._epochs.clear()


# ------------------------------------------------------------ A7 (f): the check

def test_the_check_passes_on_this_tree():
    check = _load_check()
    report = check.run(ROOT / "src")
    assert report.refused == []
    # Every marked line says why, and none names a session identity variable.
    assert report.allowed and all("process-global:" in line for line in report.allowed)


def test_the_check_computes_its_set_from_imports(tmp_path):
    check = _load_check()
    pkg = tmp_path / "src" / "claude_launcher"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "mcp_server.py").write_text("from . import reached\n")
    (pkg / "reached.py").write_text(
        "import os\n"
        "def f():\n"
        "    from . import late\n"
        "    return os.environ.get('X')\n"
    )
    (pkg / "late.py").write_text("import os\nCWD = os.getcwd()\n")
    (pkg / "unreached.py").write_text("import os\nV = os.environ['CLAUNCH_SESSION']\n")
    mods = check.reach(tmp_path / "src")
    assert {"claude_launcher.reached", "claude_launcher.late"} <= mods
    assert "claude_launcher.unreached" not in mods
    report = check.run(tmp_path / "src")
    refused = "\n".join(report.refused)
    assert "reached.py:4: os.environ" in refused
    assert "late.py:2: os.getcwd" in refused  # one level of function imports
    assert "unreached.py" not in refused


@pytest.mark.parametrize("line, verdict", [
    ("V = os.environ.get('LAUNCHER_X')  # mcp-env: process-global one value per process", "allowed"),
    ("V = os.environ.get('LAUNCHER_X')  # mcp-env: process-global", "refused"),
    ("V = os.environ.get('CLAUNCH_SESSION')  # mcp-env: process-global it is fine, really", "refused"),
    ("V = os.environ.get(SESSION_ENV)  # mcp-env: process-global constant name", "refused"),
    ("V = os.getenv('CLAUDE_CONFIG_DIR')  # mcp-env: process-global profile", "refused"),
    ("from os import getcwd", "refused"),
    ("V = Path.cwd()", "refused"),
    ("os.chdir('/')", "refused"),
])
def test_the_marker_needs_a_reason_and_never_covers_identity(tmp_path, line, verdict):
    check = _load_check()
    pkg = tmp_path / "src" / "claude_launcher"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "mcp_server.py").write_text(
        "import os\nfrom pathlib import Path\nSESSION_ENV = 'CLAUNCH_SESSION'\n" + line + "\n")
    report = check.run(tmp_path / "src")
    if verdict == "allowed":
        assert report.refused == [] and len(report.allowed) == 1
    else:
        assert report.refused and not report.allowed


def _mutated_tree(tmp_path: Path, module: str, line: str) -> Path:
    src = tmp_path / "src"
    shutil.copytree(ROOT / "src" / "claude_launcher", src / "claude_launcher",
                    ignore=shutil.ignore_patterns("__pycache__"))
    target = src / "claude_launcher" / module
    target.write_text(target.read_text(encoding="utf-8") + "\n" + line + "\n", encoding="utf-8")
    return src


def test_mutation_in_a_reached_module_is_refused(tmp_path):
    check = _load_check()
    src = _mutated_tree(tmp_path, "wait_mcp.py",
                        "_MUTANT = __import__('os').environ.get('CLAUNCH_SESSION') if False else None\n"
                        "import os\n_MUTANT2 = os.environ.get('CLAUNCH_SESSION')")
    report = check.run(src)
    assert any("wait_mcp.py" in r for r in report.refused)


def test_mutation_marking_an_identity_read_is_refused(tmp_path):
    check = _load_check()
    src = _mutated_tree(tmp_path, "timer_mcp.py",
                        "import os\n_M = os.environ.get('CLAUNCH_SESSION')"
                        "  # mcp-env: process-global trying to slip past")
    report = check.run(src)
    assert any("timer_mcp.py" in r and "session identity" in r for r in report.refused)


def test_mutation_in_an_unreached_module_passes(tmp_path):
    check = _load_check()
    reached = check.reach(ROOT / "src")
    unreached = next(
        p.relative_to(ROOT / "src" / "claude_launcher").as_posix()
        for p in sorted((ROOT / "src" / "claude_launcher").glob("*.py"))
        if f"claude_launcher.{p.stem}" not in reached and p.stem != "__init__"
    )
    src = _mutated_tree(tmp_path, unreached, "import os\n_M = os.environ.get('CLAUNCH_SESSION')")
    report = check.run(src)
    assert report.refused == []
