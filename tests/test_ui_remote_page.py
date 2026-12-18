"""ui-remote.js: the dashboard tab's half of the desk controller (claunch-h2fou).

Runs ``tests/web/ui_remote_logic.cjs`` in node against a stub page: the
recent-session list, prev/next stepping and the commands a key sends.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tests" / "web" / "ui_remote_logic.cjs"
STATIC = ROOT / "src" / "claude_launcher" / "web" / "static"


def test_ui_remote_logic():
    exe = shutil.which("node")
    if exe is None:
        pytest.skip("node is not installed")
    out = subprocess.run([exe, str(SCRIPT)], capture_output=True, text=True,
                         encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "ui_remote_logic ok" in out.stdout


def test_index_loads_it_after_app_js():
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert index.index('src="static/app.js"') < index.index('src="static/ui-remote.js"')


def test_app_js_hands_it_the_socket_and_the_command():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "globalThis.UiRemote.connected()" in app
    assert 'msg.type === "ui_command"' in app and "globalThis.UiRemote.command(msg)" in app
