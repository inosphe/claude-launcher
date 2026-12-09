"""A repository's Fleet project defaults: ``.claunch/fleet.yaml`` (claunch-id8j9).

A milestone epic's planner carries ``excluded_globs`` (files workers never
edit) and ``shared_globs`` (registration files several scopes may change at
once, claunch-wzqg0). They are the repository's, not one milestone's, so a
repository declares them once and every new milestone epic starts with them::

    # <repo>/.claunch/fleet.yaml
    planner:
      excluded_globs: [Content/**, "*.uasset"]
      shared_globs:
        - Source/EcsSample/AllComponents.h
        - Tests/CMakeLists.txt

Only the keys in :data:`KEYS` are read. The spec import copies a default into
the epic's planner block when the epic is created and the spec does not set
that key; the spec's own value wins, and an epic edited afterwards keeps its
edit. An epic already on the board is never rewritten when the file changes,
and the import's rerun comparison does not count a key the spec leaves out
(:func:`comparable`), so neither an inherited default nor a later edit of one
of these keys refuses the next import. ``.claunch/pool.yaml`` is the test
worker's file and is not read here (user decision th-dfd89f m-385b60b4).
"""
from __future__ import annotations

import os
from typing import Dict

import yaml

#: Where the defaults live, under the repository root.
FILE = os.path.join(".claunch", "fleet.yaml")
#: The planner keys a repository may give defaults for.
KEYS = ("excluded_globs", "shared_globs")


class DefaultsError(ValueError):
    """The file is there and cannot be read as Fleet defaults."""


def path(repo_dir: str) -> str:
    return os.path.join(repo_dir or "", FILE)


def read(repo_dir: str) -> Dict[str, object]:
    """The planner defaults of the repository at ``repo_dir``: ``{key: value}``
    for the :data:`KEYS` the file sets, ``{}`` without a file. A file that is
    not YAML, or whose ``planner`` is not a mapping or names another key,
    raises :class:`DefaultsError` -- an import does not guess around it."""
    p = path(repo_dir)
    if not repo_dir or not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise DefaultsError(f"{p}: not readable as YAML: {exc}") from None
    if not isinstance(data, dict):
        raise DefaultsError(f"{p}: the file is a mapping with a 'planner' key")
    planner = data.get("planner") or {}
    if not isinstance(planner, dict):
        raise DefaultsError(f"{p}: 'planner' is a mapping")
    other = sorted(set(planner) - set(KEYS))
    if other:
        raise DefaultsError(f"{p}: planner defaults are {', '.join(KEYS)}; "
                            f"not {', '.join(map(str, other))}")
    out: Dict[str, object] = {}
    for key in KEYS:
        value = planner.get(key)
        if value is None:
            continue
        if isinstance(value, list):
            if not all(isinstance(v, str) and v.strip() for v in value):
                raise DefaultsError(f"{p}: planner.{key} is a list of globs")
        elif not isinstance(value, str):
            raise DefaultsError(f"{p}: planner.{key} is a list of globs or a string")
        out[key] = value
    return out


def inherit(planner: dict, defaults: Dict[str, object]) -> dict:
    """``planner`` with every default it does not set itself."""
    out = dict(planner or {})
    for key, value in (defaults or {}).items():
        if key in KEYS and key not in out:
            out[key] = value
    return out


def comparable(recorded: dict, spec: dict) -> dict:
    """``recorded`` (an epic's planner) as an import rerun compares it with
    ``spec``: a :data:`KEYS` key the spec does not set is left out -- it came
    from the defaults or from an edit on the board, never from the spec."""
    return {k: v for k, v in (recorded or {}).items()
            if not (k in KEYS and k not in (spec or {}))}
