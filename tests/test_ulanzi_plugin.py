"""The Ulanzi Deck plugin in tools/ulanzi (claunch-h2fou).

The node harness drives the plugin against a fake Ulanzi Studio and a fake
daemon; the checks here hold the manifest to the SDK's naming rules and the
pane lists to the dashboard's ADDRESS_PANES.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "tools" / "ulanzi" / "com.ulanzi.claunch.ulanziPlugin"
SCRIPT = ROOT / "tests" / "web" / "ulanzi_plugin_logic.cjs"
APP_JS = ROOT / "src" / "claude_launcher" / "web" / "static" / "app.js"


def test_plugin_against_fake_studio_and_daemon(tmp_path):
    exe = shutil.which("node")
    if exe is None:
        pytest.skip("node is not installed")
    out = subprocess.run([exe, str(SCRIPT), str(tmp_path)], capture_output=True, text=True,
                         encoding="utf-8", timeout=120)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "ulanzi_plugin_logic ok" in out.stdout


def test_manifest_follows_the_sdk_naming():
    m = json.loads((PLUGIN / "manifest.json").read_text(encoding="utf-8"))
    assert len(m["UUID"].split(".")) == 4, "the main service UUID has exactly 4 segments"
    assert (PLUGIN / m["CodePath"]).is_file()
    names = []
    for a in m["Actions"]:
        assert a["UUID"].startswith(m["UUID"] + ".") and len(a["UUID"].split(".")) >= 5
        names.append(a["UUID"].rsplit(".", 1)[1])
        for f in [a["Icon"], *(s["Image"] for s in a["States"]), a.get("PropertyInspectorPath")]:
            if f:
                assert (PLUGIN / f).is_file(), f
    keys_js = (PLUGIN / "plugin" / "keys.js").read_text(encoding="utf-8")
    listed = re.search(r"const ACTIONS = \[([^\]]*)\]", keys_js).group(1)
    assert sorted(names) == sorted(re.findall(r'"(\w+)"', listed))
    for lang in ("en.json", "ko_KR.json"):
        doc = json.loads((PLUGIN / lang).read_text(encoding="utf-8"))
        assert len(doc["Actions"]) == len(m["Actions"]), lang


def test_pane_lists_match_the_dashboard():
    app = APP_JS.read_text(encoding="utf-8")
    panes = re.findall(r'"(\w+)"', re.search(r"const ADDRESS_PANES = \[([^\]]*)\]", app).group(1))
    keys_js = (PLUGIN / "plugin" / "keys.js").read_text(encoding="utf-8")
    in_keys = re.findall(r"(\w+): \"", re.search(r"const PANES = \{([^}]*)\}", keys_js).group(1))
    html = (PLUGIN / "property-inspector" / "pane.html").read_text(encoding="utf-8")
    in_html = re.findall(r'<option value="(\w+)"', html)
    assert sorted(in_keys) == sorted(panes)
    assert sorted(in_html) == sorted(panes)
