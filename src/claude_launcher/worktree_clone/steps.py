"""What happens around the copy: spec junctions and plain_copy (run by
:func:`..clone`), and the post steps runner (run by the caller, which
decides when and for which purpose).

Post step types: ``shell`` (a PowerShell command: Windows PowerShell on
Windows, ``pwsh`` elsewhere, ``sh -c`` without it) and ``npm_install``.
A failing step is a warning unless ``required: true``, which stops the rest.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import links

Log = Callable[[str], None]


# --- spec junctions / plain_copy ---------------------------------------------

def apply_junctions(entries: list[dict[str, Any]], source: Path, dest: Path, log: Log, warn: Log) -> dict[str, str]:
    """Spec ``junctions``: link ``dest/path`` to ``target`` (default: the same
    path in the source). The copy left these paths out. Returns the links
    made, ``{rel: target}``."""
    made: dict[str, str] = {}
    for e in entries:
        rel = str(e["path"])
        raw = e.get("target")
        target = Path(str(raw)) if raw else source / rel
        if not target.is_absolute():
            target = source / target
        if not os.path.lexists(target):
            if not e.get("if_exists"):
                warn(f"junction target missing: {target.as_posix()}")
            continue
        dst = dest / rel
        via = links.link_on_path(dest, str(Path(rel).parent))
        if via is not None:
            warn(f"junction {rel} skipped: {via.as_posix()} is a link, the junction would be made in its target")
            continue
        if os.path.lexists(dst):
            warn(f"junction destination already exists (it should have been left out of the copy): {dst.as_posix()}")
            continue
        if os.name == "nt" and not target.is_dir():
            warn(f"junction target is not a directory (a junction cannot point at a file): {target.as_posix()}")
            continue
        try:
            links.make_dir_link(target, dst)
        except OSError as ex:
            warn(f"junction {rel} -> {target.as_posix()} not made: {ex}")
            continue
        made[rel.replace("\\", "/")] = str(target)
        log(f"  [J] {rel} -> {target}")
    return made


def apply_plain_copy(entries: list[dict[str, Any]], source: Path, dest: Path, log: Log, warn: Log) -> list[str]:
    """Spec ``plain_copy``. Returns the paths copied. A path whose
    destination, or an ancestor of it inside ``dest``, is a link (a junction
    the copy re-created) is skipped with a warning: writing there would
    change the link's target, which is the source or a tree shared with it."""
    done: list[str] = []
    for e in entries:
        rel = str(e["path"])
        src = source / rel
        if not src.exists():
            if not e.get("if_exists"):
                warn(f"plain_copy source missing: {src.as_posix()}")
            continue
        via = links.link_on_path(dest, rel)
        if via is not None:
            warn(f"plain_copy {rel} skipped: {via.as_posix()} is a link, writing would change its target")
            continue
        log(f"  [CP] {rel} (plain copy)")
        try:
            links.copy_plain(src, dest / rel, [str(x) for x in (e.get("exclude") or [])])
        except (OSError, shutil.Error) as ex:
            warn(f"plain_copy {rel} failed: {ex}")
            continue
        done.append(rel.replace("\\", "/"))
    return done


# --- post steps ----------------------------------------------------------------

@dataclass
class StepOutcome:
    index: int
    type: str
    name: str
    status: str  # ok | skipped | failed
    detail: str = ""
    required: bool = False

    def label(self) -> str:
        return f"post_steps[{self.index}] {self.type}" + (f" ({self.name})" if self.name else "")

    def to_json(self) -> dict[str, Any]:
        return {"index": self.index, "type": self.type, "name": self.name, "status": self.status,
                "detail": self.detail, "required": self.required}


def _run(cmd: list[str], cwd: Path) -> tuple[int, str]:
    try:
        done = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
    except OSError as e:
        return -1, str(e)
    return done.returncode, (done.stdout + done.stderr).strip()


def _package_dirs(dest: Path) -> list[Path]:
    found = []
    for d, dirs, files in os.walk(dest):
        dirs[:] = [x for x in dirs if x not in ("node_modules", ".git") and not links.is_link(Path(d) / x)]
        if "package.json" in files:
            found.append(Path(d))
    return sorted(found)


def _npm_install(step: dict[str, Any], source: Path, dest: Path, log: Log) -> tuple[str, str]:
    only_if = step.get("only_if_source_has_node_modules", True)
    todo = [d for d in _package_dirs(dest)
            if not only_if or (source / d.relative_to(dest) / "node_modules").is_dir()]
    if not todo:
        log("  (no node_modules to restore)")
        return "skipped", "no node_modules to restore"
    npm = shutil.which("npm")
    if not npm:
        return "failed", "npm not on PATH"
    bad = []
    for d in todo:
        rel = d.relative_to(dest).as_posix() or "."
        log(f"  [npm] {rel}")
        code, _out = _run([npm, "install", "--silent"], d)
        if code != 0:
            bad.append(f"{rel} (exit {code})")
    return ("failed", "npm install failed in " + ", ".join(bad)) if bad else ("ok", f"{len(todo)} package(s)")


def shell_argv(command: str) -> list[str]:
    """A ``shell`` step's command is PowerShell: Windows PowerShell on
    Windows, ``pwsh`` elsewhere, ``sh -c`` without it."""
    if os.name == "nt":
        return [shutil.which("powershell") or "powershell", "-NoProfile", "-Command", command]
    pwsh = shutil.which("pwsh")
    return [pwsh, "-NoProfile", "-Command", command] if pwsh else ["sh", "-c", command]


def _shell(step: dict[str, Any], source: Path, dest: Path, log: Log) -> tuple[str, str]:
    command = step.get("command")
    if not command:
        return "failed", "shell step without 'command'"
    guard = step.get("only_if_source_has")
    if guard and not (source / str(guard)).exists():
        log(f"  skipped (source has no {guard})")
        return "skipped", f"source has no {guard}"
    cwd = dest / str(step["cwd"]) if step.get("cwd") else dest
    code, out = _run(shell_argv(str(command)), cwd)
    for line in out.splitlines():
        log(f"  {line}")
    return ("ok", "") if code == 0 else ("failed", f"exit {code}")


RUNNERS = {"npm_install": _npm_install, "shell": _shell}


def run_post_steps(steps: list[dict[str, Any]], source: Path, dest: Path,
                   log: Log = lambda s: None) -> list[StepOutcome]:
    """Run the steps in order in ``dest``. A failed step is reported and the
    next one runs; a failed ``required: true`` step stops the rest."""
    out: list[StepOutcome] = []
    for i, step in enumerate(steps):
        kind = str(step["type"])
        name = str(step.get("name") or (step.get("command") if kind == "shell" else "") or "")
        req = step.get("required") is True
        log(f"[post] {kind}" + (f": {name}" if name else ""))
        runner = RUNNERS.get(kind)
        if runner is None:
            status, detail = "failed", f"unknown post step type {kind!r}"
        else:
            try:
                status, detail = runner(step, source, dest, log)
            except OSError as e:
                status, detail = "failed", str(e)
        o = StepOutcome(i, kind, name, status, detail, req)
        out.append(o)
        if status == "failed":
            log(f"  failed: {detail}")
            if req:
                break
    return out
