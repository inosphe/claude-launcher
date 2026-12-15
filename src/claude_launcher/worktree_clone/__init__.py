"""Fill a new git worktree's directory from its source checkout.

Ported from ue-setup (``src/ue_setup/worktree``, master 66d79dd). One entry
point, :func:`clone`; :func:`choose` tells the caller beforehand which method
it will be, because the git commands around the copy depend on it.

The caller's order (block sharing depends on it, invariant I14)::

    choice = worktree_clone.choose(source, dest, spec)
    if not choice.ok:                      # require_cow and no block cloning
        refuse; create nothing
    git worktree add [--no-checkout unless choice.method == "git"] <dest> ...
    result = worktree_clone.clone(source, dest, spec, choice=choice)
    if choice.method in ("cow", "full_copy"):
        copy <source gitdir>/index over <new gitdir>/index
        git -C <dest> read-tree -mu HEAD   # (checkout -f if it fails)

``--no-checkout`` leaves the tree empty for the engine. The engine clones
every file -- tracked ones included -- so the copied index already matches
the files' stat data and ``read-tree -mu`` rewrites none of them; a checkout
without that index would rewrite the tracked files and drop the shared
blocks. In git mode the checkout writes the tracked files and :func:`clone`
adds the untracked and ignored ones.

:func:`clone` itself runs no ``git worktree`` command (add, remove, move)
and no ``read-tree`` or checkout (I1); the only git commands it runs are
``git worktree list --porcelain`` (to leave nested worktrees out) and, git
mode only, ``git ls-files --others --directory -z``, both read-only and in
the source. It does not read yaml
(:meth:`CloneSpec.from_mapping` takes the parsed ``clone:`` block), decide
where the worktree goes, or run post steps (:func:`run_post_steps` is the
caller's, when it chooses).

Always left out, whatever the spec says: every entry named ``.git``, at any
depth (it is a name pattern, like ue-setup's default exclude) -- the
source's git directory or a linked worktree's ``.git`` file at the root,
and also a nested repository's ``.git`` directory and a submodule's ``.git``
file, so those arrive as plain files without their git data -- and every
registered worktree inside the source tree (the destination included). They are listed
in :attr:`CloneResult.skipped`.

File reparse points in the cow and full_copy methods (claunch-83xc9): the
engine lists them with their reparse tag and never opens or copies them.
A file symlink (``IO_REPARSE_TAG_SYMLINK``) is re-created as a symlink to
the same target (:func:`links.copy_link`, the git-mode rule) and listed in
:attr:`CloneResult.file_links`. Any other tag (a deduplicated file, a cloud
placeholder, ...) is the file's own data, not a pointer to another path, so
it cannot be re-created; it and a symlink that could not be re-created
(no symlink right, WinError 1314) are not copied either: they are listed in
:attr:`CloneResult.skipped` with a warning, and are missing from the new
worktree. The caller's ``read-tree -mu HEAD`` does not bring a tracked one
back -- the copied index matches HEAD, so it rewrites nothing and
``git status`` shows the file deleted; ``git checkout -- <path>`` restores
it from git. An untracked one has no copy anywhere but the source. ``.claude/settings.local.json`` gets no
special treatment: the general rules copy it (git mode copies it as an
ignored file) unless the spec excludes it.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import engine, links, method, steps
from .method import COW, FULL_COPY, GIT, Choice, Volume
from .spec import CloneSpec, Excludes, SpecError
from .steps import StepOutcome, run_post_steps

__all__ = [
    "COW", "FULL_COPY", "GIT", "Choice", "CloneError", "CloneResult", "CloneSpec", "Excludes",
    "SpecError", "StepOutcome", "Volume", "choose", "clone", "run_post_steps",
]

ALWAYS_EXCLUDED = (".git",)

Log = Callable[[str], None]


class CloneError(RuntimeError):
    """The copy could not run (git ls-files failed in the source). Raised
    only before anything was copied; a refusal and an engine failure are
    reported in :attr:`CloneResult.error` instead."""


@dataclass
class CloneResult:
    method: str
    why: str
    total: int = 0          # files the engine saw (cow/full_copy); git mode: ls-files entries
    cow: int = 0            # files block-cloned
    fallback: int = 0       # files the engine copied because cloning failed (I8)
    errors: int = 0         # files or entries not copied (I8)
    error_items: list[str] = field(default_factory=list)  # git mode: what failed and why
    copied: int = 0         # git mode: entries copied
    skipped: list[str] = field(default_factory=list)      # excluded paths that existed (posix)
    junctions: dict[str, str] = field(default_factory=dict)  # links made: source junctions + spec junctions
    file_links: list[str] = field(default_factory=list)  # file symlinks re-created from the source
    plain_copied: list[str] = field(default_factory=list)
    cache_hit: bool = False
    warnings: list[str] = field(default_factory=list)
    error: str = ""         # set when the copy was refused or did not run to the end

    @property
    def ok(self) -> bool:
        return not self.error

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["ok"] = self.ok
        return d


def choose(source: Path | str, dest: Path | str, spec: CloneSpec, *, windows: bool | None = None,
           volume: Callable[[Path], Volume] = method.volume_of) -> Choice:
    """The method :func:`clone` will use for ``spec`` (see :mod:`.method`)."""
    return method.choose(Path(source), Path(dest), allow_full_copy=spec.allow_full_copy,
                         require_cow=spec.require_cow, windows=windows, volume=volume)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(cwd), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


def _inside(root: Path, p: Path) -> str | None:
    """``p`` relative to ``root`` (posix) when ``p`` is strictly inside it."""
    fold = os.name == "nt"
    r, q = os.path.abspath(root), os.path.abspath(p)
    rc, qc = (os.path.normcase(r), os.path.normcase(q)) if fold else (r, q)
    if qc.startswith(rc.rstrip(os.sep) + os.sep):
        return Path(q).relative_to(r).as_posix()
    return None


def _nested_worktrees(source: Path, dest: Path) -> list[str]:
    """The destination and every registered worktree inside ``source``,
    relative to it. A source that is not a git checkout has none."""
    found = [dest]
    done = _git(source, "worktree", "list", "--porcelain")
    if done.returncode == 0:
        found += [Path(ln[9:]) for ln in done.stdout.splitlines() if ln.startswith("worktree ")]
    out = []
    for p in found:
        rel = _inside(source, p)
        if rel and rel not in out:
            out.append(rel)
    return out


def _present(source: Path, rels: list[str]) -> list[str]:
    return [r for r in rels if os.path.lexists(source / r)]


def clone(source: Path | str, dest: Path | str, spec: CloneSpec, *, choice: Choice | None = None,
          log: Log = lambda s: None, pwsh: str | None = None, cache_dir: Path | None = None,
          parallelism: int = 16) -> CloneResult:
    """Copy ``source``'s working tree into ``dest`` by ``choice.method``
    (default: :func:`choose`), then make the spec's junctions and plain
    copies. See the module docstring for what the caller runs before and
    after. Never overwrites a file already in ``dest``.

    Returns a :class:`CloneResult`; ``result.ok`` is false when
    ``require_cow`` refused (nothing was written) or the engine failed."""
    source, dest = Path(os.path.abspath(source)), Path(os.path.abspath(dest))
    choice = choice if choice is not None else choose(source, dest, spec)
    res = CloneResult(choice.method, choice.why)
    if not choice.ok:
        res.error = choice.refused
        return res
    if choice.warning:
        res.warnings.append(choice.warning)

    nested = _nested_worktrees(source, dest)
    excludes = list(dict.fromkeys([*ALWAYS_EXCLUDED, *spec.exclude, *spec.linked_paths(), *nested]))
    forced = _present(source, [*ALWAYS_EXCLUDED, *nested])

    if choice.method == GIT:
        _copy_git_mode(source, dest, excludes + list(spec.fallback_exclude), res, log)
    else:
        how = "block clone" if choice.method == COW else "full copy, no block cloning"
        log(f"copying the working tree ({how})")
        fd, req = tempfile.mkstemp(prefix="claunch-clone-", suffix=".json")
        os.close(fd)
        try:
            rep = engine.run(source, dest, excludes, Path(req), cache_dir=cache_dir,
                             parallelism=parallelism, pwsh=pwsh)
        except engine.EngineError as e:
            res.error = str(e)
            return res
        finally:
            Path(req).unlink(missing_ok=True)
        res.total, res.cow, res.fallback, res.errors = rep.total, rep.cow, rep.fallback, rep.errors
        res.cache_hit, res.skipped = rep.cache_hit, list(rep.skipped)
        for rel, target in rep.junctions.items():
            try:
                links.make_dir_link(target, dest / rel)
                res.junctions[rel] = target
                log(f"  [J] {rel} -> {target}")
            except OSError as e:
                res.warnings.append(f"junction {rel} -> {target} not re-created: {e}")
        for rel, tag in rep.file_links.items():
            _file_link(source, dest, rel, tag, res, log)
        log(f"  files: {rep.total} (CoW: {rep.cow}, fallback: {rep.fallback}, errors: {rep.errors})")
        if rep.errors:
            res.warnings.append(f"copy: {rep.errors} file(s) not copied")
    for rel in forced:
        if rel not in res.skipped:
            res.skipped.append(rel)

    res.junctions.update(steps.apply_junctions(spec.junctions, source, dest, log, res.warnings.append))
    res.plain_copied = steps.apply_plain_copy(spec.plain_copy, source, dest, log, res.warnings.append)
    return res


def _file_link(source: Path, dest: Path, rel: str, tag: int, res: CloneResult, log: Log) -> None:
    """A file reparse point the engine listed: re-create a symlink, report
    anything else. Never reads through it and never copies its content."""
    not_copied = (f"not copied; if git tracks it, the checkout shows it deleted "
                  f"(read-tree -mu HEAD does not rewrite it) and `git checkout -- {rel}` restores it")
    dst = dest / rel
    if os.path.lexists(dst):  # never overwrite what is already there
        res.warnings.append(f"file reparse point {rel} (tag 0x{tag:08X}) not re-created: "
                            f"{links.classify(dst)} already at the destination, left as it is")
        return
    if tag != links.IO_REPARSE_TAG_SYMLINK:
        res.skipped.append(rel)
        res.warnings.append(f"file reparse point {rel} (tag 0x{tag:08X}) is not a symlink: {not_copied}")
        return
    via = links.link_on_path(dest, str(Path(rel).parent)) if Path(rel).parent != Path(".") else None
    if via is not None:
        res.skipped.append(rel)
        res.warnings.append(f"file symlink {rel} not re-created: {via} is a link; {not_copied}")
        return
    try:
        links.copy_link(source / rel, dst)
    except OSError as e:
        res.skipped.append(rel)
        res.warnings.append(f"file symlink {rel} not re-created ({e}); {not_copied}")
        return
    res.file_links.append(rel)
    log(f"  [L] {rel}")


def _copy_git_mode(source: Path, dest: Path, patterns: list[str], res: CloneResult, log: Log) -> None:
    log("copying untracked and ignored files (git mode)")
    ex = Excludes([p for p in dict.fromkeys(patterns) if p])
    # --others without --exclude-standard: untracked AND ignored;
    # --directory folds a wholly untracked directory into one entry
    ls = _git(source, "ls-files", "--others", "--directory", "-z")
    if ls.returncode != 0:
        raise CloneError(f"git ls-files --others failed in {source}: {ls.stderr.strip()}")
    entries = [e for e in ls.stdout.split("\0") if e]
    st = links.copy_untracked(source, dest, entries, ex, log)
    res.total, res.copied, res.skipped = st.entries, st.copied, list(st.skipped)
    res.errors, res.error_items = len(st.errors), list(st.errors)
    log(f"  untracked/ignored entries: {st.entries} (copied: {st.copied}, skipped: {len(st.skipped)}, "
        f"errors: {len(st.errors)})")
    if st.errors:
        res.warnings.append(f"copy: {len(st.errors)} item(s) not copied (first: {st.errors[0]})")
