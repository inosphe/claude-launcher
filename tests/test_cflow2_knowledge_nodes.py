"""improv-worker-v2's knowledge nodes (claunch-269q1).

knowledge-recall stands after category-tag and runs only when the start input
knowledge_recall is true (default false: the A/B arm without recall);
knowledge-record stands after category-refresh and runs unless
knowledge_record is false (default true). These tests take the two cond
blocks out of the real definition and drive them through the runtime, so a
change to either guard is measured, not restated.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, inputs, layers, runtime

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"


def _doc():
    return yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)


def _find(tree, ident):
    """The list holding the combinator with this id, and its index there."""
    if isinstance(tree, list):
        for i, item in enumerate(tree):
            if isinstance(item, dict) and item.get("id") == ident:
                return tree, i
            found = _find(item, ident)
            if found:
                return found
    elif isinstance(tree, dict):
        for value in tree.values():
            found = _find(value, ident)
            if found:
                return found
    return None


def test_inputs_are_human_switches_recall_off_record_on():
    sch = layers.load("improv-worker-v2").meta["inputs"]
    assert sch["knowledge_recall"]["type"] == sch["knowledge_record"]["type"] == "bool"
    assert sch["knowledge_recall"]["default"] is False
    assert sch["knowledge_record"]["default"] is True
    for name in ("knowledge_recall", "knowledge_record"):
        assert sch[name]["set_by"] == ["user"], name


def test_nodes_stand_right_after_the_category_nodes():
    doc = _doc()
    for ident, before, task in (("knowledge-pre", "category-tag", "knowledge-recall"),
                                ("knowledge-post", "category-refresh", "knowledge-record")):
        found = _find(doc["procedures"], ident) or _find(doc["body"], ident)
        assert found, ident
        seq, i = found
        assert seq[i - 1] == before
        assert seq[i]["cond"][0]["then"] == [task]
    labels = {n.label for n in layers.load("improv-worker-v2").nodes.values()}
    assert {"knowledge-recall", "knowledge-record", "glossary-draft"} <= labels
    # claunch-ar8jn: the glossary drafts stand right after the knowledge
    # records and before the round report.
    seq, i = _find(doc["procedures"], "glossary-post") or _find(doc["body"], "glossary-post")
    assert seq[i - 1]["id"] == "knowledge-post" and seq[i + 1] == "round-report"
    assert seq[i]["cond"][0]["then"] == ["glossary-draft"]


def _raw(name):
    """The YAML of a bundled v2 definition, before compiling."""
    return yaml.load((V2.parent / f"{name}.yaml").read_text(encoding="utf-8"),
                     Loader=frontend._Loader)


#: (procedure, its task) that file each kind of draft (claunch-az237.1).
DRAFTERS = {"category-intake": ("improv-category-v2", "tag"),
            "category-wrapup": ("improv-category-v2", "refresh"),
            "knowledge": ("improv-knowledge-v2", "record"),
            "glossary": ("improv-glossary-v2", "draft")}


def _prompt(key):
    proc, task = DRAFTERS[key]
    return _raw(proc)["nodes"][task]["prompt"]


def _compiled(key):
    proc, task = DRAFTERS[key]
    return {n.label: n for n in layers.load(proc).nodes.values()}[task].props["prompt"]


def test_wrapup_nodes_draft_instead_of_writing_the_stores():
    """claunch-ar8jn: category, knowledge and glossary entries go to the
    session's wrap-up drafts; the stores are written by the user's confirm.
    claunch-az237.1: the text lives in the procedures and their library."""
    frag = _raw("improv-bookkeeping-common")["fragments"]["category-tag"]
    assert "wrapup_draft {kind: category" in frag and "직접 부르지 않는다" in frag
    assert "즉시 반영이다" not in frag
    assert "wrapup_draft {kind: knowledge" in _prompt("knowledge")
    assert "직접 부르지 않는다" in _prompt("knowledge")
    assert "wrapup_draft {kind: glossary" in _prompt("glossary")
    sch = layers.load("improv-worker-v2").meta["inputs"]
    assert sch["glossary_draft"]["default"] is True and sch["glossary_draft"]["set_by"] == ["user"]


def test_category_drafts_are_confirmed_automatically_and_the_second_call_skips_a_same_placement():
    """claunch-vgzxn: a category placement is filed with auto, so a round that
    calls the fragment twice (category-tag, then category-refresh) writes the
    tree once. The second call must not re-confirm an identical placement --
    that is what '카테고리에 두번 access' was. Knowledge and glossary keep
    waiting on the user (claunch-ar8jn)."""
    frag = _raw("improv-bookkeeping-common")["fragments"]["category-tag"]
    for phrase in ("auto: true", "wrapup_list {settled: true}",
                   "아무것도 남기지 않고", "settled_by: auto",
                   'OPEN = ("draft", "failed")'):
        assert phrase in frag, phrase
    # The knowledge and glossary procedures must still send the user to the pane.
    for key in ("knowledge", "glossary"):
        prompt = _prompt(key)
        assert "auto: true" not in prompt, key
        assert "사용자가" in prompt and "확정" in prompt, key
    # Both category tasks read the one fragment, so the rule has one home.
    for key in ("category-intake", "category-wrapup"):
        assert "${frag:category-tag}" in _prompt(key), key
    assert "auto: true" in _compiled("category-intake")


def test_category_placement_names_the_owner_not_the_fork():
    """claunch-az237.1 (parent review m-787c198e): until claunch-az237.3 the
    daemon places the drafting session when a payload omits items, and the
    drafting session of a forked call is the fork. The fragment makes every
    payload name the owner and the round's issue, and the second call reads
    the owner's placement off the tree -- a fork's wrapup_list does not show
    an earlier call's confirmed draft."""
    frag = _raw("improv-bookkeeping-common")["fragments"]["category-tag"]
    assert "`items`는 생략하지 않는다." in frag
    assert 'ref: "${params.owner}"' in frag and 'ref: "${params.issue}"' in frag
    assert "items_for" in frag
    assert "`items`를 생략하면 남기는 시점의 이 세션과 그 이슈가 대상이 된다" not in frag
    assert "트리가 기준이다" in frag
    compiled = _compiled("category-intake")
    assert "${frag:" not in compiled and 'ref: "${params.owner}"' in compiled
    params = layers.load("improv-category-v2").params
    assert params["owner"]["required"] is True


