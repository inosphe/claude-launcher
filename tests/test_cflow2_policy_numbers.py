"""A packaged v2 workflow states no test-policy number of its own
(claunch-5flfc).

The numbers of the test policy (the targeted-run budget, the reserves inside
it, the sample rate, the harness wait budget) live in the ``test-policy``
prompt pack. A step that needs one inlines the pack section
(``${pack:test-policy#<id>}``, docs/cflow-v2.md 2.5.1), so a policy change is
one edit to the pack. A number typed into a workflow is a second copy, and
the second copy is the one that goes stale (claunch-hnv43 found the budget
restated in two workflows and CLAUDE.md).

This is a check on what the workflow text may contain, not on what it says:
it fails on a policy number written next to the words that name it, and
passes on every other sentence.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List, NamedTuple

import pytest

from claude_launcher import prompt_packs
from claude_launcher.cflow2 import layers

PACK = "test-policy"


class Rule(NamedTuple):
    #: the pack section that holds the number
    section: str
    #: what the number is, for the failure message
    what: str
    pattern: "re.Pattern[str]"


#: a number of seconds. A Korean particle may follow the unit directly
#: ("60 s를"), so the end is "no Latin letter or digit next", not a word
#: boundary; the start keeps an id such as ``claunch-7s4sr`` out.
_SECS = r"(?<![\w.-])\d+\s*(?:s|초)(?![A-Za-z0-9])"

_MS = r"(?<![\w.-])\d+\s*ms(?![A-Za-z0-9])"

#: checked in this order, one finding per line: the harness rule first, so a
#: line about the harness wait budget is not reported as the run budget
RULES = (
    Rule("browser-playwright", "the harness wait budget",
         re.compile(rf"{_MS}[^\n]{{0,20}}?(?:대기|예산|budget|wait)"
                    rf"|(?:대기 예산|wait budget|HARNESS_TIMEOUT_MS)[^\n]{{0,20}}?\b\d+"
                    rf"|(?:하네스|harness|첫 프레임|first frame)[^\n]{{0,30}}?{_SECS}", re.I)),
    Rule("budget", "a reserve inside the targeted-run budget",
         re.compile(rf"몫으로\s*{_SECS}|{_SECS}를?\s*남긴|reserve[^\n]{{0,20}}?{_SECS}",
                    re.I)),
    Rule("budget", "the targeted-run time budget",
         re.compile(rf"(?:예산|budget)[^\n]{{0,30}}?{_SECS}"
                    rf"|{_SECS}[^\n]{{0,15}}?(?:예산|budget)", re.I)),
    Rule("sampling", "the sample rate",
         re.compile(r"(?:sample[-_ ]rate|표본 비율|sampling:)[^\n]{0,15}?\b0\.\d+", re.I)),
)


def findings(name: str, text: str) -> List[str]:
    """One line per policy number ``text`` states, naming the section to
    inline instead."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        for rule in RULES:
            if rule.pattern.search(line):
                out.append(f"{name}:{n}: states {rule.what} directly; inline "
                           f"${{pack:{PACK}#{rule.section}}} where the step needs it "
                           f"instead: {line.strip()}")
                break
    return out


def _packaged() -> List[Path]:
    return sorted(layers.live_package_dir().glob("*.yaml"))


def test_every_rule_names_a_section_the_pack_declares():
    ids = prompt_packs.sections(prompt_packs.shipped(PACK))
    assert {r.section for r in RULES} <= set(ids)


@pytest.mark.parametrize("path", _packaged(), ids=lambda p: p.name)
def test_a_packaged_v2_workflow_states_no_policy_number(path):
    found = findings(path.name, path.read_text(encoding="utf-8"))
    assert not found, "\n".join(found)


@pytest.mark.parametrize("line, section", [
    ("표적 실행(sampling·partial)은 시간 예산(기본 300 s) 안에서 돈다.", "budget"),
    ("`--budget 600`으로 늘린다. 예산은 600초다.", "budget"),
    ("1단계는 2단계 몫으로 60 s를 남긴다.", "budget"),
    ("표본 비율은 `--sample-rate 0.25`다.", "sampling"),
    ("하네스는 대기 예산 15000 ms로 한 번 돈다.", "browser-playwright"),
    ("첫 프레임을 15 s 기다린다.", "browser-playwright"),
])
def test_a_policy_number_is_reported_with_its_section(line, section):
    found = findings("w.yaml", "x\n" + line)
    assert len(found) == 1
    assert found[0].startswith("w.yaml:2:")
    assert f"${{pack:{PACK}#{section}}}" in found[0]


@pytest.mark.parametrize("line", [
    "300초 안에 답하지 않으면 accept와 같이 진행한다.",
    "poll: {seconds: 60, strategy: fibonacci, max: 300}",
    "재작업 예산(자율 3회)은 이미 다 썼다.",
    "${pack:test-policy#budget}",
])
def test_a_number_that_is_not_a_policy_number_passes(line):
    assert findings("w.yaml", line) == []
