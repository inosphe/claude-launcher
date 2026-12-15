"""The planner machine token a daemon keeps for itself (claunch-vmll8).

gds6 asks a client on another host for ``Authorization: Bearer <token>``
(gds6-dypt, contract dypt-1). Until this module the only sources were the
calling process's environment -- :data:`planner_http.TOKEN_ENV` and
:data:`planner_http.TOKEN_FILE_ENV` -- so a host with several daemons
(one per instance, ``daemon/paths.py``) could not give each its own token,
and a token file in the home directory was read by nobody unless a person
exported the variable into every session.

Each daemon now keeps one token in its own state directory::

    <daemon dir>/secrets/planner-token      (directory 0700, file 0600)

Sessions and workflows the daemon starts inherit the daemon's instance
variables, so :func:`daemon.paths.daemon_dir` resolves to the same
directory inside them and :func:`planner_http.auth_headers` reads the same
file. Precedence (:func:`resolve`): ``CLAUNCH_PLANNER_TOKEN`` >
``CLAUNCH_PLANNER_TOKEN_FILE`` > the stored value.

The value itself never leaves this module except as a request header:
:func:`state` answers a masked form (:func:`mask`) and the source that
wins, and every error message names the file, never its contents.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple

from claude_launcher import request_context

TOKEN_ENV = "CLAUNCH_PLANNER_TOKEN"
TOKEN_FILE_ENV = "CLAUNCH_PLANNER_TOKEN_FILE"

#: Sources, in the order they win.
SOURCE_ENV = "env"
SOURCE_FILE_ENV = "file_env"
SOURCE_STORED = "stored"

#: Longest token accepted from the settings page. gds6 machine tokens are a
#: few dozen characters; the cap only stops a pasted document.
MAX_LEN = 4096


class TokenError(ValueError):
    """A token source is set but unusable (unreadable, empty, holds
    whitespace) -- a setup error, never sent as an anonymous call."""


def stored_path() -> Path:
    """``<daemon dir>/secrets/planner-token`` for the active instance."""
    from .daemon import paths

    return paths.daemon_dir() / "secrets" / "planner-token"


def mask(token: str) -> str:
    """A form of ``token`` safe to show: its length and last four
    characters (none of it when it is 12 characters or shorter)."""
    token = str(token or "")
    if not token:
        return ""
    if len(token) <= 12:
        return f"•••• ({len(token)} chars)"
    return f"••••{token[-4:]} ({len(token)} chars)"


def check(token: str) -> str:
    """``token`` trimmed, or :class:`TokenError` when dypt-1 refuses it:
    empty, holding whitespace or a line break, or not printable ASCII."""
    value = str(token if token is not None else "").strip()
    if not value:
        raise TokenError("the planner token is empty")
    if any(c.isspace() for c in value):
        # dypt-1 clarification: trimmed, a token holds no whitespace or line
        # break (gds6-worker exits 64, the gds6 server refuses to start).
        raise TokenError("the planner token holds whitespace or spans more than one line")
    if len(value) > MAX_LEN:
        raise TokenError(f"the planner token is longer than {MAX_LEN} characters")
    if not all(33 <= ord(c) <= 126 for c in value):
        raise TokenError("the planner token holds characters outside printable ASCII")
    return value


def _read(path: Path, label: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            value = fh.read().strip()
    except OSError as exc:
        raise TokenError(f"{label}={path}: {exc.strerror or exc}") from None
    if not value:
        raise TokenError(f"{label}={path}: the file is empty")
    return value


def read_stored(path: Optional[Path] = None) -> str:
    """The stored token, ``""`` when no file exists. A file that exists but
    cannot be read, or is empty, is :class:`TokenError`."""
    path = stored_path() if path is None else path
    if not path.exists():
        return ""
    return _read(path, "stored planner token")


def resolve(environ: Optional[Mapping[str, str]] = None,
            path: Optional[Path] = None) -> Tuple[str, str]:
    """``(token, source)``: the token that wins and where it came from
    (:data:`SOURCE_ENV`, :data:`SOURCE_FILE_ENV`, :data:`SOURCE_STORED`),
    or ``("", "")`` when no source is set. The winning value is checked
    against dypt-1 (:func:`check`); a lower source is not read at all."""
    env = request_context.environ_view() if environ is None else environ
    token = str(env.get(TOKEN_ENV) or "").strip()
    if token:
        return check(token), SOURCE_ENV
    file_env = str(env.get(TOKEN_FILE_ENV) or "").strip()
    if file_env:
        return check(_read(Path(file_env), TOKEN_FILE_ENV)), SOURCE_FILE_ENV
    stored = read_stored(path)
    if stored:
        return check(stored), SOURCE_STORED
    return "", ""


def save(token: str, path: Optional[Path] = None) -> Path:
    """Write ``token`` (checked, trimmed) to the stored file: the directory
    0700, the file 0600 from its creation (a temporary file in the same
    directory, renamed over the old one)."""
    value = check(token)
    path = stored_path() if path is None else path
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=".planner-token.", dir=str(path.parent))
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value + "\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)
    return path


def clear(path: Optional[Path] = None) -> bool:
    """Remove the stored file; whether there was one."""
    path = stored_path() if path is None else path
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def state(environ: Optional[Mapping[str, str]] = None,
          path: Optional[Path] = None) -> Dict[str, object]:
    """What the settings page shows: every source with whether it is set
    and a masked value, which one wins, and any error -- never a token."""
    env = request_context.environ_view() if environ is None else environ
    path = stored_path() if path is None else path
    out: Dict[str, object] = {"path": str(path), "winner": "", "error": ""}

    def entry(read) -> Dict[str, object]:
        try:
            value = read()
        except TokenError as exc:
            return {"set": True, "masked": "", "error": str(exc)}
        if not value:
            return {"set": False, "masked": "", "error": ""}
        try:
            check(value)
        except TokenError as exc:
            return {"set": True, "masked": "", "error": str(exc)}
        return {"set": True, "masked": mask(value), "error": ""}

    file_env = str(env.get(TOKEN_FILE_ENV) or "").strip()
    out["sources"] = {
        SOURCE_ENV: entry(lambda: str(env.get(TOKEN_ENV) or "").strip()),
        SOURCE_FILE_ENV: {**entry(lambda: _read(Path(file_env), TOKEN_FILE_ENV)
                                  if file_env else ""), "file": file_env},
        SOURCE_STORED: entry(lambda: read_stored(path)),
    }
    try:
        mode = path.stat().st_mode & 0o777
        out["sources"][SOURCE_STORED]["mode"] = f"{mode:04o}"
    except OSError:
        pass
    for name in (SOURCE_ENV, SOURCE_FILE_ENV, SOURCE_STORED):
        src = out["sources"][name]
        if src["set"]:
            out["winner"] = name
            out["error"] = src["error"]
            break
    return out
