"""Make Claude Code accept a session's directory before it starts there.

Claude Code asks whether a directory is trusted the first time it starts in
it, and a claunch session's terminal cannot answer that dialog: the program
exits before the opening arrives (``Claude Code didn't start because this
folder isn't trusted``, exit code 1). The answer is stored per profile, in
its own ``CLAUDE_CONFIG_DIR``'s ``.claude.json``, under
``projects[<directory>].hasTrustDialogAccepted``.

The daemon checks that answer before spawning a claude session and injects
it when missing (``claunch.new_session``'s launch path), so a worktree cut
for a session does not have to be trusted by hand first. Everything else in
the file -- other projects, other keys of this project, top-level settings --
is kept as it was.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Optional

from .profile import Profile

#: The key Claude Code reads for the workspace trust dialog.
TRUST_KEY = "hasTrustDialogAccepted"

CONFIG_FILENAME = ".claude.json"
PROJECTS_KEY = "projects"


class WorkspaceTrustError(Exception):
    """The profile's ``.claude.json`` cannot be used as a JSON object."""


def config_path(profile: Profile) -> Path:
    return profile.config_dir / CONFIG_FILENAME


def normalize_dir(path: object) -> str:
    """The directory key Claude Code writes: absolute, forward slashes."""
    here = Path(str(path)).expanduser()
    try:
        here = here.resolve()
    except OSError:
        here = here.absolute()
    return here.as_posix()


def _same_dir(left: str, right: str) -> bool:
    a = str(left).replace("\\", "/").rstrip("/")
    b = str(right).replace("\\", "/").rstrip("/")
    if os.name == "nt":
        return a.casefold() == b.casefold()
    return a == b


def _find_key(projects: dict, wanted: str) -> Optional[str]:
    if wanted in projects:
        return wanted
    for key in projects:
        if _same_dir(key, wanted):
            return key
    return None


def _read(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkspaceTrustError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise WorkspaceTrustError(f"{path} does not hold a JSON object")
    return data


def _write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=CONFIG_FILENAME + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        if path.is_file():
            # mkstemp makes the file 0600; keep the mode the file had.
            os.chmod(tmp, path.stat().st_mode & 0o7777)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _projects_of(data: dict, path: Path, *, create: bool) -> Optional[dict]:
    projects = data.get(PROJECTS_KEY)
    if projects is None:
        if not create:
            return None
        projects = {}
        data[PROJECTS_KEY] = projects
    if not isinstance(projects, dict):
        raise WorkspaceTrustError(f"{path}: {PROJECTS_KEY} is not a JSON object")
    return projects


def is_trusted(profile: Profile, cwd: object) -> bool:
    """Whether ``profile`` already records trust for ``cwd``."""
    path = config_path(profile)
    data = _read(path)
    projects = _projects_of(data, path, create=False)
    if projects is None:
        return False
    key = _find_key(projects, normalize_dir(cwd))
    if key is None:
        return False
    entry = projects.get(key)
    return isinstance(entry, dict) and entry.get(TRUST_KEY) is True


def ensure(profile: Profile, cwd: object) -> bool:
    """Inject workspace trust for ``cwd`` into ``profile`` when missing.

    Returns ``True`` when the file was written and ``False`` when the profile
    already trusted the directory. Raises :class:`WorkspaceTrustError` on a
    file that cannot be read or does not have the expected shape, leaving it
    untouched.
    """
    if not str(cwd or "").strip():
        raise WorkspaceTrustError("no working directory to trust")
    path = config_path(profile)
    wanted = normalize_dir(cwd)
    data = _read(path)
    projects = _projects_of(data, path, create=True)
    key = _find_key(projects, wanted) or wanted
    entry = projects.get(key)
    if entry is not None and not isinstance(entry, dict):
        raise WorkspaceTrustError(
            f"{path}: {PROJECTS_KEY}[{key!r}] is not a JSON object"
        )
    if isinstance(entry, dict) and entry.get(TRUST_KEY) is True:
        return False
    if entry is None:
        entry = {}
        projects[key] = entry
    entry[TRUST_KEY] = True
    _write_atomic(path, data)
    return True
