"""The definition-reference check in ``improv-worker-v2`` (claunch-kl3pv).

The post-merge sweep 0be10e30 failed five tests; four of them were tests or
harnesses that held a *definition* by name or string -- a removed prompt
phrase, a step id that moved under a new loop, two JS functions a harness
had no stub for -- while the merge that changed the definition fixed some
of its readers and not those (claunch-kfjq4.1.1). The related-surfaces
sentence and the targeted selection both connect by *file* name, so neither
reached them.

The user chose a self-check by the worker (th-dd14ab m-2cc1157a) done by a
command procedure, with the files found added to the targeted run and the
count reported (m-60b66b0d, approved in m-a522bfad). These tests pin that
the canon says so in the two places it has to: the ``review`` step, where
the modules for the targeted run are chosen, and the landing request's
evidence bundle, where the reviewer and the leader read the result.
"""

from __future__ import annotations

from pathlib import Path

import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, layers

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"

SENTENCE = "정의 참조: 이름 K개(생략 S개, 광범위 W개), 찾은 파일 N개 / 그중 실행한 파일 R개"


def _doc() -> dict:
    return yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_the_review_step_names_the_commands_and_the_cap():
    prompt = _flat(_doc()["nodes"]["review"]["prompt"])
    assert "정의 참조: 바꾼 이름을 부르는 테스트·하네스를 찾는다" in prompt
    # the procedure is commands, not a judgement
    assert "git diff <기준> -U0" in prompt
    assert "git grep -n -w -F -e '<이름>' -- tests/" in prompt
    assert "git grep -n -F -e '<구절>' -- tests/" in prompt
    # harnesses are in the search, and are run through their pytest module
    assert "tests/web/" in prompt and "tests/test_web_topology.py" in prompt
    # the time cap and what to keep when it is reached
    assert "이름은 20개까지다" in prompt and "생략한 수를 적는다" in prompt
    # every hit is disposed of in one of three ways
    for way in ("이번 diff에서 고쳤다", "표적 실행 모듈 목록(modules)에 더했다", "그대로 유효: <사유>"):
        assert way in prompt


def test_an_added_name_is_searched_through_its_neighbours():
    """A new name has no test calling it yet, so its own grep is always 0;
    the harness that lists the file's definitions is found through the
    nearest existing ones (review of a64cc2554: windowEnforcementCard 0 files,
    its neighbour wslRegStubCard 1 -- the harness that lacked the stub)."""
    prompt = _flat(_doc()["nodes"]["review"]["prompt"])
    assert "추가된 이름은 이웃 이름으로 찾는다" in prompt
    assert "가장 가까운 **기존** 정의 이름 앞뒤 하나씩" in prompt
    assert "git diff <기준> -U3" in prompt
    assert "`wslRegStubCard`" in prompt


def test_a_name_with_many_hits_is_narrowed_then_reported_as_broad():
    """A per-name file cap with two narrowing steps and a visible remainder
    (review of a64cc2554: `workspace` hits 151 files)."""
    prompt = _flat(_doc()["nodes"]["review"]["prompt"])
    assert "이름 하나당 파일은 20개까지다" in prompt
    assert """git grep -l -F -e "'<이름>'" -e '"<이름>"' -- tests/""" in prompt
    assert "이름이 정의된 파일의 이름(확장자 없는 stem" in prompt
    assert "`광범위: <이름> <파일 수>개`" in prompt


def test_the_review_step_reports_the_sentence():
    node = _doc()["nodes"]["review"]
    assert SENTENCE in _flat(node["prompt"])
    done = _flat(node["done_when"])
    assert SENTENCE in done and "정의 참조: 바꾼 정의 없음" in done
    # optional, so a report written before this field still validates
    assert node["returns"]["ok"]["refs"] == "str?"


def test_the_compiled_review_task_carries_the_field():
    chart = layers.load("improv-worker-v2")
    [review] = [n for n in chart.nodes.values() if n.label == "review" and n.type == "task"]
    assert "정의 참조" in review.get("prompt")
    assert "refs" in review.get("returns")["ok"]


def test_the_landing_request_carries_the_sentence():
    prompt = _flat(_doc()["nodes"]["integration-request"]["prompt"])
    assert "정의 참조(claunch-kl3pv)" in prompt
    assert "result.review.value.refs" in prompt
    assert SENTENCE in prompt
    assert "정의 참조: 미실행" in prompt
