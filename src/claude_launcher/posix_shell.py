"""The ``bash`` a caller gets is a POSIX shell, not Windows' WSL launcher.

``shutil.which("bash")`` answers "is a file with that name on PATH", which is
not the question every caller means. On Windows ``C:\\Windows\\System32\\bash.exe``
is a file with that name and it is *not* a shell: it starts the Windows
Subsystem for Linux, and on a machine with no distribution installed it prints
an install notice (in UTF-16LE, so a UTF-8 reader sees mojibake) and exits 1
without running the command. ``%LOCALAPPDATA%\\Microsoft\\WindowsApps\\bash.exe``
is the same thing as a Store app execution alias.

A caller that took one of those as its POSIX shell ran its command into that
notice and read the notice as the command's answer. Measured on the pool worker
``horde-uba-1`` (claunch-5d0ni): four gate cases and three ``test_cflow2_shell``
cases failed with the last line of their output being the WSL notice, and
``tests/test_merge_ready.py`` read that line as its own ``exit: 1``.

:func:`find_posix_bash` is the one guard. It scans PATH in order and skips the
WSL launcher, so a machine with the launcher earlier on PATH than Git for
Windows still finds the shell. It decides by path, not by running the
candidate: a probe would cost a subprocess per call and the launcher's failure
mode (a missing optional Windows component) is a property of where the file
lives.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Iterator, Mapping, Optional

from claude_launcher import request_context

#: The environment names a Windows installation keeps its own directory under.
ROOT_ENVS = ("SystemRoot", "windir")

#: Where Windows keeps the WSL launcher, relative to :data:`ROOT_ENVS`.
STUB_DIRS = (("System32",), ("SysWOW64",))

#: The Store's app execution aliases, relative to ``LOCALAPPDATA``.
APPS_ALIAS_DIR = ("Microsoft", "WindowsApps")

#: The file names a ``bash`` is found under on Windows, in the order
#: ``CreateProcess`` would try them.
WINDOWS_NAMES = ("bash.exe", "bash")

#: Whether this host is Windows. Tests patch this seam instead of ``os.name``:
#: changing ``os.name`` makes :class:`pathlib.Path` build the other platform's
#: concrete class, which raises on this host.
IS_WINDOWS = os.name == "nt"


def _key(path: "os.PathLike[str] | str") -> str:
    """A path in the form two paths are compared in on this host: absolute,
    normalised, and case-folded where the filesystem is case-insensitive."""
    return os.path.normcase(os.path.abspath(str(path)))


def _windows_root(env: Mapping[str, str]) -> str:
    for name in ROOT_ENVS:
        value = env.get(name)
        if value:
            return value
    return r"C:\Windows"


def stub_directories(env: Optional[Mapping[str, str]] = None) -> tuple[str, ...]:
    """Every directory whose ``bash`` is the WSL launcher rather than a shell.

    ``System32`` and ``SysWOW64`` under the Windows directory, and the Store's
    ``WindowsApps`` alias directory. Joined with :func:`_key` for comparison.

    With no ``env`` given the caller's environment is read through
    :func:`request_context.environ_view`, so a daemon serving many sessions
    answers from the request rather than the daemon's own process.
    """
    source = request_context.environ_view() if env is None else env
    root = Path(_windows_root(source))
    dirs = [root.joinpath(*parts) for parts in STUB_DIRS]
    local = source.get("LOCALAPPDATA")
    if local:
        dirs.append(Path(local).joinpath(*APPS_ALIAS_DIR))
    return tuple(_key(part) for part in dirs)


def is_wsl_stub(candidate: "os.PathLike[str] | str",
                env: Optional[Mapping[str, str]] = None) -> bool:
    """Is ``candidate`` the WSL launcher (or its Store alias)? Always False off
    Windows — every ``bash`` there is a shell."""
    if not IS_WINDOWS:
        return False
    return _key(Path(candidate).parent) in stub_directories(env)


def _path_entries(path: str) -> Iterator[str]:
    """The directories of a PATH value, in order, without the quoting a Windows
    PATH sometimes carries and without the empty entries that mean "the current
    directory"."""
    for entry in (path or "").split(os.pathsep):
        entry = entry.strip().strip('"')
        if entry:
            yield entry


def find_posix_bash(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The first ``bash`` on PATH that is a POSIX shell, or ``None``.

    Off Windows this is :func:`shutil.which` unchanged: any ``bash`` there is a
    shell. On Windows every PATH directory is tried in order and the WSL
    launcher is passed over, so a launcher earlier on PATH than Git for Windows
    does not hide the shell behind it.

    As in :func:`stub_directories`, a missing ``env`` is the caller's
    environment from :func:`request_context.environ_view`.
    """
    source = request_context.environ_view() if env is None else env
    path = source.get("PATH", "")
    if not IS_WINDOWS:
        return shutil.which("bash", path=path)
    for entry in _path_entries(path):
        for name in WINDOWS_NAMES:
            candidate = os.path.join(entry, name)
            if not os.path.isfile(candidate):
                continue
            if is_wsl_stub(candidate, source):
                continue
            return candidate
    return None


def require_posix_bash(env: Optional[Mapping[str, str]] = None) -> str:
    """:func:`find_posix_bash`, raising where a caller cannot continue without
    one (a wrapper script whose shebang has to name the shell)."""
    found = find_posix_bash(env)
    if found is None:
        raise FileNotFoundError("no POSIX shell (bash) on PATH")
    return found
