"""What a clone copies, links and leaves out: :class:`CloneSpec`.

The spec is the parsed form of a repository's ``clone:`` block. This module
does not read yaml (the caller, ``worktree.create``, does) and keeps no
repository or engine specific default (I5): every list starts empty, and
``fallback_exclude`` too -- a repository that wants build products left out
of a git-mode copy says so in its own yaml.

Fields:

* ``exclude`` -- patterns every copy skips (3 forms, see :class:`Excludes`).
* ``junctions`` -- ``{path, target?, if_exists?}``: directories the new
  checkout links to instead of copying (a junction on Windows, a symlink
  elsewhere). ``target`` defaults to the same path in the source.
* ``plain_copy`` -- ``{path, exclude?, if_exists?}``: copied, never cloned.
* ``fallback_exclude`` -- what git mode leaves out on top of ``exclude``.
* ``require_cow`` -- fail rather than make a full copy (git mode or
  ``full_copy``) where block cloning is not possible (I7).
* ``allow_full_copy`` -- where block cloning is not possible on Windows, let
  the engine copy every file instead of git mode. Ignored under
  ``require_cow``, which refuses it.
* ``post_steps`` -- ``{type, required?, ...}`` with type ``shell`` or
  ``npm_install``; :mod:`.steps` runs them, the caller decides when.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Mapping

POST_STEP_TYPES = ("npm_install", "shell")


class SpecError(ValueError):
    """The spec is not valid; nothing has been created yet."""


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _entries(key: str, value: Any) -> list[dict[str, Any]]:
    out = []
    for i, e in enumerate(_as_list(value)):
        if isinstance(e, str):
            e = {"path": e}
        if not isinstance(e, dict) or not e.get("path"):
            raise SpecError(f"{key}[{i}] must be a path or a mapping with a 'path' field")
        out.append(dict(e))
    return out


@dataclass
class CloneSpec:
    exclude: list[str] = field(default_factory=list)
    junctions: list[dict[str, Any]] = field(default_factory=list)
    plain_copy: list[dict[str, Any]] = field(default_factory=list)
    fallback_exclude: list[str] = field(default_factory=list)
    require_cow: bool = False
    allow_full_copy: bool = False
    post_steps: list[dict[str, Any]] = field(default_factory=list)

    KEYS = ("exclude", "junctions", "plain_copy", "fallback_exclude", "require_cow",
            "allow_full_copy", "post_steps")

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> "CloneSpec":
        """Check and normalise an already-parsed mapping (the ``clone:``
        block). A scalar where a list is expected becomes a one-item list;
        ``null`` is an empty list. Unknown keys are refused so a typo does
        not silently drop a rule."""
        if data is None:
            data = {}
        if not isinstance(data, Mapping):
            raise SpecError("the clone spec must be a mapping")
        unknown = sorted(set(data) - set(cls.KEYS))
        if unknown:
            raise SpecError(f"unknown clone spec key(s): {', '.join(map(str, unknown))}; "
                            f"known: {', '.join(cls.KEYS)}")
        spec = cls(
            exclude=[str(x) for x in _as_list(data.get("exclude")) if x is not None],
            junctions=_entries("junctions", data.get("junctions")),
            plain_copy=_entries("plain_copy", data.get("plain_copy")),
            fallback_exclude=[str(x) for x in _as_list(data.get("fallback_exclude")) if x is not None],
            post_steps=[s for s in _as_list(data.get("post_steps"))],
        )
        for key in ("require_cow", "allow_full_copy"):
            v = data.get(key, False)
            if not isinstance(v, bool):
                raise SpecError(f"{key} must be true or false, not {v!r}")
            setattr(spec, key, v)
        # Validate post_steps up front: fail before a long copy, not after it.
        for i, step in enumerate(spec.post_steps):
            if not isinstance(step, dict) or "type" not in step:
                raise SpecError(f"post_steps[{i}] must be a mapping with a 'type' field")
            if step["type"] not in POST_STEP_TYPES:
                raise SpecError(f"post_steps[{i}] has unknown type {step['type']!r}; "
                                f"known: {', '.join(POST_STEP_TYPES)}")
            if "required" in step and not isinstance(step["required"], bool):
                raise SpecError(f"post_steps[{i}].required must be true or false, not {step['required']!r}")
        return spec

    def linked_paths(self) -> list[str]:
        """``path`` of every junction and plain_copy entry: the copy must
        leave those alone (a junction cannot be made over a copied tree)."""
        return [str(e["path"]) for e in (*self.junctions, *self.plain_copy)]


class Excludes:
    """The 3 pattern forms every copy uses:

    * ``name`` -- a directory or link with this name at any depth;
    * ``prefix*`` -- a directory or link whose name starts with ``prefix``;
    * ``a/b`` -- this path (directory or file) relative to the source root.

    Inside a copied directory, files are matched by path only (``a/b``),
    never by name. Git mode also matches each ``git ls-files --others``
    entry (a file, or a wholly untracked directory) by every component of
    its path, names included.

    Case-insensitive on Windows only, like the file system there."""

    def __init__(self, patterns: list[str] | tuple[str, ...], fold: bool | None = None):
        self.fold = (os.name == "nt") if fold is None else fold
        self.names: set[str] = set()
        self.prefixes: list[str] = []
        self.paths: list[str] = []
        for p in patterns:
            t = self._norm(str(p).replace("\\", "/").rstrip("/"))
            if not t:
                continue
            if "/" in t:
                self.paths.append(t)
            elif t.endswith("*"):
                self.prefixes.append(t[:-1])
            else:
                self.names.add(t)

    def _norm(self, s: str) -> str:
        return s.lower() if self.fold else s

    def name_hit(self, name: str) -> bool:
        n = self._norm(name)
        return n in self.names or any(n.startswith(p) for p in self.prefixes)

    def path_hit(self, rel: str) -> bool:
        r = self._norm(rel.replace("\\", "/").rstrip("/"))
        return any(r == p or r.startswith(p + "/") for p in self.paths)

    def skips(self, rel: str) -> bool:
        """``rel`` (posix, relative to the root) or one of its parents is excluded."""
        parts = rel.replace("\\", "/").strip("/").split("/")
        return any(self.name_hit(p) for p in parts) or self.path_hit(rel)

    def patterns(self) -> list[str]:
        return sorted(self.names) + [p + "*" for p in self.prefixes] + list(self.paths)
