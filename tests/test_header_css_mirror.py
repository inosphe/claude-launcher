"""The mirrored header CSS cannot drift from the rules it mirrors.

The session header (`#term-header`) is mounted more than once since a canvas
tile took it (contract `claunch-canvas-view-mode-e6w1s` 4절 단계 A). The
session screen's copy keeps the `term-*` ids; every other copy carries
`data-sh="term-x"` instead, because an id may appear once per document. The
header's look is written against the ids, so `tools/mirror_header_css.py`
derives a second block of rules keyed on `data-sh`.

Derived is only useful if it stays derived. This is the test that says so:
edit an id rule and forget the tool, and this fails.
"""
import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "mirror_header_css.py"
STYLE = ROOT / "src/claude_launcher/web/static/style.css"
INDEX = ROOT / "src/claude_launcher/web/static/index.html"


def _load_tool():
    spec = importlib.util.spec_from_file_location("mirror_header_css_under_test", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_header_mirror_is_current():
    """`--check` is the whole gate: exit 1 means the block is not what the
    id rules imply."""
    tool = _load_tool()
    assert tool.main(["--check"]) == 0


def test_the_check_catches_an_edit_to_the_mirrored_rule(tmp_path, monkeypatch):
    """The control for the test above.

    A check that passes because it compares nothing is worse than no check:
    the block would look maintained while every tile drew a plain bar. So the
    test edits one id rule, leaves the mirror alone, and requires the check to
    fail.
    """
    tool = _load_tool()
    style = tmp_path / "style.css"
    style.write_text(STYLE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(tool, "STYLE", style)

    before = style.read_text(encoding="utf-8")
    assert tool.main(["--check"]) == 0
    edited = before.replace(
        "#term-kill { color: #d98b8b; border-color: #56292b; }",
        "#term-kill { color: #d98b8b; border-color: #123456; }",
        1,
    )
    assert edited != before, "the id rule this test edits is not in style.css"
    style.write_text(edited, encoding="utf-8")
    assert tool.main(["--check"]) == 1


@pytest.mark.parametrize("appended", [
    ".perm-page { padding: 16px 24px; }",
    # Names the header class, so a selector-shape test would call it generated.
    ".term-header .perm-x { color: red; }",
])
@pytest.mark.parametrize("mode", [[], ["--check"]])
def test_a_rule_after_the_marker_is_refused_not_deleted(tmp_path, monkeypatch, appended, mode):
    """Everything after the marker is rewritten, so a rule appended there was
    deleted by the very rewrite `--check` told people to run (claunch-byk81:
    the .perm-* rules of b2f776497). Both modes now name it, exit 3 and leave
    the file as it was."""
    tool = _load_tool()
    style = tmp_path / "style.css"
    before = STYLE.read_text(encoding="utf-8").rstrip("\n") + "\n" + appended + "\n"
    style.write_text(before, encoding="utf-8")
    monkeypatch.setattr(tool, "STYLE", style)

    assert tool.main(mode) == 3
    assert style.read_text(encoding="utf-8") == before


def test_every_header_id_rule_has_a_mirror():
    """Every `#term-x` rule in the file has its `[data-sh="term-x"]` twin.

    `--check` compares the block to what the rules imply, so a rule the
    scanner never found would be missing from BOTH sides and the check would
    still pass. This counts independently, from the file's own selectors.

    Not every control has an id rule — most are drawn by the shared `.term-btn`
    class, which a copy keeps along with its markup — so the requirement is
    one mirror per id RULE, not per control.
    """
    tool = _load_tool()
    html = INDEX.read_text(encoding="utf-8")
    ids = tool.header_ids(html)
    assert len(ids) >= 49, f"only {len(ids)} header controls were found"
    css = STYLE.read_text(encoding="utf-8")
    head = css[:css.index(tool.MARKER)] if tool.MARKER in css else css
    # Comments are prose, not rules: a comment that names `#term-x` styles
    # nothing, and counting it asked for a mirror of a rule that does not
    # exist -- style.css's `#term-landingq` comment named
    # `#term-landing-strip`, whose only rule is by class, and this test went
    # red on master for it (claunch-h1t9m). Stripped with this file's own
    # pattern, not the tool's, so the count stays independent of the tool.
    head = re.sub(r"/\*.*?\*/", "", head, flags=re.S)
    # Selectors that pick a header control out by id, anywhere in the file's
    # own rules (the mirror block excluded).
    styled = set()
    for name in ids:
        if re.search(r"#" + re.escape(name) + r"(?![a-zA-Z0-9_-])", head):
            styled.add(name)
    assert styled, "no header control is styled by id at all"
    mirrored = set(re.findall(r'\[data-sh="(term-[a-z0-9-]+)"\]', css))
    missing = sorted(styled - mirrored)
    assert not missing, (
        "header controls styled by id with no mirrored rule (a canvas tile "
        f"would draw them unstyled): {missing}")


def test_a_second_mount_is_what_the_mirror_is_for():
    """The premise: the session screen's header keeps ids, so a copy cannot.

    If some later change gives every mount its own ids, the mirror block is
    dead weight and this test should be the one that says so.
    """
    js = (ROOT / "src/claude_launcher/web/static/session-header.js").read_text(
        encoding="utf-8")
    assert "dataset.sh = name" in js, (
        "session-header.js no longer renames a copy's ids to data-sh; either the "
        "mirror block or this test is now wrong")
    assert "tools/mirror_header_css.py" in STYLE.read_text(encoding="utf-8"), (
        "style.css does not name the tool that generates its mirror block")