def test_rounds_retroactively_fix_the_drafts_earlier_rounds_left():
    """claunch-oqn6t: the three draft steps carry one shared retro-fix
    procedure, so a later round corrects or withdraws an earlier round's
    still-open draft instead of only appending a new one."""
    frag = _raw("improv-bookkeeping-common")["fragments"]["retro-fix"]
    # full: the check compares each draft's payload, and wrapup_list answers
    # with titles only without it (claunch-2ybw3.5)
    for phrase in ('wrapup_list {settled: true, full: true}', 'wrapup_update {id, revision, payload}',
                   'wrapup_withdraw {id, revision}', 'OPEN = ("draft", "failed")',
                   '`wrapup_withdraw` 가운데'):
        assert phrase in frag, phrase
    # claunch-oqn6t review: supersedes takes the record id a confirm wrote
    # (applied.id), not the draft id -- knowledge._supersede ignores an id it
    # cannot find, so the old record would stay active and say nothing.
    assert 'applied.id' in frag and 'wd-…' in frag
    assert 'knowledge._supersede' in frag
    assert 'supersedes: <그 id>' not in frag
    # claunch-az237.1: a fork sees only its own drafts; the step says so.
    assert "fork" in frag and "claunch-az237.3" in frag
    for key in ("category-wrapup", "knowledge", "glossary"):
        assert "${frag:retro-fix}" in _prompt(key), key
    # The reference alone proves nothing about what a session reads: the
    # compiled prompt must carry the procedure's text.
    for key in ("category-wrapup", "knowledge", "glossary"):
        prompt = _compiled(key)
        assert "소급 점검: 앞 회차가 남긴 임시본" in prompt, key
        assert "wrapup_withdraw {id, revision}" in prompt, key
    assert "소급 점검" not in _compiled("category-intake")


def _run(tmp_path, monkeypatch, values):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _doc()
    pre = _find(doc["procedures"], "knowledge-pre") or _find(doc["body"], "knowledge-pre")
    post = _find(doc["procedures"], "knowledge-post") or _find(doc["body"], "knowledge-post")
    gloss = _find(doc["procedures"], "glossary-post") or _find(doc["body"], "glossary-post")
    doc["body"] = ["category-tag", pre[0][pre[1]], "category-refresh", post[0][post[1]], gloss[0][gloss[1]]]
    doc.pop("spec", None)
    for name in ("category-tag", "category-refresh"):
        doc["nodes"][name] = {"prompt": name}
    # The bookkeeping prompts read the intake's goal; the fixture has no intake.
    for name in ("knowledge-recall", "knowledge-record", "glossary-draft"):
        doc["nodes"][name]["prompt"] = name
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    chart = inputs.apply(chart, values)
    kw = {"cwd": str(tmp_path), "scope": "knowledge", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    seen = []
    while st["status"] != "done":
        [task] = st["tasks"]
        seen.append(task["label"])
        value = {"knowledge-recall": {"records": [], "note": "", "query": "q"},
                 "knowledge-record": {"draft_ids": [], "note": ""},
                 "glossary-draft": {"draft_ids": [], "note": "", "pending": 0}}.get(task["label"], {})
        st = runtime.report(task["instance"], "ok", value, **kw)
    return seen


@pytest.mark.parametrize("values, expected", [
    ({}, ["category-tag", "category-refresh", "knowledge-record", "glossary-draft"]),
    ({"knowledge_recall": True}, ["category-tag", "knowledge-recall", "category-refresh", "knowledge-record",
                                  "glossary-draft"]),
    ({"knowledge_recall": True, "knowledge_record": False}, ["category-tag", "knowledge-recall", "category-refresh",
                                                             "glossary-draft"]),
    ({"knowledge_record": False}, ["category-tag", "category-refresh", "glossary-draft"]),
    ({"glossary_draft": False}, ["category-tag", "category-refresh", "knowledge-record"]),
])
def test_switches_route_the_two_nodes(tmp_path, monkeypatch, values, expected):
    assert _run(tmp_path, monkeypatch, values) == expected
