"""Prompts and the declarations they describe cannot drift (claunch-az237.34).

The relation sentence of ``improv-child-spawn-v2`` copied ``default: stacked``
from the workflow it fed, and the day that default was removed (claunch-7l7z7)
the sentence had to be corrected by hand. Two mechanisms end that second copy:
a compile-time reference (``{{inputs.<name>.<field>}}``) that the frontend
fills from the declaration, and a check that compares a hand-written claim on
one line with the declaration it names.

Pinned here: the reference follows the declaration when it changes, an unknown
name or field is a compile error, a leftover reference is a check error, the
real stale sentence is caught, a matching sentence is not, every packaged v2
definition compiles and passes the check, and the document table is generated
rather than typed.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

import claude_launcher
from claude_launcher.cflow2 import check, declrefs, frontend

ROOT = Path(__file__).resolve().parents[1]
V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2"
SCRIPT = ROOT / "tools" / "sync_input_docs.py"

#: A workflow whose prompt states its input's default and set_by by reference.
FIXTURE = """cflow: 2
name: fixture
kind: workflow
inputs:
  relation:
    type: enum
    choices: [stacked, independent]
    set_by: [user, agent]
{default}
nodes:
  a:
    title: t
    prompt: |
      관계의 기본값은 {{{{inputs.relation.default}}}}이고 set_by는 {{{{inputs.relation.set_by}}}}다.
    done_when: |
      끝
body:
  seq: [a]
"""

#: The sentence as it stood before claunch-7l7z7 (git show 95797c63b^): the
#: copy of a default the declaration no longer holds.
OLD_RELATION = """cflow: 2
name: old
kind: procedure
params:
  relation:
    type: str
    required: true
nodes:
  spawn:
    title: t
    prompt: |
      relation을 생략하지 않는다 — improv-worker-v2의 기본값은 stacked다.
    done_when: |
      끝
body:
  seq: [spawn]
"""


def _compile(text: str, source: str = "fixture.yaml"):
    return frontend.compile_text(text, source=source)


def _errors(chart):
    return [f for f in check.check(chart) if f.level == check.ERROR]


def _codes(chart):
    return [f.code for f in check.check(chart)]


@pytest.fixture(scope="module")
def sync_docs():
    spec = importlib.util.spec_from_file_location("sync_input_docs", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# -- the reference is generated from the declaration ---------------------------
def test_a_default_reference_follows_the_declaration():
    stacked = _compile(FIXTURE.format(default="    default: stacked"))
    prompt = stacked.node("a").get("prompt")
    assert "기본값은 stacked이고" in prompt
    assert "set_by는 agent, user다" in prompt

    independent = _compile(FIXTURE.format(default="    default: independent"))
    assert "기본값은 independent이고" in independent.node("a").get("prompt")
    assert "stacked" not in independent.node("a").get("prompt")


def test_an_undeclared_default_renders_as_none():
    chart = _compile(FIXTURE.format(default=""))
    assert "기본값은 없음이고" in chart.node("a").get("prompt")


# -- the type reference follows the declaration (claunch-az237.34.2) ----------
def _type_reference(default: str = "    default: stacked") -> str:
    """The fixture, reading ``type`` where it read ``default``."""
    return FIXTURE.format(default=default).replace(
        "{{inputs.relation.default}}", "{{inputs.relation.type}}")


def test_a_type_reference_renders_the_declared_type():
    """The third declaration axis: ``type`` is a readable field, so the
    prompt carries the declared ``enum``. Removing ``type`` from
    ``FIELDS['inputs']`` makes this red -- compilation then raises
    ``no field`` (the companion test below pins that error)."""
    chart = _compile(_type_reference())
    assert "기본값은 enum이고" in chart.node("a").get("prompt")


def test_an_undeclared_type_renders_as_string():
    """An input with no ``type`` is a string: the fixture's declaration drops
    its ``type`` line (and its ``choices``, which only apply to enums) and
    the reference still resolves."""
    text = _type_reference().replace("    type: enum\n", "").replace(
        "    choices: [stacked, independent]\n", "")
    chart = _compile(text)
    assert "기본값은 string이고" in chart.node("a").get("prompt")


def test_removing_type_from_the_field_table_is_a_no_field_error(monkeypatch):
    """The pin behind the two tests above: if ``type`` leaves
    ``FIELDS['inputs']`` the reference is a compile error, not a silently
    unresolved value -- ``render`` rejects the field with ``no field``."""
    monkeypatch.setitem(
        declrefs.FIELDS, "inputs",
        tuple(f for f in declrefs.FIELDS["inputs"] if f != "type"))
    with pytest.raises(frontend.FrontendError, match="no field"):
        _compile(_type_reference())


def test_the_compiled_prompt_carries_no_reference_and_a_new_text_id():
    chart = _compile(FIXTURE.format(default="    default: stacked"))
    node = chart.node("a")
    assert "{{" not in node.get("prompt")
    # text_id is the content id of the text a task carries (docs 2.1): it is
    # recomputed from the substituted prompt, not the template
    assert node.get("text_id") != ""


def test_an_unknown_name_is_a_compile_error():
    broken = FIXTURE.format(default="    default: stacked").replace(
        "{{inputs.relation.default}}", "{{inputs.ghost.default}}")
    with pytest.raises(frontend.FrontendError, match="ghost"):
        _compile(broken)


def test_an_unknown_field_is_a_compile_error():
    broken = FIXTURE.format(default="    default: stacked").replace(
        "{{inputs.relation.default}}", "{{inputs.relation.colour}}")
    with pytest.raises(frontend.FrontendError, match="colour"):
        _compile(broken)


def test_a_malformed_reference_left_behind_is_a_compile_error():
    broken = FIXTURE.format(default="    default: stacked").replace(
        "{{inputs.relation.default}}", "{{inputs.relation}}")
    with pytest.raises(frontend.FrontendError, match="not a declaration reference"):
        _compile(broken)


def test_check_reports_a_reference_the_compiler_left_behind():
    chart = _compile(FIXTURE.format(default="    default: stacked"))
    chart.node("a").props["prompt"] = "기본값은 {{inputs.relation.default}}이다"
    findings = [f for f in check.check(chart) if f.code == "unresolved-decl-ref"]
    assert len(findings) == 1
    assert "{{inputs.relation.default}}" in findings[0].message


# -- the prose check, on the real stale sentence ------------------------------
def test_the_stale_relation_sentence_is_caught():
    chart = _compile(OLD_RELATION, source="old.yaml")
    drift = [f for f in check.check(chart) if f.code == "input-prose-drift"]
    assert len(drift) == 1
    assert "relation" in drift[0].message and "stacked" in drift[0].message


def test_the_check_says_what_it_cannot_see():
    """A green run over prose is not "no drift exists": the limits travel
    with each finding and with validate's output (claunch-az237.34)."""
    chart = _compile(OLD_RELATION, source="old.yaml")
    drift = [f for f in check.check(chart) if f.code == "input-prose-drift"][0]
    assert "Korean prose values" in drift.message
    assert declrefs.PROSE_LIMITS in drift.message


