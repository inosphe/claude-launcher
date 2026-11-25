"""Refuse process-environment and cwd reads in the modules an MCP tool call reaches.

The claunch MCP server is moving from one stdio process per session into the
daemon (claunch-2tt2r, designed in claunch-397do). In one process that serves
many sessions, ``os.environ`` and the working directory belong to the daemon,
not to the caller: a tool that reads ``CLAUNCH_SESSION`` from there acts for
nobody, or for whichever session the daemon was started from. So every such
read in the reached modules goes through :mod:`claude_launcher.request_context`
(its ``session()``, ``getenv()``, ``environ()`` and ``cwd()``), which reads the
process in a stdio server and the request in the daemon.

What it scans
-------------
The set is computed on every run, never listed by hand, so a new MCP module is
covered the day it is imported: the module-level import closure of
``claude_launcher.mcp_server`` plus ONE level of function-level imports from
those modules -- the rule claunch-397do's audit used. Following function-level
imports to the end reaches almost the whole package and stops meaning
anything.

What it refuses
---------------
``os.environ`` (any use), ``os.getenv``, ``os.getcwd``/``os.getcwdb``,
``os.chdir``, ``Path.cwd()``, and ``from os import environ|getenv|getcwd|chdir``.
:mod:`claude_launcher.request_context` itself is the one module that reads the
process, and is exempt.

What passes
-----------
A line marked ``# mcp-env: process-global <reason>`` -- a value that is the
same for every session in one process (the launcher home, the daemon
instance). The reason is required: a marker without one is refused. A marked
line that names a session identity variable (``CLAUNCH_SESSION`` and the other
per-session variables in :data:`IDENTITY_VARS`) is refused whatever the reason
says -- otherwise the marker is a way around the replacement. Every marked
line is printed, so what was let through stays visible.

Exit codes: 0 nothing refused, 1 at least one refusal, 2 the tree could not be
read.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

PKG = "claude_launcher"
ROOT_MODULE = f"{PKG}.mcp_server"
EXEMPT = {f"{PKG}.request_context"}

MARKER = re.compile(r"#\s*mcp-env:\s*process-global\b(?P<reason>.*)$")

#: Variables that name one session (or what one session is allowed). A read of
#: one of these must go through request_context; no marker lets it through.
IDENTITY_VARS = frozenset({
    "CLAUNCH_SESSION", "CLAUNCH_PROJECT", "CLAUNCH_SCRATCH", "CLAUNCH_TEST_DIR",
    "CLAUNCH_PROC_OWNER", "CLAUNCH_CFLOW_RUN", "CLAUNCH_WINDOW",
    "CLAUNCH_WINDOW_ID", "CLAUNCH_WINDOW_KIND", "CLAUNCH_WINDOW_TOKEN",
    "CLAUNCH_OPERATOR_V2", "CLAUNCH_OPERATOR_QA", "CLAUNCH_MCP_TOOLS",
    "CLAUNCH_MCP_TOKEN", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
})

OS_CALLS = {"getenv", "getcwd", "getcwdb", "chdir", "putenv", "unsetenv"}
OS_NAMES = {"environ", "environb"} | OS_CALLS


def _identity_vars() -> Set[str]:
    """IDENTITY_VARS plus session_env's own list, when the package imports."""
    names = set(IDENTITY_VARS)
    try:
        from claude_launcher import session_env  # noqa: WPS433

        names.update(session_env.CLAUNCH_SESSION_ENV)
    except Exception:  # the check must still run on a broken tree
        pass
    return names


# --------------------------------------------------------------- reach set

def module_path(src: Path, mod: str) -> Optional[Path]:
    p = src.joinpath(*mod.split("."))
    if p.with_suffix(".py").is_file():
        return p.with_suffix(".py")
    if (p / "__init__.py").is_file():
        return p / "__init__.py"
    return None


def _resolve(src: Path, cur: str, node: ast.AST) -> List[str]:
    out: List[str] = []
    if isinstance(node, ast.Import):
        out.extend(a.name for a in node.names if a.name.startswith(PKG))
    elif isinstance(node, ast.ImportFrom):
        if node.level:
            parts = cur.split(".")
            path = module_path(src, cur)
            is_pkg = path is not None and path.name == "__init__.py"
            base = parts if is_pkg else parts[:-1]
            base = base[: len(base) - (node.level - 1)]
            mod = ".".join(base + ([node.module] if node.module else []))
        else:
            mod = node.module or ""
            if not mod.startswith(PKG):
                return out
        out.append(mod)
        for alias in node.names:
            sub = f"{mod}.{alias.name}"
            if module_path(src, sub):
                out.append(sub)
    return out


def _toplevel_imports(tree: ast.Module) -> List[ast.AST]:
    out: List[ast.AST] = []

    def walk(body: Iterable[ast.stmt]) -> None:
        for n in body:
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                out.append(n)
            elif isinstance(n, (ast.If, ast.Try)):
                walk(n.body)
                walk(getattr(n, "orelse", []))
                for h in getattr(n, "handlers", []):
                    walk(h.body)
                walk(getattr(n, "finalbody", []))

    walk(tree.body)
    return out


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def reach(src: Path, start: str = ROOT_MODULE) -> Set[str]:
    """Module-level import closure of *start*, plus one level of function imports."""
    seen: Set[str] = set()
    stack = [start]
    while stack:
        mod = stack.pop()
        path = module_path(src, mod)
        if mod in seen or path is None:
            continue
        seen.add(mod)
        parts = mod.split(".")
        stack.extend(".".join(parts[:i]) for i in range(1, len(parts)))
        for n in _toplevel_imports(_parse(path)):
            stack.extend(_resolve(src, mod, n))
    extra: Set[str] = set()
    for mod in seen:
        tree = _parse(module_path(src, mod))
        top = {id(n) for n in _toplevel_imports(tree)}
        for n in ast.walk(tree):
            if isinstance(n, (ast.Import, ast.ImportFrom)) and id(n) not in top:
                for r in _resolve(src, mod, n):
                    if module_path(src, r) and r not in seen:
                        extra.add(r)
    return seen | extra


