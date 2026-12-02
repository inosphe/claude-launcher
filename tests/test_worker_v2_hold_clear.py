"""착지 확인 4의 `HOLD:` 마커에 해소 경로가 있다 (claunch-az237.36).

`BLOCKED @ <tip>:`와 `CHANGES REQUESTED @ <tip>:`는 해소 경로가 정의돼 있는데
`HOLD:`에는 없었다. 그래서 상위가 건 HOLD는 조건이 참이 돼도 착지마다
escalate가 됐다(실측 claunch-mhgd3.1, 2026-12-02: 부모 s7435가 03:55·04:02에
남긴 `HOLD: 사용자 결정 전 배정하지 않는다`는 사용자 결정과 부모의 `DECISION`
코멘트 뒤에도 남아 착지를 막았다).

이 파일이 고정하는 것:

1. 확인 4가 `CLEARED: hold @ <tip> — <무엇이 해소됐나>`를 읽어 HOLD를 풀 수
   있다는 것 — 마커보다 뒤에 있고, 작성 주체가 마커의 작성 주체와 같을 때.
2. tip 있는 HOLD는 같은 tip의 CLEARED만, tip 없는 HOLD는 작성 주체 일치로
   푼다는 두 갈래.
3. 다른 세션·명부 밖 세션·사람의 CLEARED는 무시하고 escalate를 유지한다는 것.
4. 마커보다 앞선 CLEARED는 풀지 않는다는 순서 요건.
5. 해소 줄이 없으면 지금처럼 escalate라는 기본값과 HOLD의 뜻(상위·사람의
   제동)이 유지된다는 것.
6. integration-request의 BLOCKED 해소 절이 HOLD 해소를 같은 규칙으로
   설명하고, 증거 묶음의 「미해소 제동 마커」 줄이 해소된 HOLD를 마커 꼴이
   아닌 문면(`해소 기록: ...`)으로 적는다는 것 — 그 줄을 다시 읽는 확인 4가
   해소 기록을 열린 제동으로 오인하지 않게 한다(claunch-gpgw1.1).

정의 문면이 실행 규칙의 정본이므로(에이전트가 이 프롬프트를 읽고 판정한다),
시험은 그 문면의 요건을 고정한다 — `tests/test_rework_gate_ordering.py`의
마커 표기 시험과 같은 방식이다.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import claude_launcher

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"


def _doc() -> dict:
    return yaml.safe_load(V2.read_text(encoding="utf-8"))


def _walk(o):
    if isinstance(o, dict):
        for key, value in o.items():
            if key == "prompt" and isinstance(value, str):
                yield value
            else:
                yield from _walk(value)
    elif isinstance(o, list):
        for item in o:
            yield from _walk(item)


def _words(text: str) -> str:
    return " ".join(text.split())


def _prompt_with(needle: str) -> str:
    for prompt in _walk(_doc()):
        if needle in prompt:
            return _words(prompt)
    raise AssertionError(f"no prompt in {V2.name} contains {needle!r}")


@pytest.fixture(scope="module")
def check4() -> str:
    """`land`의 착지 결정 프롬프트 — 확인 4 마커 표가 있는 자리."""
    return _prompt_with("내 이슈에 열린 제동 마커가 없다")


@pytest.fixture(scope="module")
def integration_request() -> str:
    return _prompt_with("남긴 마커는 다음 회차가 풀 수 있어야 한다")


# --------------------------------------------------------------------------- #
# 1·2. 두 갈래 판독 — 같은 tip의 CLEARED / tip 없는 HOLD의 작성 주체 일치
# --------------------------------------------------------------------------- #
def test_the_hold_marker_names_its_clear_line(check4: str):
    """확인 4는 HOLD의 해소 줄 꼴과 무엇이 해소됐는지를 함께 읽는다."""
    assert "`CLEARED: hold @ <tip> — <무엇이 해소됐나>`" in check4


def test_a_hold_with_a_tip_is_cleared_only_by_the_same_tip(check4: str):
    """tip 있는 HOLD는 같은 tip의 CLEARED만 푼다 — BLOCKED와 같은 규칙이다.
    다른 tip의 해소 줄이 마커를 풀면 마커가 가리키는 회차가 아니어도 착지가
    나가는데, 그 tip의 증거는 이 회차의 것이 아니다."""
    assert "`HOLD @ <tip>:`" in check4
    assert "같은 tip을 가리키는" in check4
    assert "다른 tip의 CLEARED는 이 마커를 풀지 않는다" in check4


def test_a_tip_less_hold_is_cleared_by_its_writer_after_the_marker(check4: str):
    """실측 마커 둘은 `@ <tip>`이 없었다. tip 없는 HOLD는 tip 일치를 요구할 수
    없으므로 작성 주체 일치와 순서로 판정한다."""
    assert "tip이 없는 `HOLD:`" in check4
    assert "작성 주체가 마커의 작성 주체와 같으면" in check4
    assert "마커보다 뒤에 있고" in check4


# --------------------------------------------------------------------------- #
# 3. 권한 검사 — 마커를 남기지 않은 세션(사람 포함)의 CLEARED는 무시
# --------------------------------------------------------------------------- #
def test_another_sessions_clear_is_ignored(check4: str):
    """완료 기준 2. 작성 주체가 마커와 다른 CLEARED는 제동을 풀지 않는다."""
    assert "작성 주체가 마커와 다른 CLEARED는 무시한다" in check4
    assert "다른 세션·명부 밖 세션·사람이 쓴 줄은 해소가 아니고" in check4


def test_a_person_written_clear_stays_escalated(check4: str):
    """사람인지 읽을 근거가 머리에 없으므로 확인 4의 기본값(모르면 escalate)을
    적용한다 — 사람은 escalate된 landing-review 질문에 답하는 경로가 있다."""
    assert "사람인지 읽을 근거가 코멘트 머리에 없으므로 escalate를 유지한다" in check4


# --------------------------------------------------------------------------- #
# 4. 순서 — CLEARED는 마커보다 뒤여야 한다
# --------------------------------------------------------------------------- #
def test_a_clear_before_the_marker_does_not_clear_it(check4: str):
    """BLOCKED 절의 순서 규칙과 같다. 앞선 CLEARED는 그 뒤의 HOLD를 풀지 않는다."""
    assert "마커보다 앞선 CLEARED도 풀지 않는다" in check4
    assert "해소 줄은 마커보다 뒤여야 한다" in check4


def test_every_open_hold_needs_its_own_clear(check4: str):
    """실측처럼 HOLD가 둘이면 하나의 CLEARED가 둘 다 풀지 않는다(각각 뒤에
    유효한 해소 줄이 있어야 한다)."""
    assert "열린 HOLD가 여럿이면 각각에 유효한 CLEARED가 있어야 하고" in check4
    assert "하나라도 없으면 escalate다" in check4


# --------------------------------------------------------------------------- #
# 5. HOLD의 뜻과 escalate 기본값은 그대로다
# --------------------------------------------------------------------------- #
def test_hold_keeps_its_meaning_and_escalate_default(check4: str):
    """해소 경로가 생겨도 HOLD는 상위·사람의 제동이고, 유효한 해소 줄이 없으면
    지금처럼 escalate다 — 세션이 자기 HOLD를 스스로 풀 수 있게 하지 않는다."""
    assert "상위 세션 또는 사람의 제동이다" in check4
    assert "이 세션은 스스로 풀 수 없고, 유효한 해소 줄이 없으면 지금 escalate다" in check4


# --------------------------------------------------------------------------- #
# 6. 정의 문면의 나머지 두 자리 — BLOCKED 해소 절과 증거 묶음
# --------------------------------------------------------------------------- #
def test_integration_request_explains_how_hold_is_cleared(integration_request: str):
    """integration-request의 BLOCKED 해소 절이 HOLD에도 같은 꼴과 자격을
    적용한다고 적는다. 한 자리에만 적으면 다음 사람이 나머지 자리를 안 고친다."""
    assert "`HOLD:`도 같은 꼴로 푼다" in integration_request
    assert "`CLEARED: hold @ <tip> — <무엇이 해소됐나>`" in integration_request
    assert "작성 주체가 다른 CLEARED" in integration_request
    assert "마커보다 앞선 CLEARED도 풀지 않는다" in integration_request


def test_the_bundle_warns_about_marker_words_at_the_line_start(integration_request: str):
    """claunch-mhgd3.1 실측: 코드 판독기는 불릿 뒤의 `CHANGES REQUESTED`도
    마커로 읽는다. 묶음 문면이 그 함정을 피하라고 안내해야 한다 — 안내가 없으면
    「없음」을 적으려는 사람이 마커 낱말을 불릿에 그대로 옮겨 착지를 막는다.
    기존 시험(`test_a_marker_may_be_indented_or_a_bullet`)이 그 판독 자체를
    고정하므로 여기서는 문면의 안내만 잰다. 목록은 셋이다 — `review_marker.py`의
    정규식이 `REVIEWED: pass`·`CHANGES REQUESTED`·`REVIEW SKIPPED` 셋뿐이고
    `BLOCKED`는 종료 코드 이름, `HOLD`는 그 파일에 없다(재심 지적, s7435-av-1)."""
    assert "불릿 `- `·`* `까지 허용" in integration_request
    assert "`CHANGES REQUESTED`·`REVIEWED: pass`· `REVIEW SKIPPED` **셋만** 찾는다" in integration_request
    assert "`BLOCKED`는 그 파일에서 종료 코드" in integration_request
    assert "「미해소 마커」 줄은 반드시 `미해소 마커:`" in integration_request
    assert "불릿 뒤에 마커 낱말을 두지 않는다" in integration_request


def test_the_bundle_names_both_readers_and_their_different_ranges(integration_request: str):
    """리뷰 지적(재심, s7435-av-1): 코드 게이트는 셋을 줄 머리에서 읽고 확인 4는
    코멘트 산문에서 마커 낱말(여기에는 `HOLD`·`BLOCKED`도 든다)을 줍는다.
    두 판독기의 범위와 낱말 목록이 다르다는 사실을 적지 않으면 다음 사람이
    코드 게이트 목록을 넓히거나, 반대로 산문 인용이 안전하다고 읽는다."""
    assert "판독기는 둘이고 범위도 읽는 낱말도 다르다" in integration_request
    assert "보드 코멘트의 **산문을 읽어**" in integration_request
    assert "확인 4가 마커로 보는 낱말은 `CHANGES REQUESTED`·`HOLD`·`BLOCKED` 셋이다" in integration_request
    assert "「없음」 줄과 해소 기록 줄에는 그 낱말을 인용하지 않고 뜻으로 쓴다" in integration_request


def test_a_requirement_line_is_the_exception_to_the_no_quoting_rule(integration_request: str):
    """재심 지적(s7435-av-1): 「어디에도 인용하지 않는다」는 같은 항목이 요구하는
    `미해소 마커: <종류> @ <tip>` 줄과 충돌한다 — 그 줄의 `<종류>` 자리에는
    마커 이름이 반드시 들어간다. 금지는 「없음」·해소 기록 줄로 한정되고
    미해소 마커 줄은 예외라는 것이 문면에 있어야 두 문장을 함께 지킬 수 있다."""
    assert "예외는 「미해소 마커」 줄이다" in integration_request
    assert "`<종류>` 자리에 마커 이름을 그대로 쓴다" in integration_request
    assert "인용 금지는 그 밖의 줄에만 적용된다" in integration_request


def test_the_evidence_bundle_records_a_cleared_hold(integration_request: str):
    """상위가 보드에서 마커만 보고 아직 제동이 걸린 것으로 읽지 않도록,
    증거 묶음의 「미해소 제동 마커」 줄이 해소된 HOLD를 적는다. 그 줄은 마커
    꼴이 아니어야 한다 — 확인 4가 그 코멘트를 다시 읽으므로 `HOLD @ <tip>`
    꼴로 적으면 워커가 쓴 해소 기록이 열린 제동으로 되살아난다(재심 지적)."""
    assert "`해소 기록: 앞선 상위 제동 @ <tip> — <시각> <작성자의 해소 줄>로 풀림`" in integration_request
    assert "`해소 기록: 앞선 상위 제동 — ...`" in integration_request
    assert "미해소로 세지 않고" in integration_request
    # 해소 기록을 마커 꼴로 적으라고 시키는 문면이 남아 있으면 안 된다.
    assert "`HOLD @ <tip> — CLEARED" not in integration_request
    assert "`HOLD — CLEARED" not in integration_request