def test_a_matching_hand_written_claim_is_not_flagged():
    text = """cflow: 2
name: ok
kind: workflow
inputs:
  relation: {type: enum, choices: [stacked, independent], default: stacked}
nodes:
  a:
    title: t
    prompt: |
      relation의 기본값은 stacked다.
    done_when: |
      끝
body:
  seq: [a]
"""
    assert "input-prose-drift" not in _codes(_compile(text))


def test_a_set_by_claim_that_disagrees_is_flagged():
    text = """cflow: 2
name: ok
kind: workflow
inputs:
  relation: {type: string, set_by: [agent]}
nodes:
  a:
    title: t
    prompt: |
      relation은 set_by: [user] 로 런 도중에 바꾼다.
    done_when: |
      끝
body:
  seq: [a]
"""
    drift = [f for f in check.check(_compile(text)) if f.code == "input-prose-drift"]
    assert len(drift) == 1 and "set_by" in drift[0].message


def test_a_line_naming_two_declarations_is_left_alone():
    """The claim cannot be attributed when two declared names share the line;
    the check stays quiet rather than guess (and the limits say why)."""
    text = """cflow: 2
name: ok
kind: workflow
inputs:
  relation: {type: string}
  issue: {type: string}
nodes:
  a:
    title: t
    prompt: |
      issue와 relation의 기본값은 stacked다.
    done_when: |
      끝
body:
  seq: [a]
"""
    assert "input-prose-drift" not in _codes(_compile(text))


# -- every packaged definition -------------------------------------------------
def test_every_packaged_v2_definition_compiles_and_passes_the_check():
    files = sorted(V2.glob("*.yaml"))
    charts = [_compile(p.read_text(encoding="utf-8"), source=str(p)) for p in files]
    # the loop really ran (a zero-iteration loop would pass the "no findings"
    # assertion too, so the count is part of the claim)
    assert len(charts) == len(files) >= 39
    prose_lines = 0
    declared = 0
    for chart in charts:
        declared += len((chart.meta or {}).get("inputs") or {}) + len(chart.params or {})
        for _, _, text in declrefs.prose_of_chart(chart):
            prose_lines += len(text.splitlines())
        errors = _errors(chart)
        assert not errors, [f"{chart.name}: {f}" for f in errors]
    assert declared > 0
    assert prose_lines > 1000


# -- the document table is generated -------------------------------------------
def test_the_docs_table_is_current(sync_docs):
    assert sync_docs.main(["--check"]) == 0


def test_the_generator_rewrites_only_its_block(sync_docs, tmp_path):
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "one-v2.yaml").write_text(
        "cflow: 2\nname: one\ninputs:\n  a: {type: int, default: 3}\n", encoding="utf-8")
    doc = tmp_path / "doc.md"
    doc.write_text("intro\n" + sync_docs.BEGIN + "\n" + sync_docs.END + "\nfooter\n",
                   encoding="utf-8")
    assert sync_docs.main(["--doc", str(doc), "--defs", str(defs)]) == 0
    text = doc.read_text(encoding="utf-8")
    assert text.startswith("intro\n") and text.endswith("footer\n")
    assert "| one-v2 | a | int |  | 3 | - |" in text
    assert sync_docs.main(["--check", "--doc", str(doc), "--defs", str(defs)]) == 0
    # a declaration change without a regeneration is drift, not silence
    (defs / "one-v2.yaml").write_text(
        "cflow: 2\nname: one\ninputs:\n  a: {type: int, default: 4}\n", encoding="utf-8")
    assert sync_docs.main(["--check", "--doc", str(doc), "--defs", str(defs)]) == 1