# --------------------------------------------------------------- findings

def _constants(tree: ast.Module) -> Dict[str, str]:
    """Module-level ``NAME = "literal"`` assignments, for naming what a read reads."""
    out: Dict[str, str] = {}
    for n in tree.body:
        if isinstance(n, (ast.Assign, ast.AnnAssign)):
            value = n.value
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                for t in targets:
                    if isinstance(t, ast.Name):
                        out[t.id] = value.value
    return out


def _hits(tree: ast.Module) -> List[Tuple[int, str]]:
    hits: List[Tuple[int, str]] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute):
            base = n.value
            if isinstance(base, ast.Name) and base.id == "os" and n.attr in OS_NAMES:
                hits.append((n.lineno, f"os.{n.attr}"))
            elif n.attr == "cwd" and (
                (isinstance(base, ast.Name) and base.id == "Path")
                or (isinstance(base, ast.Attribute) and base.attr == "Path")
            ):
                hits.append((n.lineno, "Path.cwd"))
        elif isinstance(n, ast.ImportFrom) and n.module == "os":
            for a in n.names:
                if a.name in OS_NAMES:
                    hits.append((n.lineno, f"from os import {a.name}"))
    return sorted(set(hits))


def _statement_lines(tree: ast.Module) -> Dict[int, Tuple[int, int]]:
    """Line -> (first, last) line of the innermost statement holding it."""
    spans: Dict[int, Tuple[int, int]] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.stmt) and not isinstance(
            n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.If,
                ast.For, ast.While, ast.With, ast.Try)
        ):
            first, last = n.lineno, getattr(n, "end_lineno", n.lineno) or n.lineno
            for line in range(first, last + 1):
                cur = spans.get(line)
                if cur is None or (last - first) < (cur[1] - cur[0]):
                    spans[line] = (first, last)
    return spans


def _names_in(tree: ast.Module, first: int, last: int, consts: Dict[str, str]) -> Set[str]:
    """String literals (and module constants) used on lines first..last."""
    out: Set[str] = set()
    for n in ast.walk(tree):
        line = getattr(n, "lineno", None)
        if line is None or not first <= line <= last:
            continue
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            out.add(n.value)
        elif isinstance(n, ast.Name) and n.id in consts:
            out.add(consts[n.id])
    return out


class Report:
    def __init__(self) -> None:
        self.refused: List[str] = []
        self.allowed: List[str] = []


def check_file(path: Path, rel: str, identity: Set[str], report: Report) -> None:
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=str(path))
    lines = text.splitlines()
    consts = _constants(tree)
    spans = _statement_lines(tree)
    for line, what in _hits(tree):
        first, last = spans.get(line, (line, line))
        marker = None
        for ln in range(first, last + 1):
            m = MARKER.search(lines[ln - 1]) if ln - 1 < len(lines) else None
            if m:
                marker = m
                break
        where = f"{rel}:{line}: {what}"
        if marker is None:
            report.refused.append(f"{where} -- read it through request_context")
            continue
        reason = marker.group("reason").strip()
        if not reason:
            report.refused.append(f"{where} -- the process-global marker needs a reason")
            continue
        named = _names_in(tree, first, last, consts) & identity
        if named:
            report.refused.append(
                f"{where} -- names session identity {', '.join(sorted(named))}; "
                "no marker lets that through"
            )
            continue
        report.allowed.append(f"{where} -- process-global: {reason}")


def run(src: Path, *, start: str = ROOT_MODULE) -> Report:
    identity = _identity_vars()
    report = Report()
    for mod in sorted(reach(src, start)):
        if mod in EXEMPT:
            continue
        path = module_path(src, mod)
        rel = path.relative_to(src.parent).as_posix() if src.parent in path.parents else str(path)
        check_file(path, rel, identity, report)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--src", type=Path, default=Path(__file__).resolve().parent.parent / "src")
    ap.add_argument("--quiet", action="store_true", help="do not list the marked lines")
    args = ap.parse_args(argv)
    if module_path(args.src, ROOT_MODULE) is None:
        print(f"check_mcp_env: {ROOT_MODULE} not found under {args.src}", file=sys.stderr)
        return 2
    try:
        report = run(args.src)
    except (OSError, SyntaxError) as exc:
        print(f"check_mcp_env: cannot read the tree: {exc}", file=sys.stderr)
        return 2
    if not args.quiet:
        for line in report.allowed:
            print(f"allowed  {line}")
    for line in report.refused:
        print(f"REFUSED  {line}")
    print(f"check_mcp_env: {len(report.refused)} refused, {len(report.allowed)} marked")
    return 1 if report.refused else 0


if __name__ == "__main__":
    sys.exit(main())
