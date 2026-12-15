"""The Windows ReFS block-clone engine: ``cow-worktree.ps1 -Engine``.

Only the cow and full_copy methods run it; git mode never starts
PowerShell. The script's contract (its header has the same text):

* in: ``-Engine -RequestFile <file>``, the file holding
  ``{"source", "destination", "exclude", "parallelism", "cache_dir"}``
  (UTF-8 JSON);
* out: progress on stderr, then one JSON line on stdout:
  ``{"total", "cow", "fallback", "errors", "error", "junctions", "file_links",
  "skipped", "cache_hit"}``;
* exit 0 when the copy ran, 2 for a bad request or an enumeration error.

``file_links`` maps each file reparse point the engine met (a file
symlink, a deduplicated file, a cloud placeholder, ...) to its reparse tag,
read from the directory entry without opening the file (0 if unread). The
engine never opens or copies those entries (claunch-83xc9).

The C# engine is compiled once into ``<cache_dir>/cow-engine-<key>.dll``
(key = sha256 of the C# source, the PowerShell edition/version and the .NET
version) and loaded from there afterwards; ``cache_hit`` says which
happened. :func:`default_cache_dir` is ``<launcher home>/cache/clone-engine``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCRIPT = "cow-worktree.ps1"
SCRIPT_PATH = Path(__file__).with_name(SCRIPT)


class EngineError(Exception):
    """The engine could not start, crashed or reported an error."""


@dataclass
class EngineReport:
    total: int = 0
    cow: int = 0
    fallback: int = 0
    errors: int = 0
    error: str | None = None
    junctions: dict[str, str] = field(default_factory=dict)
    file_links: dict[str, int] = field(default_factory=dict)  # rel -> reparse tag
    skipped: list[str] = field(default_factory=list)
    cache_hit: bool = False  # the compiled engine came from the DLL cache

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "EngineReport":
        return cls(
            total=int(data.get("total") or 0), cow=int(data.get("cow") or 0),
            fallback=int(data.get("fallback") or 0), errors=int(data.get("errors") or 0),
            error=data.get("error") or None,
            junctions={str(k): str(v) for k, v in (data.get("junctions") or {}).items()},
            file_links={str(k): _tag(v) for k, v in (data.get("file_links") or {}).items()},
            skipped=[str(s) for s in (data.get("skipped") or [])],
            cache_hit=data.get("cache_hit") is True,
        )


def _tag(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def default_cache_dir() -> Path:
    from ..config import launcher_home

    return launcher_home() / "cache" / "clone-engine"


def find_pwsh() -> str:
    """PowerShell 7 if it is on PATH, else Windows PowerShell."""
    return shutil.which("pwsh") or shutil.which("powershell") or "pwsh"


def argv(script: Path, request_file: Path, pwsh: str | None = None) -> list[str]:
    return [pwsh or find_pwsh(), "-NoProfile", "-NonInteractive", "-File", str(script),
            "-Engine", "-RequestFile", str(request_file)]


def parse_output(stdout: str) -> dict[str, Any] | None:
    """The engine's result: the last stdout line that is a JSON object."""
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
            except ValueError:
                return None
            return data if isinstance(data, dict) else None
    return None


def run(source: Path, dest: Path, exclude: list[str], request_file: Path, *,
        cache_dir: Path | None = None, parallelism: int = 16, pwsh: str | None = None,
        script: Path = SCRIPT_PATH) -> EngineReport:
    """Copy ``source``'s working tree into ``dest`` (created if missing) with
    the engine; its progress goes to this process's stderr. Raises
    :class:`EngineError` when the engine did not run to the end; per-file
    copy failures are counted in ``errors`` instead."""
    cache = cache_dir if cache_dir is not None else default_cache_dir()
    request_file.parent.mkdir(parents=True, exist_ok=True)
    request_file.write_text(json.dumps({"source": str(source), "destination": str(dest),
                                        "exclude": list(exclude), "parallelism": parallelism,
                                        "cache_dir": str(cache)},
                                       ensure_ascii=False), encoding="utf-8")
    try:
        sys.stderr.fileno()
        err, capture_err = sys.stderr, False
    except (AttributeError, OSError, ValueError):
        err, capture_err = subprocess.PIPE, True
    sys.stderr.flush()
    try:
        done = subprocess.run(argv(script, request_file, pwsh), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=err, text=True, encoding="utf-8",
                              errors="replace")
    except OSError as e:
        raise EngineError(f"could not start PowerShell ({pwsh or find_pwsh()}): {e}") from e
    finally:
        request_file.unlink(missing_ok=True)
    if capture_err and done.stderr:
        sys.stderr.write(done.stderr)
    data = parse_output(done.stdout or "")
    if data is None:
        tail = (done.stdout or "").strip().splitlines()[-3:]
        raise EngineError(f"{SCRIPT} exited {done.returncode} without a result"
                          + (f": {' | '.join(tail)}" if tail else ""))
    report = EngineReport.from_json(data)
    if done.returncode != 0 or report.error:
        raise EngineError(f"{SCRIPT} exited {done.returncode}: {report.error or 'no error message'}")
    return report
