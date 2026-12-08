"""Session-lifetime record of an explicitly selected working checkout.

The session's registered cwd remains the location of its run and board.  This
record identifies the checkout used for work and survives daemon restarts.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional

from .. import atomic
from . import paths


class WorkLocationError(Exception):
    """The recorded working location cannot be trusted or read."""


def _path(session: str) -> Path:
    if (not session or session in (".", "..") or "/" in session or
            "\\" in session or Path(session).name != session):
        raise WorkLocationError("invalid session name")
    return paths.session_dir(session) / "work-location.json"


def read(session: str) -> Optional[dict[str, Any]]:
    """Return the record, or None only when no record has ever been set."""
    path = _path(session)
    try:
        raw = atomic.read_text(path)
    except FileNotFoundError:
        try:
            path.with_suffix(".required").stat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise WorkLocationError(f"cannot inspect work location marker: {exc}") from exc
        raise WorkLocationError(f"saved work location is missing: {path}") from None
    except (OSError, UnicodeError) as exc:
        raise WorkLocationError(f"cannot read {path}: {exc}") from exc
    try:
        record = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise WorkLocationError(f"invalid work location in {path}") from exc
    keys = ("worktree", "repository", "branch", "base", "base_hash", "run_cwd", "board_cwd")
    if (not isinstance(record, dict) or record.get("version") != 1 or
            any(not isinstance(record.get(key), str) or not record[key] for key in keys) or
            ("issue" in record and not isinstance(record["issue"], str)) or
            not isinstance(record.get("board_db"), str) or
            (bool(record.get("issue")) and not record["board_db"]) or
            (record["board_db"] and not os.path.isabs(record["board_db"])) or
            any(not os.path.isabs(record[key]) for key in
                ("worktree", "repository", "run_cwd", "board_cwd"))):
        raise WorkLocationError(f"invalid work location in {path}")
    return record


def write(session: str, record: dict[str, Any]) -> None:
    """Atomically store a location already validated by the caller."""
    path = _path(session)
    if not path.parent.is_dir():
        raise WorkLocationError(f"session storage does not exist: {path.parent}")
    payload = dict(record, version=1)
    keys = ("worktree", "repository", "branch", "base", "base_hash", "run_cwd", "board_cwd")
    if (any(not isinstance(payload.get(key), str) or not payload[key] for key in keys) or
            not isinstance(payload.get("board_db"), str) or
            (bool(payload.get("issue")) and not payload["board_db"]) or
            (payload["board_db"] and not os.path.isabs(payload["board_db"])) or
            any(not os.path.isabs(payload[key]) for key in
                ("worktree", "repository", "run_cwd", "board_cwd"))):
        raise WorkLocationError("work location contains invalid fields")
    # The marker is installed first: interruption or loss of the JSON must
    # fail closed instead of looking like a session that never moved.
    marker = path.with_suffix(".required")
    try:
        with marker.open("x", encoding="utf-8") as stream:
            stream.write("1\n")
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        pass
    fd, temporary = tempfile.mkstemp(prefix=".work-location-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
            stream.write("\n")
        atomic.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def validated(session: str, run_cwd: str) -> Optional[str]:
    """Return the saved checkout, refusing stale or mismatched records."""
    record = read(session)
    if record is None:
        return None
    return validate_record(record, run_cwd)


def validate_record(record: dict[str, Any], run_cwd: str) -> str:
    """Check a record against the current Git checkout without changing it.

    ``run_cwd`` may be the directory the record's run was started in or the
    record's own ``worktree``. The daemon's move carries a session and its run
    slots but does not rewrite this record, so a round that keeps working
    after an approved ``workspace-gate`` move asks from the new directory with
    the same record (claunch-rmzpr); ``work_checkout.approved_move`` accepts
    the same pair for a verify retry."""
    tree, repo = record["worktree"], record["repository"]

    def git(cwd: str, *args: str) -> Optional[str]:
        try:
            result = subprocess.run(["git", "-C", cwd, *args], capture_output=True,
                                    text=True, encoding="utf-8", errors="replace",
                                    timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.stdout.strip() if result.returncode == 0 else None

    def common(cwd: str) -> Optional[str]:
        value = git(cwd, "rev-parse", "--git-common-dir")
        if not value:
            return None
        try:
            return str((Path(cwd) / value).resolve())
        except (OSError, RuntimeError):
            return None

    def norm(value: str) -> str:
        return os.path.normcase(os.path.realpath(value))
    if ((norm(record["run_cwd"]) != norm(run_cwd) and norm(tree) != norm(run_cwd)) or
            not os.path.isdir(tree) or not os.path.isdir(repo) or
            not os.path.isdir(record["board_cwd"]) or
            not os.path.isfile(os.path.join(tree, ".git")) or
            not (root := git(tree, "rev-parse", "--show-toplevel")) or
            norm(root) != norm(tree) or git(tree, "symbolic-ref", "--quiet", "--short", "HEAD") != record["branch"] or
            not (repo_common := common(repo)) or not (tree_common := common(tree)) or
            norm(tree_common) != norm(repo_common)):
        raise WorkLocationError("the saved work location is missing or no longer matches its repository or branch")
    return tree
