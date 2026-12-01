"""cflow v2 ``${pack:<pack id>#<section id>}``: a prompt pack section copied
into step text at compile time (claunch-5flfc, docs/cflow-v2.md 2.5.1)."""

from __future__ import annotations

import json
import os
import shutil
import textwrap
from collections import OrderedDict
from pathlib import Path

import pytest

from claude_launcher import prompt_packs
from claude_launcher.cflow2 import ir, layers
from claude_launcher.cflow2.frontend import FrontendError, compile_text
from claude_launcher.daemon import cflow2_web

FIXTURES = Path(__file__).parent / "cflow2_pack_refs"
DEMO = prompt_packs.parse("demo-policy", (FIXTURES / "demo-policy.md").read_text(encoding="utf-8"))

TARGETED_FIRST = textwrap.dedent("""\
    ### Run the targeted tests first

    Run the targeted modules before the full sweep.

    ```bash
    # a comment line, not a heading {#not-a-section}
    pytest tests/test_x.py
    ```

    #### Exception for docs-only rounds

    A round that changes only docs skips the run.""")


def packs(**by_id):
    by_id = {k.replace("_", "-"): v for k, v in by_id.items()}
    return lambda pack_id: by_id.get(pack_id)


def C(body: str, extra: str = "", *, resolve_pack=None, resolve=None) -> ir.Chart:
    text = "cflow: 2\nname: t\n" + textwrap.dedent(extra) + textwrap.dedent(body)
    return compile_text(text, source="t.yaml", resolve_include=resolve or (lambda n: None),
                        resolve_pack=resolve_pack or packs(demo_policy=DEMO))


def prompt_of(body_prompt: str, **kw) -> str:
    chart = C("body: x\n", f"nodes:\n  x: {{title: X, prompt: {json.dumps(body_prompt)}}}\n", **kw)
    return chart.node("x").get("prompt")


def err(body_prompt: str, **kw) -> str:
    with pytest.raises(FrontendError) as exc:
        prompt_of(body_prompt, **kw)
    return str(exc.value)


def pack(pack_id: str, body: str) -> prompt_packs.Pack:
    return prompt_packs.parse(pack_id, f"---\ntitle: {pack_id}\n---\n{textwrap.dedent(body)}")


# -- the section rule ---------------------------------------------------------


def test_a_section_is_its_heading_and_everything_up_to_the_next_peer_heading():
    found = prompt_packs.sections(DEMO)
    assert sorted(found) == ["docs-only", "receipt", "targeted-first"]
    # nested subsections stay in, with their ids removed; a heading in a
    # code fence is text; the next same-level heading ends the section
    assert found["targeted-first"].text == TARGETED_FIRST
    assert found["docs-only"].text == ("#### Exception for docs-only rounds\n\n"
                                       "A round that changes only docs skips the run.")
    assert found["receipt"].text == "### Report the receipt\n\nQuote the receipt path in the report."
    # the line of the heading in the file, frontmatter counted
    lines = (FIXTURES / "demo-policy.md").read_text(encoding="utf-8").splitlines()
    assert lines[found["receipt"].line - 1] == "### Report the receipt {#receipt}"


def test_a_higher_heading_ends_a_section_and_an_id_less_heading_does_not_start_one():
    p = pack("p", """\
        ## A {#a}
        a text
        ### B
        b text
        ## C
        c text
        """)
    assert prompt_packs.sections(p) == {
        "a": prompt_packs.Section("a", "## A\na text\n### B\nb text", 4)}


def test_a_duplicate_or_bad_section_id_is_a_pack_error():
    dup = pack("dup", "## A {#same}\n\n## B {#same}\n")
    with pytest.raises(prompt_packs.PackError, match=r"dup.md:6: section id 'same' is already declared at line 4"):
        prompt_packs.sections(dup)
    with pytest.raises(prompt_packs.PackError, match="bad section id 'Bad Id'"):
        prompt_packs.sections(pack("bad", "## A {#Bad Id}\n"))
    # the compiler reports it at the reference
    msg = err("${pack:dup#same}", resolve_pack=packs(dup=dup))
    assert msg.startswith("t.yaml:4: ${pack:dup#same}: dup.md:6: section id 'same'")


def test_every_shipped_pack_parses_into_sections():
    for p in prompt_packs.catalog():
        prompt_packs.sections(p)


