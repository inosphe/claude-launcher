"""tools/split_app.cjs: moving declarations out of web/static/app.js into
node-requirable classic-script modules (docs/web-modules.md).

The first test is the invariant on this checkout: every module is
self-contained, declares nothing app.js or another loaded script declares,
exports exactly its functions and loads before app.js. The rest drive the
tool on a small fixture, each with a seeded break the check must report.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "split_app.cjs"

APP = """\
const $ = (id) => id;

/* b's comment, two lines,
   kept with b */
function b(x) {
  return x * K;
}
const K = 3;   // the factor

let state = 0;

function a() {
  return b(2) + state;
}
"""

INDEX = """\
<script src="static/theme.js"></script>
<script src="static/app.js"></script>
"""


def node():
    exe = shutil.which("node")
    if exe is None:
        pytest.skip("node is not installed")
    return exe


def run(*args, static=None, cwd=None):
    argv = [node(), str(TOOL), *args]
    if static is not None:
        argv += ["--static", str(static)]
    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                          timeout=120, cwd=cwd)


@pytest.fixture
def static(tmp_path):
    d = tmp_path / "static"
    d.mkdir()
    (d / "app.js").write_text(APP, encoding="utf-8")
    (d / "theme.js").write_text("function theme() { return 1; }\n", encoding="utf-8")
    (d / "index.html").write_text(INDEX, encoding="utf-8")
    return d


def load(static, name):
    out = subprocess.run(
        [node(), "-e", f"const m = require({json.dumps(str(static / name))});"
                       "console.log(JSON.stringify({keys: Object.keys(m), b: m.b && m.b(2)}))"],
        capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def tag(static, name):
    html = (static / "index.html").read_text(encoding="utf-8")
    (static / "index.html").write_text(
        html.replace('<script src="static/app.js">', f'<script src="static/{name}"></script>\n'
                                                      '<script src="static/app.js">'),
        encoding="utf-8")


def test_this_checkout_holds_the_module_invariants():
    out = run("check")
    assert out.returncode == 0, out.stdout + out.stderr


def test_move_cuts_the_declarations_with_their_comments(static):
    out = run("move", "--to", "calc.js", "b", "K", static=static)
    assert out.returncode == 0, out.stderr
    app = (static / "app.js").read_text(encoding="utf-8")
    mod = (static / "calc.js").read_text(encoding="utf-8")
    assert "function b(" not in app and "const K" not in app and "b's comment" not in app
    assert "function a()" in app and "let state = 0;" in app
    # the text moves as it was, the comment above it and the trailing one included
    assert ("/* b's comment, two lines,\n   kept with b */\nfunction b(x) {\n  return x * K;\n}\n"
            "const K = 3;   // the factor\n") in mod
    assert load(static, "calc.js") == {"keys": ["b"], "b": 6}
    # the page does not load the module yet: the check says so
    out = run("check", static=static)
    assert out.returncode == 1 and "loads static/app.js but not static/calc.js" in out.stderr
    tag(static, "calc.js")
    out = run("check", static=static)
    assert out.returncode == 0, out.stderr


def test_a_second_move_of_the_same_names_changes_nothing(static):
    assert run("move", "--to", "calc.js", "b", "K", static=static).returncode == 0
    before = {p.name: p.read_bytes() for p in static.iterdir()}
    out = run("move", "--to", "calc.js", "b", "K", static=static)
    assert out.returncode == 0, out.stderr
    assert {p.name: p.read_bytes() for p in static.iterdir()} == before


def test_move_refuses_mutable_state_and_unknown_names(static):
    for name in ("state", "nope"):
        out = run("move", "--to", "calc.js", name, static=static)
        assert out.returncode == 3, (name, out.stdout, out.stderr)
        assert not (static / "calc.js").exists()
    assert (static / "app.js").read_text(encoding="utf-8") == APP


def test_check_reports_a_module_that_reads_app_js(static):
    # a moves without b and without the state it reads: it would need app.js to run
    assert run("move", "--to", "calc.js", "a", static=static).returncode == 0
    tag(static, "calc.js")
    out = run("check", static=static)
    assert out.returncode == 1
    assert "calc.js: reads b, which app.js declares" in out.stderr
    assert "calc.js: reads state, which app.js declares" in out.stderr


def test_check_reports_a_second_declaration_and_a_wrong_export_line(static):
    assert run("move", "--to", "calc.js", "b", "K", static=static).returncode == 0
    tag(static, "calc.js")
    app = static / "app.js"
    app.write_text(app.read_text(encoding="utf-8") + "function b() { return 0; }\n", encoding="utf-8")
    out = run("check", static=static)
    assert out.returncode == 1 and "b is declared in calc.js and again in app.js" in out.stderr
    app.write_text(APP.replace("function b(x) {\n  return x * K;\n}\n", "").replace("const K = 3;   // the factor\n", ""),
                   encoding="utf-8")
    mod = static / "calc.js"
    mod.write_text(mod.read_text(encoding="utf-8").replace("{ b }", "{ b, K }"), encoding="utf-8")
    out = run("check", static=static)
    assert out.returncode == 1 and "exports b, K but declares functions b" in out.stderr


def test_check_reports_a_module_loaded_after_a_script_that_names_it(static):
    assert run("move", "--to", "calc.js", "b", "K", static=static).returncode == 0
    (static / "theme.js").write_text("function theme() { return b(1); }\n", encoding="utf-8")
    tag(static, "calc.js")
    assert run("check", static=static).returncode == 1
    html = static / "index.html"
    html.write_text('<script src="static/calc.js"></script>\n' + html.read_text(encoding="utf-8")
                    .replace('<script src="static/calc.js"></script>\n', ""), encoding="utf-8")
    out = run("check", static=static)
    assert out.returncode == 0, out.stderr


def test_against_compares_names_and_text_with_the_base(static):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(git + ["init", "-q"], cwd=static, check=True)
    subprocess.run(git + ["add", "."], cwd=static, check=True)
    subprocess.run(git + ["commit", "-qm", "base"], cwd=static, check=True)
    assert run("move", "--to", "calc.js", "b", "K", static=static).returncode == 0
    tag(static, "calc.js")
    out = run("check", "--against", "HEAD", static=static)
    assert out.returncode == 0, out.stderr
    mod = static / "calc.js"
    mod.write_text(mod.read_text(encoding="utf-8").replace("x * K", "x * K + 0"), encoding="utf-8")
    app = static / "app.js"
    app.write_text(app.read_text(encoding="utf-8") + "function extra() {}\n", encoding="utf-8")
    out = run("check", "--against", "HEAD", static=static)
    assert out.returncode == 1
    assert "b: its text in calc.js differs from app.js at HEAD" in out.stderr
    assert "extra: declared 0 time(s) at HEAD, 1 now" in out.stderr
