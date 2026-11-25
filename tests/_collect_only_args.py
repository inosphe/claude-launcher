"""Collect only the test files named on the command line (claunch-j4mkm).

pytest collects a file argument by collecting its parent directory and
keeping the one matching node. When the rest of the argument is a single
file it skips the collection cache on purpose -- a file given twice must run
twice -- so every file argument builds a Module node for every test file in
``tests/`` again. The cost is (file arguments) x (files in the directory):
258 module arguments took 17.6 s to collect here, 7.1 s with this hook, with
the same 7,176 node ids (measured in the claunch-j4mkm comments).

The hook below answers ``pytest_ignore_collect`` for test files that are not
arguments, so pytest never builds their nodes. It acts only when every
argument names a file (``path::node`` counts by the part before ``::``); a
directory argument, no argument, or ``--pyargs`` leaves collection as pytest
does it. Directories, ``conftest.py`` and ``__init__.py`` are never skipped.
``CLAUNCH_COLLECT_ONLY_ARGS=0`` turns the hook off.
"""
from __future__ import annotations

import fnmatch
import os
from pathlib import Path

import pytest

ENV = "CLAUNCH_COLLECT_ONLY_ARGS"
NEVER_SKIPPED = ("conftest.py", "__init__.py")

_ARG_FILES = pytest.StashKey[frozenset]()


def _keys(path: Path) -> set:
    """An argument's spellings: absolute and resolved, case-folded and with the
    OS's separator where the OS folds them (``os.path.normcase``)."""
    return {os.path.normcase(os.path.abspath(path)), os.path.normcase(str(path.resolve()))}


def _key(path: Path) -> str:
    """A collected path's spelling, without a filesystem call.

    The hook asks once per file per argument (190,000 times for 258
    arguments), and ``Path.resolve`` costs a call per path component: the
    first version resolved here and kept only half of the gain (claunch-j4mkm
    comments). pytest has already let the arguments through by its own
    comparison (``Session.isinitpath`` runs before this hook), so this is the
    second check, and the resolved spellings are on the argument side.
    """
    return os.path.normcase(str(path))


def argument_files(config: pytest.Config) -> frozenset:
    """The files the arguments name, or an empty set when the hook must not act."""
    if os.environ.get(ENV, "1") == "0" or config.option.pyargs:
        return frozenset()
    base = config.invocation_params.dir
    keys = set()
    for arg in config.args:
        part = str(arg).split("::", 1)[0]
        if not part:
            return frozenset()
        path = Path(part)
        if not path.is_absolute():
            path = base / path
        if not path.is_file():
            return frozenset()
        keys |= _keys(path)
    return frozenset(keys)


def configure(config: pytest.Config) -> None:
    config.stash[_ARG_FILES] = argument_files(config)


def ignore(collection_path: Path, config: pytest.Config):
    """True for a test file that is not an argument; None otherwise."""
    files = config.stash.get(_ARG_FILES, frozenset())
    if not files:
        return None
    name = collection_path.name
    if name in NEVER_SKIPPED or not any(
            fnmatch.fnmatch(name, pattern) for pattern in config.getini("python_files")):
        return None
    if _key(collection_path) in files or collection_path.is_dir():
        return None
    return True
