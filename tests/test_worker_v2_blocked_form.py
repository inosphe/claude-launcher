"""BLOCKED 제동 마커의 쓰는 꼴과 읽는 꼴이 하나다 (claunch-ut24c).

같은 파일 `improv-worker-v2.yaml` 안에서 쓰는 쪽과 읽는 쪽이 서로 다른 꼴을
말하고 있었다:

  쓰는 쪽 (integration-request, blocked 절)  `BLOCKED: 착지 요청 없음 @ <tip> — <사유>`
  읽는 쪽 (land의 착지 확인 4)               `BLOCKED @ <tip>:`

읽는 쪽은 산문이고 기계 파서가 아니다(`grep -rn 'BLOCKED @' --include=*.py
src/ tools/` → 0건). 그래서 이 시험은 **문면**을 잰다 — 판독을 강제하는 것이
아니라, 두 자리가 같은 꼴을 말하게 하고, 그 꼴이 무엇인지 고정한다.

이 파일이 고정하는 것:

1. 쓰는 쪽이 읽는 쪽과 같은 꼴(`BLOCKED @ <tip>:`)을 쓴다 — 두 자리 모두.
2. 옛 꼴(`BLOCKED: 착지 요청 없음 @ <tip>`)이 쓰는 쪽에 남아 있지 않다.
   남아 있으면 보드에 꼴이 둘 생기고, 그것이 이 이슈가 고치는 결함이다.
3. 과도기 판독 규칙이 있다 — 보드에 이미 남은 옛 꼴을 같은 마커로 읽는다.
   그 규칙이 없으면 이 변경 뒤에도 옛 마커가 열린 채 남아 착지가 멈춘다.
4. `@ <tip>`이 정본 꼴에 남아 있다 — 다른 tip의 CLEARED가 이 마커를 풀지
   않는 근거다.
5. `UNBLOCKED`를 쓰지 않는 이유가 두 자리 모두에 남아 있다 — 그 낱말이
   `BLOCKED`의 부분 문자열이라 해소 코멘트가 제동으로 다시 읽힌다.
6. 확인 4가 이름을 바꾼 낱말(`BLOCKED:`)을 여전히 켜 두었다 — 쓰는 쪽이
   `BLOCKED`로 시작하므로, 읽는 쪽이 `BLOCKED:`(콜론 포함)를 찾으면 두 꼴이
   갈린다.

단언은 프롬프트 하나만 읽는다. 차트 전체 산문을 읽으면 같은 문장이 done_when
에도 있어, 프롬프트에서 지워도 초록이 선다(claunch-improver-blocked-prompt-fixes-jcjai
가 네 번 걸린 자리).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import claude_launcher

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"

#: 쓰는 쪽이 남겨야 하는 꼴. 읽는 쪽(확인 4)이 찾는 꼴과 같다.
CANONICAL = "`BLOCKED @ <tip>: 착지 요청 없음 — <사유>`"

#: 이 꼴을 정하기 전에 쓰인 꼴. 쓰는 쪽에 남아 있으면 안 된다(과도기 절이
#: 인용하는 한 자리는 예외이고, 그 자리는 따로 잰다).
OLD = "`BLOCKED: 착지 요청 없음 @ <tip> — <사유>`"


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
    """그 낱말을 담은 프롬프트 **하나**를 공백 정규화해 돌려준다.

    둘 이상이면 어느 것을 읽는지 모호해지므로 실패한다 — 프롬프트 하나만
    읽는다는 이 파일의 규칙이 픽스처에서부터 지켜지게 한다.
    """
    hits = [_words(p) for p in _walk(_doc()) if needle in p]
    if not hits:
        raise AssertionError(f"no prompt in {V2.name} contains {needle!r}")
    if len(hits) > 1:
        raise AssertionError(f"{len(hits)} prompts contain {needle!r}; the fixture needs one")
    return hits[0]


@pytest.fixture(scope="module")
def writer() -> str:
    """integration-request의 blocked 절 — 마커를 남기라고 하는 자리."""
    return _prompt_with("남긴 마커는 다음 회차가 풀 수 있어야 한다")


@pytest.fixture(scope="module")
def check4() -> str:
    """`land`의 착지 결정 프롬프트 — 확인 4 마커 표가 있는 자리."""
    return _prompt_with("내 이슈에 열린 제동 마커가 없다")


# --------------------------------------------------------------------------- #
# 1. 쓰는 쪽이 읽는 쪽과 같은 꼴을 쓴다
# --------------------------------------------------------------------------- #
def test_the_writer_uses_the_form_the_reader_looks_for(writer: str, check4: str):
    """이 이슈의 본체. 두 자리가 같은 꼴을 말해야 보드에 한 꼴만 생긴다.

    읽는 쪽이 `BLOCKED @ <tip>:`를 찾으므로 쓰는 쪽도 그 꼴이어야 한다.
    """
    assert CANONICAL in writer, "쓰는 쪽이 정본 꼴을 쓰지 않는다"
    assert "`BLOCKED @ <tip>:`" in check4, "읽는 쪽이 정본 꼴을 찾지 않는다"


def test_the_writer_no_longer_uses_the_old_form(writer: str):
    """옛 꼴이 쓰는 쪽에 남아 있으면 보드에 꼴이 둘 생긴다.

    과도기 절이 그 꼴을 **인용**하는 한 자리는 예외다 — 인용이 없으면 옛
    마커를 무엇으로 읽는지 말할 수 없다. 그래서 「남아 있지 않다」가 아니라
    「정본 꼴을 쓰라고 하는 자리에 남아 있지 않다」를 잰다.
    """
    # 정본을 지시하는 문장은 옛 꼴을 담지 않는다.
    assert "이슈에 한 줄 남긴다: " + CANONICAL in writer
    # 옛 꼴은 과도기 절에서만, 「옛 꼴은 ...다」 꼴로 인용된다.
    assert writer.count(OLD) == 1
    assert "옛 꼴은 " + OLD + "다" in writer


# --------------------------------------------------------------------------- #
# 2. 과도기 판독 규칙이 있다
# --------------------------------------------------------------------------- #
def test_the_reader_is_told_to_read_both_forms(writer: str):
    """이 변경은 과거에 쓰인 마커를 지우지 못한다(`claunch beads comments`에는
    삭제가 없다). 옛 꼴을 안 읽으면 그 마커가 열린 채 남아 다음 회차가 착지
    확인에서 멈춘다."""
    assert "과도기: 보드에 남은 옛 꼴도 같은 마커로 읽는다" in writer
    assert "확인 4는 **두 꼴을 같은 마커로 읽는다**" in writer


def test_the_reader_is_told_what_the_judgement_reads(writer: str):
    """꼴이 아니라 낱말·tip·해소 줄이 판정의 재료다. 이것이 없으면 판독이
    꼴 맞추기로 퇴화해, 사유 문장이 조금 달라진 마커를 놓친다."""
    assert "(1) `BLOCKED` 낱말, (2) 그 줄의 `@ <tip>` 값, (3) 같은 tip을" in writer
    assert "꼴이 다르다는 이유로 옛 마커를 열린 채 두면" in writer
    assert "읽지 않으면 막으려던 착지가 나간다" in writer


def test_two_forms_on_one_tip_are_one_marker(writer: str):
    """두 꼴이 한 목록에 함께 있어도 마커는 하나다 — 둘로 세면 옛 꼴이 영원히
    열린 채 남는다. 한 tip의 CLEARED 하나가 둘 다 푼다."""
    assert "두 꼴이 한 목록에 함께 있어도 마커는 하나다" in writer
    assert "같은 `@ <tip>`이면 한 마커로 세고, 그 tip의 `CLEARED` 하나가 둘 다 푼다" in writer


def test_the_reader_side_names_the_old_form_too(check4: str):
    """읽는 쪽에도 같은 말이 있어야 한다. 한 자리에만 적으면 다음 사람이
    나머지 자리를 안 고친다(이 저장소가 반복해서 만난 형태)."""
    assert "이 꼴을 정하기 전에 쓰인 `BLOCKED: 착지 요청 없음 @ <tip> — ...`" in check4
    assert "꼴도 같은 마커로 읽는다" in check4
    assert "판정에 쓰는 것은 꼴이 아니라 `BLOCKED`" in check4


# --------------------------------------------------------------------------- #
# 3. 정본 꼴의 성질 — tip과 낱말
# --------------------------------------------------------------------------- #
def test_the_canonical_form_keeps_the_tip(writer: str, check4: str):
    """`@ <tip>`이 빠지면 다른 tip의 CLEARED가 이 마커를 풀어 버린다 — 어느
    회차의 마커를 푸는지가 보드에서 사라진다."""
    # 백틱은 마커 전체를 감싸므로 `@ <tip>` 자체에는 붙지 않는다 — 백틱 없이 잰다.
    assert "@ <tip>" in CANONICAL
    assert "마커의 `@ <tip>`을 그대로 옮겨 적어" in writer
    assert "다른 tip의 `CLEARED`는 이 마커를 풀지 않는다" in writer


def test_the_clear_word_is_not_unblocked(writer: str, check4: str):
    """`UNBLOCKED`가 `BLOCKED`의 부분 문자열이라 해소 코멘트가 제동으로 다시
    읽힌다. 이유가 두 자리에 다 있어야, 다음 사람이 「더 짧다」는 이유로
    되돌리지 않는다."""
    reason = "`UNBLOCKED` 안에 들어 있어"
    assert reason in writer
    assert "그 낱말이 `UNBLOCKED` 안에 들어 있다" in check4
    # 해소 낱말은 CLEARED다.
    assert "`CLEARED: 착지 요청 없음 @ <tip> — <무엇이 해소됐나>`" in writer


def test_the_reader_does_not_look_for_the_colon_form(check4: str):
    """쓰는 쪽이 `BLOCKED: ...`에서 `BLOCKED @ <tip>:`로 옮겼으므로, 읽는 쪽이
    `BLOCKED:`(콜론이 바로 뒤)를 찾으면 다시 갈린다. 읽는 쪽이 콜론 꼴을
    찾는다고 적지 않았는지 잰다 — 과도기 절이 옛 꼴을 이름으로 부르는 것은
    그 자리가 아니다."""
    assert "`BLOCKED:`" not in check4
