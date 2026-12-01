"""Per-instance manifests: what a named daemon instance shares and what it owns.

A named instance (``claunch -L NAME`` / ``CLAUNCH_DAEMON=NAME``) always owns its
runtime state directory (:func:`paths.daemon_dir`), but by default it shares
everything else with the default daemon: the launcher home (profiles, global
workflows, the sync merge base) and the config file inside it
(``<home>/.claunch.yaml``). Isolating those used to mean exporting
``CLAUDE_LAUNCHER_HOME`` by hand in every shell that talks to the instance —
miss one and the command silently reads the shared set.

The manifest writes that choice down once, next to the instance's state::

    <base home>/daemons/<name>/instance.yaml

    home: ~/.claude-launcher-team     # omitted = share the base home
    port: 8390                        # omitted = ephemeral port

The config file is always the one inside the home, so a manifest that moves
the home moves the config file with it. There is no ``config:`` key: a config
file named apart from its home let a process hold one instance's config under
another's home (claunch-edy0w) and let a script that isolated only the home
write the real config file.

:func:`apply` turns it into the environment variables the rest of the launcher
already resolves every path through, so ``config.launcher_home()`` and
``config.sync_file()`` need no knowledge of instances. It runs at the two
entry points (the CLI after ``-L``, the daemon after ``--name``) and, because
spawned daemons and sessions inherit the environment, once per process tree.

The *base home* is the home in effect before any manifest applied — the one
the manifest is found in. The instance's state directory stays under it (see
:func:`paths.daemon_dir`), so ``daemon restart --all`` and ``daemon instance
ls`` still see every instance from a plain shell.

The manifest's values win over the variables already in the environment: the
base home itself is read from ``CLAUDE_LAUNCHER_HOME``, so an "environment
wins" rule would make the manifest dead for anyone who runs with a custom base
home. To change an instance's home, edit its manifest.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from .. import atomic, config, git_identity
from . import paths

MANIFEST_NAME = "instance.yaml"

#: Name of the instance whose manifest this process tree applied.
APPLIED_ENV = "CLAUNCH_INSTANCE_APPLIED"
#: The launcher home before the manifest replaced it (where manifests live).
BASE_ENV = paths.INSTANCE_BASE_ENV
#: JSON ``{var: previous value or null}`` so a switch to another instance
#: (``restart --all``, ``claunch -L other`` from inside an instance's session)
#: can put the environment back before applying the next manifest.
PREV_ENV = "CLAUNCH_INSTANCE_PREV"
#: The port a named instance binds. Read by the daemon only; its sessions are
#: launched without it (see ``daemon.harness``).
PORT_ENV = "CLAUNCH_DAEMON_PORT"

#: Manifest key -> the environment variable it sets.
_KEY_ENV = {
    "home": config.LAUNCHER_HOME_ENV,
    "port": PORT_ENV,
}

#: Every variable :func:`apply` may set -- what a caller that switches
#: instances in-process saves and restores.
ENV_VARS = (APPLIED_ENV, BASE_ENV, PREV_ENV, *_KEY_ENV.values())

#: The variables that say which daemon instance a process tree belongs to:
#: the instance name, the port it binds and the manifest's bookkeeping. A
#: command the daemon runs for a session (a cflow restart, a v2 probe) must
#: not inherit them from the daemon as they are -- see :func:`engine_env`.
IDENTITY_ENV = (paths.INSTANCE_ENV, PORT_ENV, APPLIED_ENV, PREV_ENV, BASE_ENV)

#: Variables the daemon's *interpreter* was started with, which a child must
#: not inherit. ``PYTHON_GIL=0`` is how a free-threading build turns the GIL
#: off, and a plain (GIL) CPython refuses it during preinit -- before any of
#: our code runs, so the child cannot recover and no handler of ours can
#: report it. A ``claunch`` installed from the ordinary tool venv therefore
#: dies the moment it inherits the daemon's setting (claunch-t9xko: under a
#: daemon started by the free-threading wrapper, every session's ``claunch``,
#: the CLI tab's shell and the engine's own probes died with ``Fatal Python
#: error: config_read_gil``). The daemon keeps its setting; children get the
#: interpreter they were installed with.
INTERPRETER_ONLY_ENV = ("PYTHON_GIL",)


def engine_env(env: Dict[str, str], instance: Optional[str],
               cwd: Optional[str] = None) -> Dict[str, str]:
    """``env`` for a command the cflow engine runs on a session's behalf.

    The daemon's own identity (:data:`IDENTITY_ENV`) is taken out, and the
    variables its manifest moved (launcher home, config, port) go back to
    what they were before it applied (``PREV_ENV``). Then the session's
    instance is given explicitly: ``CLAUNCH_DAEMON=<instance>`` for a named
    one, nothing for the default one. A ``claunch`` inside the command applies
    that instance's manifest itself (``cli.main``), as it does in the
    session's terminal; it never sees the daemon's port.

    Inheriting the variables let a restart run by the wrong daemon start a
    dev server -- and every session that server later spawned -- on that
    daemon (claunch-7iub9: ``CLAUNCH_DAEMON=kimyori`` under a run driven from
    the default daemon).

    The command also gets a commit identity when the environment resolves
    none (:func:`claude_launcher.git_identity.ensure_git_identity`): the
    daemon starts without ``GIT_CONFIG_GLOBAL``, so a probe that writes a
    commit object -- ``tools/merge_ready.py`` leaving the landing preview ref
    -- died with ``Author identity unknown`` (claunch-hq7aw). A configured
    identity is left exactly as it is; this fills an absence, it never
    chooses an author for a session.

    ``cwd`` is the directory the command will run in, when the caller knows
    it: a repository that keeps its identity only in ``.git/config`` must
    answer yes there (claunch-hq7aw.1). Omitted, the identity question is
    answered in this process's directory, as before.
    """
    out = dict(env)
    raw = out.get(PREV_ENV)
    if raw:
        try:
            prev = json.loads(raw)
        except ValueError:
            prev = None
        if isinstance(prev, dict):
            for var, value in prev.items():
                if value is None:
                    out.pop(str(var), None)
                else:
                    out[str(var)] = str(value)
    for var in IDENTITY_ENV:
        out.pop(var, None)
    # The daemon's interpreter configuration stays with the daemon: a probe
    # that inherited it never started at all (see INTERPRETER_ONLY_ENV).
    for var in INTERPRETER_ONLY_ENV:
        out.pop(var, None)
    if instance:
        out[paths.INSTANCE_ENV] = instance
    git_identity.ensure_git_identity(out, cwd=str(cwd or ""))
    return out


class InstanceManifestError(Exception):
    """A manifest that cannot be read or would break isolation."""


@dataclass
class Manifest:
    name: str
    path: Path
    home: Optional[Path] = None
    port: Optional[int] = None

    def env(self) -> Dict[str, str]:
        out = {}
        if self.home is not None:
            out[_KEY_ENV["home"]] = str(self.home)
        if self.port is not None:
            out[_KEY_ENV["port"]] = str(self.port)
        return out

    def to_doc(self) -> dict:
        doc = {}
        if self.home is not None:
            doc["home"] = str(self.home)
        if self.port is not None:
            doc["port"] = self.port
        return doc


def manifest_path(name: str) -> Path:
    return paths.base_home() / "daemons" / paths.validate_instance(name) / MANIFEST_NAME


def _as_path(value, key: str, where: Path) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise InstanceManifestError(f"{where}: '{key}' must be a non-empty path")
    p = Path(value.strip()).expanduser()
    if not p.is_absolute():
        raise InstanceManifestError(
            f"{where}: '{key}' must be an absolute path (or start with ~), got {value!r}"
        )
    return p


def _as_port(value, where: Path) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise InstanceManifestError(f"{where}: 'port' must be an integer 1-65535, got {value!r}")
    return value


def parse(name: str, path: Path, doc) -> Manifest:
    if doc is None:
        doc = {}
    if not isinstance(doc, dict):
        raise InstanceManifestError(f"{path}: expected a mapping")
    if "config" in doc:
        raise InstanceManifestError(
            f"{path}: 'config' is no longer supported -- the config file is "
            f"<home>/{config.CONFIG_NAME}; copy the file there and remove the key"
        )
    unknown = sorted(set(doc) - set(_KEY_ENV))
    if unknown:
        raise InstanceManifestError(
            f"{path}: unknown key(s) {', '.join(unknown)} (allowed: home, port)"
        )
    m = Manifest(name=name, path=path)
    if doc.get("home") is not None:
        m.home = _as_path(doc["home"], "home", path)
    if doc.get("port") is not None:
        m.port = _as_port(doc["port"], path)
    return m


def load(name: str) -> Optional[Manifest]:
    """The manifest of instance ``name``, or None when it has none."""
    if not name:
        return None
    path = manifest_path(name)
    if not path.is_file():
        return None
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise InstanceManifestError(f"{path}: cannot read manifest: {exc}") from exc
    return parse(name, path, doc)


def all_manifests() -> List[Manifest]:
    out = []
    root = paths.base_home() / "daemons"
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if not (d / MANIFEST_NAME).is_file():
            continue
        try:
            paths.validate_instance(d.name)
        except ValueError:
            continue
        m = load(d.name)
        if m is not None:
            out.append(m)
    return out


def _same(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))


def check_conflicts(m: Manifest) -> None:
    """Refuse a manifest whose home is another instance's home.

    Two instances on one home would share profiles and the sync merge base —
    exactly what declaring a home was meant to prevent — without either
    manifest saying so.
    """
    if m.home is None:
        return
    for other in all_manifests():
        if other.name == m.name or other.home is None:
            continue
        if _same(other.home, m.home):
            raise InstanceManifestError(
                f"instance {m.name!r}: home {m.home} is already the home of "
                f"instance {other.name!r} ({other.path})"
            )


def _undo() -> None:
    """Restore the variables a previously applied manifest replaced."""
    raw = os.environ.pop(PREV_ENV, None)  # mcp-env: process-global instance selection at process start
    os.environ.pop(APPLIED_ENV, None)  # mcp-env: process-global instance selection at process start
    os.environ.pop(BASE_ENV, None)  # mcp-env: process-global instance selection at process start
    if not raw:
        return
    try:
        prev = json.loads(raw)
    except ValueError:
        return
    for var, value in prev.items():
        if value is None:
            os.environ.pop(var, None)  # mcp-env: process-global instance selection at process start
        else:
            os.environ[var] = value  # mcp-env: process-global instance selection at process start


def apply() -> Optional[Manifest]:
    """Apply the active instance's manifest to ``os.environ`` (idempotent).

    Returns the manifest applied, or None. A process tree that already applied
    this instance's manifest (a daemon started by the CLI, a session started by
    that daemon) is left as it is; one that applied another instance's first
    has it undone. Raises :class:`InstanceManifestError` on a bad manifest.
    """
    name = paths.instance()
    applied = os.environ.get(APPLIED_ENV)  # mcp-env: process-global instance selection at process start
    if applied is not None:
        if applied == name:
            return None
        _undo()
    m = load(name)
    if m is None:
        return None
    check_conflicts(m)
    base = str(config.launcher_home())
    prev = {}
    for var, value in m.env().items():
        prev[var] = os.environ.get(var)  # mcp-env: process-global instance selection at process start
        os.environ[var] = value  # mcp-env: process-global instance selection at process start
    os.environ[PREV_ENV] = json.dumps(prev)  # mcp-env: process-global instance selection at process start
    os.environ[BASE_ENV] = base  # mcp-env: process-global instance selection at process start
    os.environ[APPLIED_ENV] = name  # mcp-env: process-global instance selection at process start
    return m


def pinned_port() -> Optional[int]:
    """The port the active instance's manifest pins, read from the file.

    The daemon's fallback when :data:`PORT_ENV` is missing although the
    manifest names a port. :func:`apply` skips a process tree that already
    applied this instance, and a session's shell is such a tree started
    without the port (``daemon.harness``) -- so a daemon started from it
    (``claunch daemon restart --all`` typed in a session) would otherwise
    come up on an ephemeral port.
    """
    m = load(paths.instance())
    return m.port if m is not None else None


def write(m: Manifest) -> None:
    m.path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(m.to_doc(), sort_keys=False, allow_unicode=True) if m.to_doc() else "{}\n"
    with atomic.scratch(m.path) as tmp:
        tmp.write_text(text, encoding="utf-8")
        atomic.replace(tmp, m.path)
