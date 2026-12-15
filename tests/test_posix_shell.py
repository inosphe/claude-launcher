"""The one guard that tells a POSIX shell from Windows' WSL launcher.

``shutil.which("bash")`` answered "a file with that name is on PATH", which on
Windows is also true of ``System32\\bash.exe`` — the launcher that starts WSL,
prints an install notice in UTF-16LE on a machine with no distribution, and
exits 1 without running anything. Seven call sites took it as their POSIX shell
and read that notice as their command's output (claunch-5d0ni).

These cases measure :mod:`claude_launcher.posix_shell` by path: the launcher is
skipped wherever it sits on PATH, the shell behind it is found, and off Windows
nothing changes. The last case reads every call site's source, so a new
``shutil.which("bash")`` cannot quietly come back.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import posix_shell

REPO = Path(__file__).resolve().parents[1]

#: A Windows-shaped environment: the launcher first on PATH, the Git for
#: Windows shell after it. ``is_wsl_stub`` reads only these names.
WINDOWS_ENV = {
    "SystemRoot": r"C:\Windows",
    "windir": r"C:\Windows",
    "LOCALAPPDATA": r"C:\Users\someone\AppData\Local",
    "PATH": os.pathsep.join([
        r"C:\Windows\System32",
        r"C:\Windows",
        r"C:\Program Files\Git\usr\bin",
    ]),
}


def _make(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return path


@pytest.mark.parametrize("stub_dir", [
    ("Windows", "System32"),
    ("Windows", "SysWOW64"),
    ("Local", "Microsoft", "WindowsApps"),
])
def test_the_stub_directories_are_the_wsl_launcher_and_its_store_alias(
        tmp_path, stub_dir):
    """Every directory whose ``bash`` starts WSL instead of a shell: the names
    and the environment variables they come from, in this host's path form."""
    root = tmp_path / "Windows"
    local = tmp_path / "Local"
    env = {
        "SystemRoot": str(root),
        "windir": str(root),
        "LOCALAPPDATA": str(local),
    }
    expected = os.path.normcase(os.path.abspath(str(tmp_path.joinpath(*stub_dir))))
    assert expected in posix_shell.stub_directories(env)


def test_a_git_bash_is_not_a_stub():
    """Git for Windows' own ``bash`` is the shell the guard is looking for."""
    assert not posix_shell.is_wsl_stub(
        r"C:\Program Files\Git\usr\bin\bash.exe", WINDOWS_ENV)


def test_off_windows_no_bash_is_ever_a_stub(monkeypatch):
    """Posix hosts have no launcher to tell apart — ``is_wsl_stub`` is False
    for every path there, so the guard never hides a real shell."""
    monkeypatch.setattr(posix_shell, "IS_WINDOWS", False)
    assert not posix_shell.is_wsl_stub("/usr/bin/bash", WINDOWS_ENV)


def test_the_launcher_earlier_on_path_does_not_hide_the_shell(tmp_path, monkeypatch):
    """The measured defect: ``System32`` precedes Git for Windows on PATH, so
    ``shutil.which`` hands back the launcher. The guard passes it over and
    returns the shell behind it."""
    monkeypatch.setattr(posix_shell, "IS_WINDOWS", True)
    root = tmp_path / "Windows"
    stub_dir = root / "System32"
    stub = _make(stub_dir / "bash.exe")
    git_dir = tmp_path / "Git" / "usr" / "bin"
    shell = _make(git_dir / "bash.exe")
    env = {
        "SystemRoot": str(root),
        "windir": str(root),
        "PATH": os.pathsep.join([str(stub_dir), str(git_dir)]),
    }
    assert posix_shell.is_wsl_stub(stub, env)
    assert posix_shell.find_posix_bash(env) == str(shell)


