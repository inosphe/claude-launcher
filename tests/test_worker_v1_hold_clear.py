"""v1 착지 확인 4의 `HOLD:` 마커에 해소 경로가 있다 (claunch-jugu9).

v2(`improv-worker-v2.yaml`)는 claunch-az237.36에서 `HOLD:`를 두 갈래로 풀도록
고쳤는데, v1(`improv-worker.yaml`)의 착지 확인 4에는 「이 세션은 풀 수 없다.
있으면 지금 escalate다」만 남아 있었다. 그래서 상위가 건 `HOLD:`는 조건이
참이 돼도 착지마다 escalate가 됐다(실측 claunch-mhgd3.1).

이 파일이 고정하는 것(부모 s7435와 합의한 계획, th-048331):

1. 확인 4가 `CLEARED: hold @ <tip> — <무엇이 해소됐나>`를 읽어 `HOLD:`를 풀 수
   있다는 것 — 마커보다 뒤에 있고, 작성 주체가 마커의 작성 주체와 같을 때.
2. tip 있는 HOLD는 같은 tip의 CLEARED만, tip 없는 HOLD는 작성 주체 일치로
   푼다는 두 갈래.
3. 판정 주체는 확인 4의 기존 `[sNNN] at <시각>` 머리 규칙을 그대로 쓴다는 것.
   머리가 없거나 모호하면 escalate이고, 사람이 쓴 CLEARED(세션 머리 없음)는
   해소가 아니다.
4. 다른 세션·명부 밖 세션·사람의 CLEARED는 무시하고 escalate를 유지한다는 것.
5. 마커보다 앞선 CLEARED는 풀지 않는다는 순서 요건.
6. `BLOCKED`의 `CLEARED: ... @ <tip>`와 HOLD의 `CLEARED: hold @ ...`가 서로를
   풀지 않는다는 것.
7. 열린 HOLD가 여럿이면 각각에 유효한 CLEARED가 있어야 한다는 것.
8. HOLD의 뜻(상위·사람의 제동)과 escalate 기본값이 유지된다는 것.
9. 「게이트 판정의 정본은 코드 정규식」 문단 — `review_marker.py`가 읽는 낱말은
   `REVIEWED: pass`·`CHANGES REQUESTED`·`REVIEW SKIPPED` 셋뿐이고 확인 4의
   목록은 워커가 산문을 읽는 목록이라는 구분.
10. integration-request의 `HOLD:` 해소 문단과, 프로젝트 레이어 사본에도 같은
    문면이 있다는 것.

정의 문면이 실행 규칙의 정본이므로(에이전트가 이 프롬프트를 읽고 판정한다),
시험은 그 문면의 요건을 고정한다 — `tests/test_worker_v2_hold_clear.py`와
같은 방식이다.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import claude_launcher

WF_DIR = Path(claude_launcher.__file__).parent / "workflows"
V1 = WF_DIR / "improv-worker.yaml"
PROJECT = Path(__file__).resolve().parents[1] / ".claunch" / "workflows" / "improv-worker.yaml"


def _doc(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _walk(o):
    """Every string in the document, in file order.

    v1 keeps the check-4 marker table in ``steps.landing.select.prompt`` and the
    integration-request prose in ``steps.integration-request.instructions``, so
    the walker cannot key on one field name the way the v2 test does.
    """
    if isinstance(o, dict):
        for value in o.values():
            yield from _walk(value)
    elif isinstance(o, list):
        for item in o:
            yield from _walk(item)
    elif isinstance(o, str):
        yield o


def _words(text: str) -> str:
    return " ".join(text.split())


def _prompt_with(needle: str, path: Path = V1) -> str:
    for text in _walk(_doc(path)):
        if needle in text:
            return _words(text)
    raise AssertionError(f"no text in {path.name} contains {needle!r}")


@pytest.fixture(scope="module")
def check4() -> str:
    """`landing`의 착지 결정 프롬프트 — 확인 4 마커 표가 있는 자리."""
    return _prompt_with("내 이슈에 열린 제동 마커가 없다")


@pytest.fixture(scope="module")
def integration_request() -> str:
    return _prompt_with("이 이슈에 `HOLD:` 마커가 붙어 있으면")


# --------------------------------------------------------------------------- #
# 1·2. 두 갈래 판독 — 같은 tip의 CLEARED / tip 없는 HOLD의 작성 주체 일치
# --------------------------------------------------------------------------- #
def test_the_hold_marker_names_its_clear_line(check4: str):
    """확인 4는 HOLD의 해소 줄 꼴과 무엇이 해소됐는지를 함께 읽는다."""
    assert "`CLEARED: hold @ <tip> — <무엇이 해소됐나>`" in check4


def test_a_hold_with_a_tip_is_cleared_only_by_the_same_tip(check4: str):
    """tip 있는 HOLD는 같은 tip의 CLEARED만 푼다 — BLOCKED와 같은 규칙이다."""
    assert "`HOLD @ <tip>:`" in check4
    assert "같은 tip을 가리키는" in check4
    assert "다른 tip의 CLEARED는 이 마커를 풀지 않는다" in check4


def test_a_tip_less_hold_is_cleared_by_its_writer_after_the_marker(check4: str):
    """실측 마커 둘은 `@ <tip>`이 없었다. tip 없는 HOLD는 작성 주체 일치와
    순서로 판정한다."""
    assert "tip이 없는 `HOLD:`" in check4
    assert "작성 주체가 마커의 작성 주체와 같은 세션이면 해소다" in check4
    assert "마커보다 뒤에 있고" in check4


def test_a_parent_hold_is_the_same_rule_not_a_separate_one(check4: str):
    """상위가 건 HOLD의 머리가 곧 그 상위 세션이므로 별도의 「상위」 조건을
    더하지 않는다 — 두 규칙이 겹치면 판독이 갈린다."""
    assert "상위가 건 HOLD도 이 규칙 그대로 풀린다" in check4
    assert "별도의 「상위」 조건을 더하지 않는다" in check4


# --------------------------------------------------------------------------- #
# 3. 판정 주체 — 기존 확인 4의 머리 규칙을 그대로 쓴다
# --------------------------------------------------------------------------- #
def test_the_writer_is_read_from_the_existing_header_rule(check4: str):
    """머리 없음·모호함은 escalate, 사람의 CLEARED(세션 머리 없음)는 해소가
    아니다."""
    assert "`[sNNN] at <시각>`이 가리키는 세션 이름이다" in check4
    assert "머리가 없거나 그 세션의 role을 명부에서 갈리지 않으면 주체를 확정하지 못하므로 escalate다" in check4
    assert "사람이 쓴 `CLEARED`(세션 머리 없음)는 해소가 아니다" in check4


# --------------------------------------------------------------------------- #
# 4. 권한 검사 — 마커를 남기지 않은 세션(사람 포함)의 CLEARED는 무시
# --------------------------------------------------------------------------- #
def test_another_sessions_clear_is_ignored(check4: str):
    assert "작성 주체가 마커와 다른 CLEARED는 무시한다" in check4
    assert "다른 세션·명부 밖 세션·사람이 쓴 줄은 해소가 아니고" in check4


def test_a_person_written_clear_stays_escalated(check4: str):
    assert "사람인지 읽을 근거가 코멘트 머리에 없으므로 escalate를 유지한다" in check4


# --------------------------------------------------------------------------- #
# 5. 순서 — CLEARED는 마커보다 뒤여야 한다
# --------------------------------------------------------------------------- #
def test_a_clear_before_the_marker_does_not_clear_it(check4: str):
    assert "마커보다 앞선 CLEARED도 풀지 않는다" in check4
    assert "해소 줄은 마커보다 뒤여야 한다" in check4


def test_every_open_hold_needs_its_own_clear(check4: str):
    assert "열린 HOLD가 여럿이면 각각에 유효한 CLEARED가 있어야 하고" in check4
    assert "하나라도 없으면 escalate다" in check4


# --------------------------------------------------------------------------- #
# 6. 두 마커의 CLEARED는 서로를 풀지 않는다
# --------------------------------------------------------------------------- #
def test_blocked_and_hold_clears_do_not_clear_each_other(check4: str):
    """부모 s7435 요구: HOLD 해소 줄은 `CLEARED: hold @ ...` 꼴이어야 하고,
    BLOCKED의 `CLEARED: ... @ <tip>`는 HOLD를 풀지 않는다."""
    assert "BLOCKED의 `CLEARED: ... @ <tip>`는 HOLD를 풀지 않고" in check4
    assert "HOLD의 CLEARED도 BLOCKED를 풀지 않는다" in check4
    assert "두 마커의 해소 줄은 서로를 풀지 않는다" in check4


# --------------------------------------------------------------------------- #
# 7. HOLD의 뜻과 escalate 기본값은 그대로다
# --------------------------------------------------------------------------- #
def test_hold_keeps_its_meaning_and_escalate_default(check4: str):
    """해소 경로가 생겨도 HOLD는 상위·사람의 제동이고, 유효한 해소 줄이 없으면
    지금처럼 escalate다 — 세션이 자기 HOLD를 스스로 풀 수 있게 하지 않는다."""
    assert "상위 세션 또는 사람의 제동이다" in check4
    assert "이 세션은 스스로 풀 수 없고, 유효한 해소 줄이 없으면 지금 escalate다" in check4


# --------------------------------------------------------------------------- #
# 8. 게이트 판정의 정본은 코드 정규식 (SCOPE ADD, s7435)
# --------------------------------------------------------------------------- #
def test_the_gate_regex_is_the_authority_for_gate_judgment(check4: str):
    """SCOPE ADD: 코드 게이트가 실제로 읽는 낱말과 확인 4의 목록을 구분한다.
    `review_marker.py`의 정규식은 셋뿐이고 `BLOCKED`는 종료 코드 이름,
    `HOLD`는 그 파일에 없다."""
    assert "게이트 판정의 정본은 코드 정규식이다." in check4
    assert "`REVIEWED: pass`·`CHANGES REQUESTED`·`REVIEW SKIPPED` **셋뿐**이고" in check4
    assert "`BLOCKED`·`HOLD`는 읽지 않는다(`BLOCKED`는 그 파일의 종료 코드 이름이다)" in check4
    assert "두 판독기는 범위도 읽는 낱말도 다르다" in check4


# --------------------------------------------------------------------------- #
# 9. integration-request의 HOLD 해소 문단
# --------------------------------------------------------------------------- #
def test_integration_request_explains_how_hold_is_cleared(integration_request: str):
    """v1에는 v2의 BLOCKED 해소 절이 없으므로 독립 문장으로 적었다 — 한 자리에만
    적으면 다음 사람이 나머지 자리를 안 고친다."""
    assert "`HOLD:` 마커의 해소" in integration_request
    assert "`CLEARED: hold @ <tip> — <무엇이 해소됐나>`" in integration_request
    assert "tip이 있는 `HOLD @ <tip>:`는 같은 tip의 CLEARED만 그 마커를 풀고" in integration_request
    assert "작성 주체가 마커의 작성 주체와 같은 세션의 CLEARED만 푼다" in integration_request
    assert "작성 주체가 다른 CLEARED" in integration_request
    assert "마커보다 앞선 CLEARED도 풀지 않는다" in integration_request
    assert "두 마커의 해소 줄은 서로를 풀지 않는다" in integration_request


# --------------------------------------------------------------------------- #
# 10. 프로젝트 레이어 사본에도 같은 문면이 있다 (생성기가 접붙인다)
# --------------------------------------------------------------------------- #
def test_the_project_layer_carries_the_same_check4():
    """이 저장소의 실행 사본(.claunch/workflows)에도 두 갈래 해소가 있다.
    정본을 고치고 sync_project_layer.py로 재생성한 결과다."""
    check4 = _prompt_with("내 이슈에 열린 제동 마커가 없다", PROJECT)
    assert "`CLEARED: hold @ <tip> — <무엇이 해소됐나>`" in check4
    assert "작성 주체가 마커의 작성 주체와 같은 세션이면 해소다" in check4
    assert "두 마커의 해소 줄은 서로를 풀지 않는다" in check4
    assert "게이트 판정의 정본은 코드 정규식이다." in check4