# -- references ---------------------------------------------------------------


def test_a_reference_is_replaced_by_the_section_text():
    assert prompt_of("before\n${pack:demo-policy#receipt}\nafter") == (
        "before\n### Report the receipt\n\nQuote the receipt path in the report.\nafter")


def test_the_reference_works_in_every_position_a_fragment_does(home, tmp_path):
    """Task prompt, a fragment's body, a choose prompt -- and a task of an
    included file, compiled through the layers."""
    proj = tmp_path / "proj"
    v2 = proj / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    shutil.copy(FIXTURES / "pack-ref-demo.yaml", v2)
    (v2 / "lib.yaml").write_text(textwrap.dedent("""\
        cflow: 2
        name: lib
        kind: library
        fragments:
          lib-frag: "${pack:demo-policy#receipt}"
        """), encoding="utf-8")
    (v2 / "uses-lib.yaml").write_text(textwrap.dedent("""\
        cflow: 2
        name: uses-lib
        include: [lib]
        nodes:
          x: {title: X, prompt: "${frag:lib-frag}"}
        body: x
        """), encoding="utf-8")
    prompts = proj / ".claunch" / "prompts"
    prompts.mkdir()
    shutil.copy(FIXTURES / "demo-policy.md", prompts)

    chart = layers.load("pack-ref-demo", str(proj))
    sections = prompt_packs.sections(DEMO)
    assert chart.node("test").get("prompt") == (
        "Run the tests.\nTesting policy:\n" + TARGETED_FIRST + "\n")
    assert chart.node("report").get("prompt") == (
        "Write the report.\n" + sections["receipt"].text + "\n")
    choose = next(n for n in chart.nodes.values() if n.type == ir.T_CHOOSE)
    assert choose.get("prompt") == ("Is the round docs-only?\n"
                                    + sections["docs-only"].text + "\n")
    assert chart.meta["packs"] == {
        f"demo-policy#{sid}": {"source": prompt_packs.WORKSPACE,
                               "text_id": prompt_packs.text_id(sections[sid].text)}
        for sid in ("targeted-first", "receipt", "docs-only")}
    assert layers.load("uses-lib", str(proj)).node("x").get("prompt") == sections["receipt"].text


def test_the_text_id_follows_the_inlined_text():
    one = C("body: x\n", "nodes:\n  x: {prompt: '${pack:demo-policy#receipt}'}\n")
    edited = pack("demo-policy", "### Report {#receipt}\nother words\n")
    two = C("body: x\n", "nodes:\n  x: {prompt: '${pack:demo-policy#receipt}'}\n",
            resolve_pack=packs(demo_policy=edited))
    assert one.node("x").get("text_id") != two.node("x").get("text_id")


# -- errors -------------------------------------------------------------------


def test_a_reference_without_a_section_id_is_an_error():
    for ref in ("${pack:demo-policy}", "${pack:demo-policy#}"):
        msg = err(ref)
        assert msg.startswith("t.yaml:4: ") and "names no section" in msg, msg


def test_an_unknown_pack_is_an_error_with_file_and_line():
    msg = err("${pack:nope#a}")
    assert msg.startswith("t.yaml:4: unknown prompt pack 'nope' in ${pack:nope#a}"), msg


def test_an_unknown_section_is_an_error_that_lists_the_ids():
    msg = err("${pack:demo-policy#missing}")
    assert msg == ("t.yaml:4: prompt pack 'demo-policy' has no section 'missing' "
                   "(section ids: docs-only, receipt, targeted-first)")


def test_a_section_may_not_hold_a_reference_itself():
    for inner in ("${pack:demo-policy#receipt}", "${frag:f}"):
        nested = pack("nested", f"## A {{#a}}\nsee {inner}\n")
        msg = err("${pack:nested#a}", resolve_pack=packs(nested=nested, demo_policy=DEMO))
        assert "a pack section is literal text" in msg and inner in msg, msg


def test_a_workflow_without_references_reads_no_pack():
    def refuse(pack_id):
        raise AssertionError(f"read pack {pack_id}")
    chart = C("body: x\n", "fragments: {f: '${x.y}'}\nnodes:\n  x: {prompt: 'a ${frag:f}'}\n",
              resolve_pack=refuse)
    assert chart.node("x").get("prompt") == "a ${x.y}"
    assert "packs" not in chart.meta