def test_only_the_launcher_on_path_means_no_posix_shell(tmp_path, monkeypatch):
    """A host with nothing but the launcher has no POSIX shell — the callers
    then skip, rather than running a command the launcher will swallow."""
    monkeypatch.setattr(posix_shell, "IS_WINDOWS", True)
    root = tmp_path / "Windows"
    stub = _make(root / "System32" / "bash.exe")
    env = {"SystemRoot": str(root), "windir": str(root), "PATH": str(stub.parent)}
    assert posix_shell.is_wsl_stub(stub, env)
    assert posix_shell.find_posix_bash(env) is None


def test_require_raises_where_find_returns_none(tmp_path, monkeypatch):
    """``require_posix_bash`` is the raising form, for the wrapper script whose
    shebang has to name a shell."""
    monkeypatch.setattr(posix_shell, "IS_WINDOWS", True)
    root = tmp_path / "Windows"
    _make(root / "System32" / "bash.exe")
    env = {"SystemRoot": str(root), "windir": str(root), "PATH": str(root / "System32")}
    with pytest.raises(FileNotFoundError):
        posix_shell.require_posix_bash(env)


def test_a_registry_path_bash_carrying_quotes_is_still_found(tmp_path, monkeypatch):
    """A Windows PATH entry sometimes carries its own quotes; the guard strips
    them instead of looking for a directory literally named ``"C:\\dir"``."""
    monkeypatch.setattr(posix_shell, "IS_WINDOWS", True)
    git_dir = tmp_path / "Git" / "usr" / "bin"
    shell = _make(git_dir / "bash.exe")
    env = {
        "SystemRoot": str(tmp_path / "Windows"),
        "windir": str(tmp_path / "Windows"),
        "PATH": os.pathsep.join([f'"{git_dir}"', ""]),
    }
    assert posix_shell.find_posix_bash(env) == str(shell)


#: Every caller that has to know whether this machine has a POSIX shell.
#: A new one belongs in this list — the case below fails until it does, which
#: is the point: the defect was eight copies of the same wrong question.
CALL_SITES = (
    "src/claude_launcher/cflow2/runtime.py",
    "tests/_proc_tree.py",
    "tests/test_beads_dolt_backup_restore.py",
    "tests/test_clipty_shutdown_hangup.py",
    "tests/test_cflow2_coordinator_picker.py",
    "tests/test_cflow2_shell.py",
    "tests/test_install_freethreaded.py",
    "tests/test_merge_ready.py",
    "tests/test_proc_tree.py",
)


@pytest.mark.parametrize("relative", CALL_SITES)
def test_no_call_site_asks_shutil_which_for_bash(relative):
    """``shutil.which("bash")`` is the wrong question on Windows; every caller
    routes through :mod:`claude_launcher.posix_shell` instead."""
    text = (REPO / relative).read_text(encoding="utf-8")
    assert not re.search(r"shutil\.which\(\s*[\"']bash[\"']", text), (
        f"{relative} still asks shutil.which for bash — use posix_shell")


def test_the_guard_is_the_only_place_that_names_the_launcher():
    """The stub paths live in one module: a caller that hard-codes
    ``System32\\bash.exe`` would drift from this list the next time Windows
    moves it."""
    hits = []
    for path in (REPO / "src").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "bash.exe" in text and path.name != "posix_shell.py":
            hits.append(str(path.relative_to(REPO)))
    assert hits == [], f"bash.exe named outside posix_shell.py: {hits}"


#: The production caller: a string step command on Windows.
def test_a_stub_only_path_leaves_the_step_command_on_the_platform_shell(
        tmp_path, monkeypatch):
    """The one product-code caller, measured with the launcher and nothing else.

    Before this guard, ``shell_command`` took the launcher for a shell and ran
    ``[C:\\Windows\\System32\\bash.exe, "-c", command]``; the launcher answered
    with an install notice and exit 1, so a step that would have run under
    ``cmd`` failed instead. The guard finds no POSIX shell there and returns
    ``shell=True`` — the behaviour the step had before any bash was involved,
    which is the outcome a machine with no POSIX shell is supposed to get
    (:func:`cflow2.runtime.shell_command`). No existing pass becomes a failure;
    a run that could not work stops pretending it did.
    """
    from claude_launcher.cflow2 import runtime

    root = tmp_path / "Windows"
    stub_dir = root / "System32"
    stub = _make(stub_dir / "bash.exe")
    monkeypatch.setattr(posix_shell, "IS_WINDOWS", True)
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt", environ=os.environ))
    monkeypatch.setenv("SystemRoot", str(root))
    monkeypatch.setenv("windir", str(root))
    monkeypatch.setenv("PATH", str(stub_dir))
    monkeypatch.delenv(runtime.SHELL_ENV, raising=False)

    command, shell = runtime.shell_command("echo hi")
    assert command == "echo hi"
    assert shell is True
    assert str(stub) not in str(command)


