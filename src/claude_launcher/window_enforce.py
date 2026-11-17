"""Test runners refuse to start in a managed session without a window grant.

The machine test window (:mod:`claude_launcher.test_window`) only holds the
runs that ask for it. pytest asks through claunch's plugin -- where claunch is
installed in the interpreter. Everything else asked only when the agent, or
the repository's own tool, wrapped it in ``claunch window run``. On
2026-11-17 a repository tool (gds6 ``tools/changed_tests.py``) had dropped
that and ran node:test and Playwright suites in five workspaces at once; the
machine went into swap and the daemon stopped answering.

So the daemon makes the runners check at start, in every managed session's
environment (:func:`apply`, from ``daemon/harness.py``):

* node: ``NODE_OPTIONS`` gets ``--require window_preload.cjs``. It ends
  ``node --test`` (also through tsx), ``playwright test``, vitest, jest and
  mocha with exit 4 and a message, unless ``CLAUNCH_WINDOW_GRANT_ID`` is set.
* pytest: ``PYTHONPATH`` gets the directory of ``claunch_window_guard`` and
  ``PYTEST_PLUGINS`` its name. It ends a pytest that claunch's own plugin
  does not cover (a venv without claunch, or the plugin switched off) with a
  usage error (exit 4), unless a grant is set.

Both write a line to ``<session dir>/window-enforce-blocks.jsonl`` when they
refuse. Commands outside these runners (cargo, go, make, a shell script that
starts something else) are left to the Bash hook (``daemon/window_guard.py``)
and the daemon's process scan (``daemon/window_unwindowed.py``).

``daemon.window_enforce: false`` stops the daemon from adding these to new
sessions. :func:`strip_edits` takes them out again for a child that leaves
the session (``session_env.scrub``).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, MutableMapping, Optional

CONFIG_KEY = "window_enforce"
INJECT_DIR = Path(__file__).resolve().parent / "window_enforce_inject"
PRELOAD = INJECT_DIR / "window_preload.cjs"
GUARD_MODULE = "claunch_window_guard"


def _node_path(path: Path) -> str:
    # NODE_OPTIONS reads a backslash inside quotes as an escape; node takes
    # forward slashes on Windows too.
    return str(path).replace("\\", "/")


def require_option() -> str:
    return f'--require "{_node_path(PRELOAD)}"'


def enabled(config: Optional[dict] = None) -> bool:
    if config is None:
        try:
            from . import store

            config = store.daemon_config()
        except Exception:  # noqa: BLE001 - an unreadable config keeps the default
            config = {}
    value = config.get(CONFIG_KEY, True)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "off", "false", "no", "")
    return bool(value)


def apply(env: MutableMapping[str, str], *, config: Optional[dict] = None) -> bool:
    """Add the node preload and the pytest guard to ``env``; True when added."""
    if not enabled(config) or not PRELOAD.is_file():
        return False
    opt = require_option()
    node = env.get("NODE_OPTIONS", "").strip()
    if opt not in node:
        env["NODE_OPTIONS"] = f"{node} {opt}".strip()
    inject = str(INJECT_DIR)
    parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    if inject not in parts:
        # Last: the directory holds one uniquely named module and must never
        # shadow a module of the project's own path.
        env["PYTHONPATH"] = os.pathsep.join([*parts, inject])
    plugins = [p.strip() for p in env.get("PYTEST_PLUGINS", "").split(",") if p.strip()]
    if GUARD_MODULE not in plugins:
        env["PYTEST_PLUGINS"] = ",".join([*plugins, GUARD_MODULE])
    return True


def strip_edits(env: MutableMapping[str, str]) -> Dict[str, Optional[str]]:
    """What :func:`apply` added, as ``{name: value without it}`` (None = remove).

    A process that leaves the session (``session_env.scrub``) must not keep
    ``PYTEST_PLUGINS`` naming the guard after it replaced ``PYTHONPATH``: pytest
    would fail to import the plugin.
    """
    out: Dict[str, Optional[str]] = {}
    node = env.get("NODE_OPTIONS")
    if node is not None and require_option() in node:
        rest = " ".join(node.replace(require_option(), " ").split())
        out["NODE_OPTIONS"] = rest or None
    py = env.get("PYTHONPATH")
    if py is not None:
        parts = [p for p in py.split(os.pathsep) if p]
        kept = [p for p in parts if p != str(INJECT_DIR)]
        if kept != parts:
            out["PYTHONPATH"] = os.pathsep.join(kept) or None
    plugins = env.get("PYTEST_PLUGINS")
    if plugins is not None:
        names = [p.strip() for p in plugins.split(",") if p.strip()]
        kept = [p for p in names if p != GUARD_MODULE]
        if kept != names:
            out["PYTEST_PLUGINS"] = ",".join(kept) or None
    return out
