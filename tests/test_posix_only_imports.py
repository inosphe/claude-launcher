"""No test module imports a POSIX-only module at import time.

A module-level ``import fcntl`` makes pytest stop collection on Windows
(claunch-i5bqz.34): the whole run fails before any test starts. The
POSIX-only use goes inside the test that needs it, behind a platform skip.
Imports under a ``sys.platform`` / ``os.name`` branch, and imports in a
``try`` whose handler catches ``ImportError``, do not break collection, so
the check allows them.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

#: Modules that do not exist on Windows.
POSIX_ONLY_MODULES = frozenset({"fcntl", "grp", "pty", "pwd", "resource", "termios", "tty"})

TESTS_DIR = Path(__file__).resolve().parent


def _root(name: str) -> str:
    return name.split(".", 1)[0]


def _imported_modules(node: ast.stmt) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        return [node.module]
    return []


def _excludes_windows(test: ast.expr) -> bool:
    """True when the condition is false on Windows.

    Only a single comparison of ``sys.platform`` or ``os.name`` against a
    string literal counts. ``sys.platform != "win32"`` and ``sys.platform ==
    "linux"`` exclude Windows; ``sys.platform == "win32"`` does not.
    """
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1):
        return False
    left, op, right = test.left, test.ops[0], test.comparators[0]
    if not (isinstance(left, ast.Attribute) and isinstance(left.value, ast.Name)):
        return False
    if not (isinstance(right, ast.Constant) and isinstance(right.value, str)):
        return False
    value = right.value
    if (left.value.id, left.attr) == ("sys", "platform"):
        windows = "win32"
    elif (left.value.id, left.attr) == ("os", "name"):
        windows = "nt"
    else:
        return False
    if isinstance(op, ast.NotEq):
        return value == windows
    if isinstance(op, ast.Eq):
        return value != windows
    return False


def _catches_import_error(handler: ast.excepthandler) -> bool:
    if not isinstance(handler, ast.ExceptHandler) or handler.type is None:
        return False
    names = [handler.type] if not isinstance(handler.type, ast.Tuple) else handler.type.elts
    return any(isinstance(n, ast.Name) and n.id in {"ImportError", "ModuleNotFoundError"}
               for n in names)


def _module_level_violations(tree: ast.Module) -> list[str]:
    """POSIX-only modules imported unconditionally at module level."""
    found: list[str] = []

    def visit(body: list[ast.stmt]) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue  # a function-local import runs only when the function is called
            if isinstance(node, ast.If):
                if not _excludes_windows(node.test):
                    visit(node.body)
                visit(node.orelse)
            elif isinstance(node, ast.Try):
                if not any(_catches_import_error(h) for h in node.handlers):
                    visit(node.body)
                for handler in node.handlers:
                    visit(handler.body)
                visit(node.orelse)
                visit(node.finalbody)
            else:
                for mod in _imported_modules(node):
                    if _root(mod) in POSIX_ONLY_MODULES:
                        found.append(mod)
                # class, with, for, while, match: their bodies run at import time
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, ast.stmt):
                        visit([child])
                    elif isinstance(child, ast.match_case):
                        visit(child.body)

    visit(tree.body)
    return found


# -- fixed inputs: what the check rejects and what it allows ----------------

REJECTED = {
    "plain import": "import fcntl\n",
    "from import": "from termios import tcgetattr\n",
    "submodule": "import pty.spawn\n",
    "inside a plain if": "if True:\n    import fcntl\n",
    "if on another attribute": "import cfg\nif cfg.name:\n    import fcntl\n",
    "try without ImportError": "try:\n    import fcntl\nexcept OSError:\n    pass\n",
    "win32 branch": 'import sys\nif sys.platform == "win32":\n    import fcntl\n',
    "else of a non-Windows branch": 'import sys\nif sys.platform != "win32":\n    pass\nelse:\n    import fcntl\n',
    "class body": "class C:\n    import fcntl\n",
    "with body": "with open(__file__) as f:\n    import fcntl\n",
    "for body": "for _ in ():\n    import fcntl\n",
    "while body": "while False:\n    import fcntl\n",
    "match body": "match 1:\n    case _:\n        import fcntl\n",
}

ALLOWED = {
    "platform branch": 'import sys\nif sys.platform != "win32":\n    import fcntl\n',
    "linux branch": 'import sys\nif sys.platform == "linux":\n    import fcntl\n',
    "os.name branch": 'import os\nif os.name == "posix":\n    import termios\n',
    "try with ImportError": "try:\n    import fcntl\nexcept ImportError:\n    fcntl = None\n",
    "try with a tuple handler": "try:\n    import pwd\nexcept (ImportError, OSError):\n    pwd = None\n",
    "function-local import": "def f():\n    import fcntl\n",
    "other module": "import os\nimport threading\nfrom pathlib import Path\n",
}


@pytest.mark.parametrize("source", REJECTED.values(), ids=REJECTED.keys())
def test_an_unconditional_posix_import_is_reported(source):
    assert _module_level_violations(ast.parse(source)) != []


@pytest.mark.parametrize("source", ALLOWED.values(), ids=ALLOWED.keys())
def test_a_guarded_or_local_import_is_allowed(source):
    assert _module_level_violations(ast.parse(source)) == []


def test_the_rejected_names_are_the_reported_names():
    assert _module_level_violations(ast.parse("import fcntl\nfrom termios import x\n")) == [
        "fcntl", "termios"]


def test_no_test_module_imports_a_posix_only_module_at_module_level():
    """Scans every ``.py`` under ``tests/`` (conftest and ``tests/web/`` included)."""
    files = sorted(TESTS_DIR.rglob("*.py"))
    assert files, "no test modules found"
    offenders = {}
    for path in files:
        found = _module_level_violations(ast.parse(path.read_text(encoding="utf-8")))
        if found:
            offenders[str(path.relative_to(TESTS_DIR))] = found
    assert offenders == {}