def test_the_caller_without_an_env_is_the_request_not_the_process(
        tmp_path, monkeypatch):
    """A daemon serves many sessions: with no ``env`` given, the shell is chosen
    by the caller's ``PATH``, not by the daemon's own (claunch-5d0ni.1).

    ``cflow2.runtime.shell_command`` reads its override through
    ``request_context.getenv(SHELL_ENV)`` with the comment "in the daemon it
    comes from the request, not from the daemon's environment", and then calls
    :func:`posix_shell.find_posix_bash` with no ``env``. Read straight from
    ``os.environ`` that call answered with the daemon's PATH instead — a
    session's step found whichever bash the daemon happened to have.
    """
    from claude_launcher import request_context as rc

    monkeypatch.setattr(posix_shell, "IS_WINDOWS", True)
    root = tmp_path / "Windows"
    stub_dir = root / "System32"
    _make(stub_dir / "bash.exe")
    caller_dir = tmp_path / "caller" / "bin"
    caller_shell = _make(caller_dir / "bash.exe")
    daemon_dir = tmp_path / "daemon" / "bin"
    daemon_shell = _make(daemon_dir / "bash.exe")

    # The daemon's own process PATH: a *different* shell.
    monkeypatch.setenv("SystemRoot", str(root))
    monkeypatch.setenv("windir", str(root))
    monkeypatch.setenv("PATH", os.pathsep.join([str(stub_dir), str(daemon_dir)]))

    rc.set_mode(rc.DAEMON)
    try:
        ctx = rc.RequestContext(
            session="s-a", cwd=str(tmp_path), connection_id="conn-s-a",
            env={"SystemRoot": str(root), "windir": str(root),
                 "PATH": os.pathsep.join([str(stub_dir), str(caller_dir)])})
        with rc.bind(ctx):
            assert posix_shell.find_posix_bash() == str(caller_shell)
            assert posix_shell.stub_directories() == posix_shell.stub_directories(
                ctx.env)
    finally:
        rc.set_mode(rc.PROCESS)

    # An explicit env still wins over the bound request.
    with rc.bind(ctx):
        assert posix_shell.find_posix_bash({"PATH": str(daemon_dir),
                                           "SystemRoot": str(root)}) == str(daemon_shell)


def test_a_stub_before_the_real_shell_runs_the_real_shell(
        tmp_path, monkeypatch):
    """With the launcher first and Git for Windows after, the step command goes
    to the shell that runs it — the case that was broken and the case that must
    keep working."""
    from claude_launcher.cflow2 import runtime

    root = tmp_path / "Windows"
    stub_dir = root / "System32"
    stub = _make(stub_dir / "bash.exe")
    git_dir = tmp_path / "Git" / "usr" / "bin"
    shell = _make(git_dir / "bash.exe")
    monkeypatch.setattr(posix_shell, "IS_WINDOWS", True)
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt", environ=os.environ))
    monkeypatch.setenv("SystemRoot", str(root))
    monkeypatch.setenv("windir", str(root))
    monkeypatch.setenv("PATH", os.pathsep.join([str(stub_dir), str(git_dir)]))
    monkeypatch.delenv(runtime.SHELL_ENV, raising=False)

    command, shell_used = runtime.shell_command("echo hi")
    assert command == [str(shell), "-c", "echo hi"]
    assert shell_used is False
    assert str(stub) not in command

