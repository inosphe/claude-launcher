"""app.js가 같은 이름의 최상위 함수를 두 번 선언하지 않는지 확인한다.

한 스크립트 안에서 같은 이름의 최상위 함수 선언이 둘이면 뒤의 선언이 앞의
선언을 대체하고, 앞 선언을 부르려던 호출부는 조용히 뒤 선언을 부른다.
경고도 예외도 없다.

실제로 발생한 사례가 이 테스트의 근거다(claunch-sktu): Settings의 프로필
탭이 ``refreshProfiles``를 추가하면서 new-session 폼의 동명 함수를 덮었고,
그 결과 폼의 Profile 목록이 비어서 표시되었다. ``tests/web/*_check.js``는
함수를 이름으로 하나씩 잘라내 단독 실행하므로, 파일 전체를 평가할 때만
드러나는 이 충돌을 잡지 못한다.
"""

from __future__ import annotations

import collections
import re
from pathlib import Path

APP = (
    Path(__file__).resolve().parent.parent
    / "src" / "claude_launcher" / "web" / "static" / "app.js"
)

#: 들여쓰기가 없는 줄에서 시작하는 선언만 최상위다. 중첩 함수는 이 규칙이
#: 다루는 대상이 아니며, 서로 가려도 스코프가 다르므로 문제가 되지 않는다.
TOP_LEVEL = re.compile(r"^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(")


def _declarations() -> dict[str, list[int]]:
    where: dict[str, list[int]] = collections.defaultdict(list)
    for number, line in enumerate(
        APP.read_text(encoding="utf-8").splitlines(), start=1
    ):
        match = TOP_LEVEL.match(line)
        if match:
            where[match.group(1)].append(number)
    return where


def test_app_js_has_no_duplicate_top_level_functions() -> None:
    duplicates = {
        name: lines for name, lines in _declarations().items() if len(lines) > 1
    }
    assert not duplicates, (
        "app.js에 같은 이름의 최상위 함수가 여러 번 선언되어 있습니다. "
        "뒤의 선언이 앞의 선언을 대체하므로 이름을 구분해야 합니다: "
        + ", ".join(
            f"{name} (줄 {', '.join(str(n) for n in lines)})"
            for name, lines in sorted(duplicates.items())
        )
    )


def test_the_two_profile_refreshers_are_named_apart() -> None:
    """이 결함이 실제로 났던 두 함수가 각각 한 번씩만 선언되어 있다."""
    where = _declarations()
    assert len(where.get("refreshProfiles", [])) == 1
    assert len(where.get("refreshProfileSettings", [])) == 1


#: The Window page's limits editor rows: ``WINDOW_LIM_SET_ROWS`` carries the
#: limit key, its group, the English name and the English note (claunch-lwhat).
LIMITS_ROW = re.compile(
    r'\["(\w+)", "(\w+)", "([^"]+)",\s*\n\s*"([^"]+)"\]'
)


def _limits_rows() -> list[tuple[str, str, str, str]]:
    text = APP.read_text(encoding="utf-8")
    start = text.index("const WINDOW_LIMIT_ROWS = [")
    block = text[start:text.index("\n];", start)]
    return LIMITS_ROW.findall(block)


def test_the_limits_card_names_every_limit_the_daemon_accepts() -> None:
    """카드의 행은 데몬이 받는 한도 키와 같은 집합이어야 한다.

    둘은 같은 계약을 손으로 베낀 사본이다 — 데몬이 키를 하나 더하거나
    이름을 바꾸면 카드는 그 값을 조용히 그리지 않고(``key in values``가
    거짓), 반대로 카드에만 있는 키는 저장이 거절된다. 어느 쪽도 실패를
    내지 않으므로 여기서 집합을 맞춘다(claunch-lwhat).
    """
    from claude_launcher.daemon import window

    card = [row[0] for row in _limits_rows()]
    # 순서는 계약이 아니다 — 카드는 값을 역할별로 묶어 그리느라 데몬의
    # 선언 순서와 다르다. 같은 집합인지가 계약이다.
    assert len(set(card)) == len(card), f"카드에 중복된 키가 있습니다: {card}"
    assert set(card) == set(window.LIMIT_BOUNDS), (
        "app.js의 WINDOW_LIMIT_ROWS와 daemon/window.py의 LIMIT_BOUNDS가 "
        f"다릅니다: 카드 {sorted(card)} / 데몬 {sorted(window.LIMIT_BOUNDS)}"
    )


def test_every_limits_row_has_a_group_a_name_and_a_note() -> None:
    """행마다 묶음·이름·설명이 있어야 한다 — 숫자만 있는 행은 읽히지 않는다."""
    rows = _limits_rows()
    assert rows, "WINDOW_LIMIT_ROWS를 읽지 못했습니다"
    groups = {
        match[1]
        for match in re.finditer(
            r'\["(\w+)", "([^"]+)"\],', APP.read_text(encoding="utf-8")[
                APP.read_text(encoding="utf-8").index("const WINDOW_LIMIT_GROUPS = ["):
                APP.read_text(encoding="utf-8").index(
                    "\n];", APP.read_text(encoding="utf-8").index(
                        "const WINDOW_LIMIT_GROUPS = ["))
            ]
        )
    }
    assert groups, "WINDOW_LIMIT_GROUPS를 읽지 못했습니다"
    for key, group, name, note in rows:
        assert group in groups, f"{key}: 모르는 묶음 {group!r}"
        assert name.strip(), f"{key}: 이름이 비었습니다"
        assert len(note.strip()) > 20, f"{key}: 설명이 너무 짧습니다 — {note!r}"