def test_shipped_v2_definitions_compile_against_the_shipped_packs(home, tmp_path):
    """Every ${pack:} reference in a shipped definition names a section a
    shipped pack declares, and the inlined copy is that pack's."""
    from claude_launcher.cflow2 import frontend

    base = layers.live_package_dir()
    for path in sorted(base.glob("*.yaml")):
        chart = frontend.compile_file(path, resolve_include=lambda n: layers.find(n, str(tmp_path)),
                                      resolve_pack=layers.pack_resolver(str(tmp_path)))
        for ref, where in (chart.meta.get("packs") or {}).items():
            pack_id, _, sid = ref.partition("#")
            section = prompt_packs.sections(prompt_packs.shipped(pack_id))[sid]
            assert where == {"source": prompt_packs.PACKAGE,
                             "text_id": prompt_packs.text_id(section.text)}, (path.name, ref)


# -- layers: precedence and the compile cache --------------------------------


@pytest.fixture
def proj(home, tmp_path, monkeypatch):
    d = tmp_path / "proj"
    v2 = d / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "flow.yaml").write_text(
        "cflow: 2\nname: flow\nnodes:\n  w: {prompt: '${pack:demo-policy#receipt}'}\nbody: w\n",
        encoding="utf-8")
    shipped = tmp_path / "shipped-packs"
    shipped.mkdir()
    shutil.copy(FIXTURES / "demo-policy.md", shipped)
    monkeypatch.setattr(prompt_packs, "PACKAGE_DIR", shipped)
    monkeypatch.setattr(layers, "package_dir", lambda: tmp_path / "no-package-v2")
    monkeypatch.setattr(layers, "_COMPILED", OrderedDict())
    monkeypatch.setattr(cflow2_web, "_LISTS", {})
    return d


def _write(path: Path, text: str) -> None:
    """Write and move the mtime on, so a same-size edit inside one clock
    tick still changes the stat stamp."""
    before = path.stat().st_mtime_ns if path.exists() else 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    st = path.stat()
    if st.st_mtime_ns <= before:
        os.utime(path, ns=(st.st_atime_ns, before + 1_000_000))


def test_the_workspace_copy_of_a_pack_wins_over_the_shipped_one(proj):
    cwd = str(proj)
    chart = layers.load("flow", cwd)
    assert chart.node("w").get("prompt").endswith("Quote the receipt path in the report.")
    assert chart.meta["packs"]["demo-policy#receipt"]["source"] == prompt_packs.PACKAGE
    _write(proj / ".claunch" / "prompts" / "demo-policy.md",
           "---\ntitle: local\n---\n## Local receipt {#receipt}\nworkspace words\n")
    chart = layers.load("flow", cwd)
    assert chart.node("w").get("prompt") == "## Local receipt\nworkspace words"
    assert chart.meta["packs"]["demo-policy#receipt"]["source"] == prompt_packs.WORKSPACE


def test_editing_a_referenced_pack_recompiles_the_definition(proj):
    cwd = str(proj)
    first = layers.load("flow", cwd)
    assert layers.load("flow", cwd) is first
    listed = cflow2_web._stamp(cwd)
    shipped = prompt_packs.PACKAGE_DIR / "demo-policy.md"
    _write(shipped, shipped.read_text(encoding="utf-8").replace(
        "Quote the receipt path in the report.", "Quote the receipt PATH in the report."))
    second = layers.load("flow", cwd)
    assert second is not first
    assert second.node("w").get("prompt").endswith("Quote the receipt PATH in the report.")
    assert (second.meta["packs"]["demo-policy#receipt"]["text_id"]
            != first.meta["packs"]["demo-policy#receipt"]["text_id"])
    # the definition lists' cache moves with it (a row carries compile errors)
    assert cflow2_web._stamp(cwd) != listed


def test_removing_a_referenced_section_turns_the_definition_into_a_compile_error(proj):
    cwd = str(proj)
    layers.load("flow", cwd)
    shipped = prompt_packs.PACKAGE_DIR / "demo-policy.md"
    _write(shipped, shipped.read_text(encoding="utf-8").replace(" {#receipt}", ""))
    with pytest.raises(FrontendError, match=r"flow.yaml:4: prompt pack 'demo-policy' has no section 'receipt'"):
        layers.load("flow", cwd)
