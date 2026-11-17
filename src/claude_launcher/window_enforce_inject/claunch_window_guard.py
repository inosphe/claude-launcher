"""pytest plugin: refuse a managed session's pytest that nothing puts in the window.

The daemon puts this file's directory on every managed session's
``PYTHONPATH`` and its name in ``PYTEST_PLUGINS``
(``claude_launcher/window_enforce.py``), so it loads into every pytest the
session starts, in any virtualenv. It imports nothing from claunch: in a
repository whose venv has no claunch, it is the only claunch code pytest sees.

It stands aside when the run is covered or not a session's:

* no ``$CLAUNCH_SESSION`` (an operator's shell, a test's scrubbed child);
* a grant is already in the environment (``claunch window run``, a parent
  pytest, a conftest that took one);
* an xdist worker (its controller was checked);
* claunch's own plugin (``claunch_window``) is registered and switched on:
  that plugin takes the grant itself, or ends the run with a usage error
  when it cannot.

Otherwise -- a pytest in a venv without claunch, or one started with
``-p no:claunch_window`` / ``CLAUNCH_WINDOW_PLUGIN=0`` -- the run ends at
configure time with a usage error (exit 4) before it collects a test.
"""

from __future__ import annotations

import os

import pytest

_OFF = ("0", "off", "false", "no")


def _plugin_on(config) -> bool:
    if os.environ.get("CLAUNCH_WINDOW_PLUGIN", "").strip().lower() in _OFF:
        return False
    return config.pluginmanager.has_plugin("claunch_window")


@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    env = os.environ
    if not env.get("CLAUNCH_SESSION") or env.get("CLAUNCH_WINDOW_GRANT_ID"):
        return
    if env.get("PYTEST_XDIST_WORKER"):
        return
    if _plugin_on(config):
        return
    _record(env)
    raise pytest.UsageError(
        f"claunch: 이 세션({env['CLAUNCH_SESSION']})의 pytest가 머신 시험 창(test window) "
        "밖에서 시작되었다 -- 이 인터프리터에 claunch 플러그인(claunch_window)이 없거나 "
        "꺼져 있다. 다음 형태로 다시 실행한다: claunch window run --workers N -- "
        "<pytest 명령>. 부여된 폭은 $CLAUNCH_WINDOW_ADVISORY_N 이며 -n 에 넘긴다."
    )


def _record(env) -> None:
    try:
        import json
        import sys
        import time

        scratch = env.get("CLAUNCH_SCRATCH")
        if not scratch:
            return
        path = os.path.join(os.path.dirname(scratch), "window-enforce-blocks.jsonl")
        row = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "runner": "pytest",
               "pid": os.getpid(), "cwd": os.getcwd(), "argv": sys.argv[:12]}
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except Exception:  # noqa: BLE001 - the refusal stands without its record
        pass
