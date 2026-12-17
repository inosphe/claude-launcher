"""What a merge needs to reach the place it is served: restart, reload, or none.

A repository declares it in ``.claunch/deploy.yaml`` (claunch-bw57j)::

    version: 1
    targets:
      daemon:
        kind: claunch-daemon
        branch: master
        default: restart
        rules:
          - grade: none
            paths: ["tests/**", "docs/**", "*.md"]
          - grade: reload
            paths: ["src/claude_launcher/web/static/**"]
          - grade: restart
            paths: ["src/**"]

Until this file existed every merge cost a daemon restart, because the only
judge was ``tools/sweep.py``'s ``code_tree`` -- a digest of the whole tree minus
``.beads`` -- which is the right rule for a sweep receipt (tests are code to a
sweep) and the wrong one for "what does the daemon read".

The rules this module holds, and why:

* Grades are ordered ``none < reload < restart``. A changed path takes the
  highest grade among the rules that match it, and the plan takes the highest
  grade among its paths. Rule order carries no meaning, so writing the rules in
  a different order can never lower a grade.
* A path no rule matches takes the target's ``default``; an absent ``default``
  is ``restart``. A renamed or copied file is judged on both its old and its new
  path.
* Patterns are gitignore-like and anchored at the repository root: ``*`` and
  ``?`` stay inside one path segment, ``**`` spans zero or more segments. So
  ``*.md`` is the root's markdown only, and a ``.md`` under ``src/`` keeps the
  grade of its own rule.
* A declaration this module does not fully understand -- an unknown key, kind
  or grade, another ``version`` -- is refused whole, with the reason, and the
  plan falls back to ``restart`` for everything. A repository without the file
  gets the same fallback. Failing towards a restart costs one restart; failing
  the other way serves old code under a green.
* The declaration is read from the *tip* commit, not from a working tree, so
  every worktree answers the same and a merge that changes the declaration is
  judged by the declaration it lands with.

This module only answers the question. Acting on it (``tools/deploy_check.py``,
``tools/restart_live.py``) is claunch-bw57j.2 and .3.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

#: Where a repository keeps its declaration, relative to its root.
DECL_PATH = ".claunch/deploy.yaml"

#: Grades in ascending order; the index is the rank.
GRADES = ("none", "reload", "restart")

#: The grade everything falls back to: no declaration, a refused declaration,
#: a path no rule matches when ``default`` is absent.
FALLBACK = "restart"

#: Target kinds this version understands. ``claunch-daemon`` is the daemon of
#: this launcher, whose boot commit is ``daemon.json``'s ``code.head``. Other
#: kinds (a command-driven target of another project, claunch-bw57j.4) are added
#: here; until then a declaration naming one is refused.
KINDS = ("claunch-daemon",)

_TOP_KEYS = {"version", "targets"}
_TARGET_KEYS = {"kind", "branch", "default", "rules"}
_RULE_KEYS = {"grade", "paths"}


class DeclarationError(ValueError):
    """The declaration cannot be used; the message says why."""


def rank(grade: str) -> int:
    return GRADES.index(grade)


def highest(grades: Iterable[str]) -> str:
    """The highest of ``grades``; ``none`` for an empty set."""
    best = "none"
    for g in grades:
        if rank(g) > rank(best):
            best = g
    return best


# --------------------------------------------------------------------------- #
# patterns
# --------------------------------------------------------------------------- #
def _segment_regex(segment: str) -> str:
    out = []
    i = 0
    while i < len(segment):
        c = segment[i]
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            end = segment.find("]", i + 1)
            if end == -1:
                out.append(re.escape(c))
            else:
                body = segment[i + 1:end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body.replace("\\", "\\\\") + "]")
                i = end
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


def compile_pattern(pattern: str) -> "re.Pattern[str]":
    """A gitignore-like path pattern, anchored at the repository root.

    ``*``/``?``/``[...]`` match inside one segment; a ``**`` segment matches
    zero or more whole segments. A trailing ``/`` is not allowed: name the
    contents (``dir/**``).
    """
    text = str(pattern).strip()
    if not text or text.startswith("/") or text.endswith("/"):
        raise DeclarationError(
            f"path pattern {pattern!r} must be non-empty, relative to the "
            f"repository root and name files (write 'dir/**' for a directory)"
        )
    parts = text.split("/")
    regex = ""
    for idx, part in enumerate(parts):
        last = idx == len(parts) - 1
        if part == "**":
            regex += ".*" if last else "(?:[^/]+/)*"
        elif "**" in part:
            raise DeclarationError(
                f"path pattern {pattern!r}: '**' must be a whole segment"
            )
        else:
            regex += _segment_regex(part) + ("" if last else "/")
    # A bracket class can still be one ``re`` refuses (``[z-a]``). That is a
    # declaration this module does not understand, so it is refused like any
    # other -- never an exception that escapes the restart fallback.
    try:
        return re.compile(regex + r"\Z")
    except re.error as exc:
        raise DeclarationError(f"path pattern {pattern!r} is not valid: {exc}") from exc


# --------------------------------------------------------------------------- #
# declaration
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Rule:
    grade: str
    paths: tuple
    _compiled: tuple = field(repr=False, compare=False, default=())

    def matches(self, path: str) -> Optional[str]:
        """The first of this rule's patterns that matches ``path``, or None."""
        for text, rx in zip(self.paths, self._compiled):
            if rx.match(path):
                return text
        return None


@dataclass(frozen=True)
class Target:
    name: str
    kind: str
    branch: str
    default: str
    rules: tuple

    def grade_of(self, path: str) -> tuple:
        """``(grade, why)`` for one path; ``why`` names the rule or 'default'."""
        best = None
        why = "default"
        for rule in self.rules:
            hit = rule.matches(path)
            if hit is not None and (best is None or rank(rule.grade) > rank(best)):
                best, why = rule.grade, f"{rule.grade}: {hit}"
        if best is None:
            return self.default, "default"
        return best, why


@dataclass(frozen=True)
class Declaration:
    version: int
    targets: dict


def _unknown(where: str, got: dict, allowed: set) -> None:
    extra = sorted(set(got) - allowed)
    if extra:
        raise DeclarationError(
            f"{where}: unknown key(s) {', '.join(map(str, extra))} "
            f"(known: {', '.join(sorted(allowed))})"
        )


def _grade(where: str, value: object) -> str:
    if value not in GRADES:
        raise DeclarationError(
            f"{where}: unknown grade {value!r} (known: {', '.join(GRADES)})"
        )
    return str(value)


def parse(text: str) -> Declaration:
    """Parse a declaration, or raise :class:`DeclarationError` saying why not."""
    import yaml

    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise DeclarationError(f"not YAML: {exc}") from exc
    if not isinstance(doc, dict):
        raise DeclarationError("the declaration must be a mapping")
    _unknown("top level", doc, _TOP_KEYS)
    # ``type(...) is int``: YAML ``true`` and ``1.0`` compare equal to 1 in
    # Python and would otherwise pass as version 1.
    if type(doc.get("version")) is not int or doc.get("version") != 1:
        raise DeclarationError(
            f"version {doc.get('version')!r} is not understood (expected 1)"
        )
    raw_targets = doc.get("targets")
    if not isinstance(raw_targets, dict) or not raw_targets:
        raise DeclarationError("'targets' must be a non-empty mapping")
    targets = {}
    for name, body in raw_targets.items():
        where = f"targets.{name}"
        if not isinstance(body, dict):
            raise DeclarationError(f"{where} must be a mapping")
        _unknown(where, body, _TARGET_KEYS)
        kind = body.get("kind")
        if kind not in KINDS:
            raise DeclarationError(
                f"{where}: unknown kind {kind!r} (known: {', '.join(KINDS)})"
            )
        branch = body.get("branch", "master")
        if not isinstance(branch, str) or not branch.strip():
            raise DeclarationError(f"{where}: 'branch' must be a branch name")
        default = _grade(f"{where}.default", body.get("default", FALLBACK))
        raw_rules = body.get("rules") or []
        if not isinstance(raw_rules, list):
            raise DeclarationError(f"{where}: 'rules' must be a list")
        rules = []
        for i, rule in enumerate(raw_rules):
            rwhere = f"{where}.rules[{i}]"
            if not isinstance(rule, dict):
                raise DeclarationError(f"{rwhere} must be a mapping")
            _unknown(rwhere, rule, _RULE_KEYS)
            grade = _grade(f"{rwhere}.grade", rule.get("grade"))
            paths = rule.get("paths")
            if (
                not isinstance(paths, list)
                or not paths
                or not all(isinstance(p, str) for p in paths)
            ):
                raise DeclarationError(
                    f"{rwhere}: 'paths' must be a non-empty list of patterns"
                )
            compiled = tuple(compile_pattern(p) for p in paths)
            rules.append(Rule(grade, tuple(paths), compiled))
        targets[str(name)] = Target(
            str(name), str(kind), branch.strip(), default, tuple(rules)
        )
    return Declaration(1, targets)


# --------------------------------------------------------------------------- #
# changes and plans
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class PathGrade:
    path: str
    grade: str
    why: str
    status: str


@dataclass
class Plan:
    """The answer: the grade a move from ``base`` to ``tip`` needs."""

    target: str
    grade: str
    paths: list
    base: Optional[str] = None
    tip: Optional[str] = None
    source: str = ""
    refused: Optional[str] = None

    def to_json(self) -> dict:
        return {
            "target": self.target,
            "grade": self.grade,
            "base": self.base,
            "tip": self.tip,
            "source": self.source,
            "refused": self.refused,
            "counts": {g: sum(1 for p in self.paths if p.grade == g) for g in GRADES},
            "paths": [
                {"path": p.path, "grade": p.grade, "why": p.why, "status": p.status}
                for p in self.paths
            ],
        }


def classify(target: Optional[Target], changes: Iterable[tuple], *,
             refused: Optional[str] = None, name: str = "daemon") -> Plan:
    """Grade ``changes`` -- ``(status, path, ...)`` tuples as
    :func:`changed_paths` yields them -- against ``target``.

    With no target (no declaration, a refused one, an unknown target name)
    every path is ``restart`` and ``refused`` says why.
    """
    graded = []
    for change in changes:
        status, paths = change[0], change[1:]
        for path in paths:
            if target is None:
                graded.append(PathGrade(path, FALLBACK, "no declaration", status))
            else:
                grade, why = target.grade_of(path)
                graded.append(PathGrade(path, grade, why, status))
    grade = highest(p.grade for p in graded)
    return Plan(target.name if target else name, grade, graded, refused=refused)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def resolve(repo: Path, ref: str) -> str:
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if proc.returncode != 0 or not proc.stdout.strip():
        raise LookupError(f"{ref!r} is not a commit in {repo}")
    return proc.stdout.strip()


def changed_paths(repo: Path, base: str, tip: str) -> list:
    """``git diff --name-status -M`` from ``base`` to ``tip`` as tuples.

    A rename or copy yields ``(status, old, new)`` so both paths are judged.
    """
    proc = _git(repo, "diff", "--name-status", "-M", "-z", base, tip)
    if proc.returncode != 0:
        raise LookupError(
            f"git diff {base} {tip} failed: {proc.stderr.strip() or 'no output'}"
        )
    fields = proc.stdout.split("\0")
    out = []
    i = 0
    while i < len(fields) and fields[i]:
        status = fields[i]
        if status[:1] in ("R", "C"):
            out.append((status[:1], fields[i + 1], fields[i + 2]))
            i += 3
        else:
            out.append((status[:1], fields[i + 1]))
            i += 2
    return out


def read_declaration(repo: Path, commit: str) -> tuple:
    """``(text or None, source)`` of the declaration in ``commit``."""
    proc = _git(repo, "show", f"{commit}:{DECL_PATH}")
    source = f"{commit[:12]}:{DECL_PATH}"
    if proc.returncode != 0:
        return None, source
    return proc.stdout, source


def load_target(text: Optional[str], name: str) -> tuple:
    """``(Target or None, refused reason or None)`` from declaration text."""
    if text is None:
        return None, f"no {DECL_PATH}: every path restarts"
    try:
        decl = parse(text)
    except DeclarationError as exc:
        return None, f"declaration refused, every path restarts: {exc}"
    target = decl.targets.get(name)
    if target is None:
        return None, (
            f"the declaration has no target {name!r} "
            f"(it has {', '.join(sorted(decl.targets))}): every path restarts"
        )
    return target, None


def boot_head(daemon_json: Optional[Path] = None) -> str:
    """The commit the running daemon booted on (``daemon.json`` ``code.head``)."""
    if daemon_json is None:
        from claude_launcher.daemon import paths

        daemon_json = paths.daemon_json()
    if not daemon_json.is_file():
        raise LookupError(f"no daemon.json at {daemon_json}")
    try:
        doc = json.loads(daemon_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LookupError(f"{daemon_json} is unreadable: {exc}") from exc
    code = doc.get("code") if isinstance(doc, dict) else None
    head = code.get("head") if isinstance(code, dict) else None
    if not head:
        raise LookupError(f"{daemon_json} records no code.head")
    return str(head)


def plan(repo: Path, *, target: str = "daemon", base: Optional[str] = None,
         tip: Optional[str] = None, decl_text: Optional[str] = None,
         decl_source: Optional[str] = None,
         daemon_json: Optional[Path] = None) -> Plan:
    """The plan for ``base`` -> ``tip`` in ``repo``.

    ``tip`` defaults to the target's branch, ``base`` to the daemon's boot
    commit. The declaration comes from ``tip`` unless ``decl_text`` is given.
    Raises LookupError when a commit or the daemon's boot commit is unknown.
    """
    repo = Path(repo)
    tip_ref = tip
    if tip_ref is None:
        # The branch comes from the declaration, which comes from the tip:
        # read the declaration at the default branch to learn the branch.
        probe = decl_text
        if probe is None:
            probe, _ = read_declaration(repo, resolve(repo, "master"))
        found, _ = load_target(probe, target)
        tip_ref = found.branch if found else "master"
    tip_sha = resolve(repo, tip_ref)
    base_sha = resolve(repo, base if base is not None else boot_head(daemon_json))
    if decl_text is None:
        decl_text, source = read_declaration(repo, tip_sha)
    else:
        source = decl_source or "(given)"
    found, refused = load_target(decl_text, target)
    result = classify(found, changed_paths(repo, base_sha, tip_sha),
                      refused=refused, name=target)
    result.base, result.tip, result.source = base_sha, tip_sha, source
    return result
