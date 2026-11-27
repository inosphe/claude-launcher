"""Keep a session's ``claunch`` MCP entry on the configured transport.

``daemon.mcp_transport`` (``stdio`` | ``http``, default ``http``) says how
Claude Code reaches the claunch MCP server (claunch-2tt2r.2, plan decision
d-migrate). The setting is read at each claude spawn: before the daemon
starts claude, :func:`align` rewrites the ``claunch`` entry of the config
files that session will read -- the user-scope ``.claude.json`` of its
profile (or the default one), and every project ``.mcp.json`` from its cwd up
that declares the entry -- to :func:`install.claude_mcp_server_def`.

Claude Code reads its MCP config when it starts, so a running session keeps
the transport it started with until it restarts; switching the setting moves
sessions over one spawn at a time. Rollback is the same switch: set
``stdio`` and the next spawn writes the stdio entry back.

Only an entry claunch wrote is rewritten (:func:`is_ours`): the stdio
``claunch mcp`` command or the HTTP entry with the session header. A file
without a ``claunch`` entry is left alone -- the session was not installed
with claunch there. A file whose entry already matches is not written.

The write is a read-modify-write of a file Claude Code also writes; another
session of the same profile writing between the read and the replace loses
that write. It happens once per file per switch (a matching entry is not
written), and the replace is atomic so a reader never sees half a file.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import List, Optional

log = logging.getLogger(__name__)


def is_ours(entry: object) -> bool:
    """Whether ``entry`` is an entry claunch writes (either transport)."""
    from . import mcp_endpoint

    if not isinstance(entry, dict):
        return False
    if entry.get("type") == "http":
        headers = entry.get("headers")
        return isinstance(headers, dict) and mcp_endpoint.SESSION_HEADER in headers
    command = str(entry.get("command") or "")
    args = [str(a) for a in entry.get("args") or []]
    return (os.path.basename(command) in ("claunch", "claunch.exe", "cmd")
            and args[-1:] == ["mcp"] and (command != "cmd" or "claunch" in args))


def _user_json(sdef) -> Optional[Path]:
    from .. import config, profile as profile_mod

    try:
        if getattr(sdef, "profile", None):
            return profile_mod.require_selector(sdef.profile).config_dir / ".claude.json"
        return config.user_claude_json()
    except Exception:  # noqa: BLE001 -- an unreadable profile is the launch's error
        return None


def config_files(sdef) -> List[Path]:
    """The files :func:`align` looks at for ``sdef``."""
    files: List[Path] = []
    user = _user_json(sdef)
    if user is not None:
        files.append(user)
    cwd = getattr(sdef, "cwd", "") or ""
    if cwd:
        here = Path(cwd).resolve()
        files += [folder / ".mcp.json" for folder in (here, *here.parents)]
    return files


def _read(path: Path) -> Optional[dict]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _replace(path: Path, doc: dict) -> None:
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(doc, indent=2) + "\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def align_file(path: Path, want: dict) -> bool:
    """Set ``path``'s ``claunch`` entry to ``want`` when it is ours and differs."""
    from .. import install

    doc = _read(path)
    servers = doc.get("mcpServers") if doc else None
    if not isinstance(servers, dict):
        return False
    entry = servers.get(install.MCP_NAME)
    if entry == want or not is_ours(entry):
        return False
    servers[install.MCP_NAME] = want
    _replace(path, doc)
    return True


def align(sdef) -> List[str]:
    """Bring ``sdef``'s config files to ``daemon.mcp_transport``; the files written."""
    from .. import install

    want = install.claude_mcp_server_def()
    written: List[str] = []
    for path in config_files(sdef):
        try:
            if align_file(path, want):
                written.append(str(path))
        except OSError:
            log.warning("could not set the claunch MCP entry of %s", path, exc_info=True)
    if written:
        log.info("session %s: claunch MCP entry set to %s in %s", getattr(sdef, "name", "?"),
                 install.configured_transport(), ", ".join(written))
    return written


#: Where :func:`adopted_env` reads a process's environment (Linux procfs).
PROC_ROOT = Path("/proc")


def adopted_env(pid: object, session: str, *, proc_root: Optional[Path] = None) -> Optional[dict]:
    """The env a session the daemon adopted was spawned with, or None.

    A session the PTY host kept across a daemon restart is taken over
    without a spawn (``manager._adopt_begin``), so the daemon never built
    its env and has no ``launch_env`` for the HTTP transport's caller
    context: every ``/mcp`` request from it would be refused with 403. The
    PTY host runs the harness as the direct child it spawned, so the
    process's own initial environment is that env; it is read from
    ``/proc/<pid>/environ`` (procfs, kept in memory, never written).

    It is accepted only when its ``CLAUNCH_SESSION`` is ``session``: a
    recycled pid, or a process that is not this session's, gives None. No
    procfs (macOS) or no permission gives None too, and that session keeps
    the 403 until it is relaunched -- docs/mcp-http-transport.md.
    """
    try:
        number = int(pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    root = Path(proc_root) if proc_root is not None else PROC_ROOT
    try:
        raw = (root / str(number) / "environ").read_bytes()
    except OSError:
        return None
    env = {}
    for item in raw.split(b"\0"):
        if not item or b"=" not in item:
            continue
        key, _, value = item.partition(b"=")
        env[key.decode("utf-8", "surrogateescape")] = value.decode("utf-8", "surrogateescape")
    if env.get("CLAUNCH_SESSION") != session:
        return None
    return env


def session_source(manager):
    """``Endpoint.session_source`` over ``manager``: ``(env, cwd)`` or None.

    The env and cwd the daemon spawned the session with (``_prepare_launch``
    records them) or read back from the process it adopted
    (:func:`adopted_env`): the HTTP transport's caller context
    (claunch-2tt2r.2). A session this daemon has no env for gives None and
    its ``/mcp`` requests are refused with 403.
    """
    def source(name):
        try:
            sess = manager.get(name)
        except Exception:  # noqa: BLE001 -- ManagerError: not ours
            return None
        env = getattr(sess, "launch_env", None)
        if env is None:
            return None
        return env, getattr(sess, "launch_cwd", None) or getattr(sess.sdef, "cwd", "") or ""

    return source
