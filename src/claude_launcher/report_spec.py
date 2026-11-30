"""The ``round-report`` skill: the round report is the only artifact that
outlives the session.

A cflow round leaves its record in three places that never meet: the run
journal (step-by-step, machine-voiced), the board comments (scattered across
issues), and mesh fyi messages (one recipient, one send). A person who wants
to know what a round actually did has to read all three and stitch them.
So every round writes **one readable HTML page** — the only artifact that
survives the session's death.

This module owns the skill text; the workflows that write a round report
quote it by name instead of carrying the spec inline (the spec was the reason
the wrapup step's instructions blew past the reminder re-emission window — 79%
of them never reached the reminder). ``claunch install`` writes it alongside
the cflow, commit-stamp and mesh skills.

claunch-1uvx5.6 rewrote the text after a reading of eight real reports
(2026-11-30): it now names the reader, puts a verdict at the top (the
original problem, a pass/fail table of the acceptance criteria, what the
reader must do), sets a length budget, carries the repository's writing rules
and four rewritten sentences from those reports, and ends with a check.
"""

from __future__ import annotations

from pathlib import Path

from . import fsplan

SKILL_MD = """\
---
name: round-report
description: >-
  Write the cflow round's report: one HTML page, indexed into the session's
  Reports block, for the person who asked for the work. Open this skill
  BEFORE writing a round report; it holds who reads the page, what its top
  must say, the length budget, the writing rules and the check before filing.
---

# round-report: 지시한 사람이 2분 안에 판정을 읽는 HTML 한 장

## 독자

이 일을 지시한 사람이다. 그 사람은 2분 안에 두 가지를 정한다: 원래 문제가
풀렸는가, 자기가 할 일이 있는가. 작업 순서, 노드 이름, 저널 구조는 이 독자가
쓰지 않는 정보다.

## 맨 위: 판정 (스크롤 없이 보이는 자리, 이 순서)

1. **원래 문제와 해결 여부.** 사용자가 겪은 현상을 사용자의 말로 한 문장
   쓰고(이슈 본문의 측정·현상에서 가져온다), 이어서 해결됨 / 일부 해결 /
   미해결 / 미확인 중 하나와 그 이유를 한 문장 쓴다. 이슈의 수정 방안을
   목표로 옮겨 적지 않는다.
2. **완료 기준 표.** 이슈의 완료 기준(없으면 회차의 목표)마다 한 행:
   `완료 기준 | 판정 | 근거`. 판정은 달성 / 미달 / 미확인 셋뿐이다. 근거는
   기록된 값과 그 측정 조건이다. 재지 않은 기준은 미확인으로 두고 재지 않은
   이유를 쓴다. 테스트 통과 수는 테스트를 요구한 기준의 근거로만 쓴다. 사용자가
   겪은 현상에 대한 기준은 그 현상을 잰 값으로 판정한다.
3. **독자가 할 일.** 지시한 사람이 해야 하는 일을 명령문으로 쓴다(무엇을,
   어디서, 언제까지). 없으면 「없음」.
4. **착지 상태 줄.** `<p data-claunch-landing>착지 상태: 확인 전</p>`. 이 줄은
   쓰는 사람이 채우지 않는다. 워크플로가 회차 마감 뒤 `claunch report stamp`로
   그 요소의 글자만 바꾼다.

## 분량과 구성

- 본문은 위 판정과 「바뀐 것」까지, 한 화면(한글 약 1,500자)이다. 나머지는
  모두 `<details>` 안에 둔다.
- 쓸 내용이 없는 절은 만들지 않는다. 빈 제목, 「해당 없음」으로 채우지 않는다.
- **바뀐 것**: 바뀐 동작을 전후 비교 표(`항목 | 전 | 후 | 측정 조건`)로 쓴다.
  숫자는 표에 둔다. 재지 않은 값은 「측정 없음」으로 쓴다. 결과물 단위로
  쓰고, 커밋 하나나 이슈 하나를 절 하나로 만들지 않는다.
- **산출물 자체**: 사람이나 에이전트가 읽을 것(문서 문장, 설정 기본값, 응답
  형태, 화면)을 만들었으면 원문을 싣는다. 이미 기록된 출력(커밋, 저널, 코멘트,
  영수증)에서 다시 만들지 말고 커밋이나 기록에서 잘라 싣는다. 코드뿐인 회차는
  이 절을 쓰지 않는다.
- `<details>` 안: 증거(커밋은 `claunch commits`가 이 세션의 것을 최신순으로
  낸다 — 해시를 기억으로 적지 않는다; 테스트 수치와 고른 범위, 영수증 경로,
  실패했다가 고친 것), 넘기는 것(인수인계 이슈 id, 못 한 것, 아는 문제),
  기록끼리 어긋난 값(두 값과 각 출처).
- 해시, 이슈 id, 노드 이름, 경로, 내부 약어는 `<details>` 안에만 쓴다. 본문은
  그 뜻을 쓴다.

## 재료

기록만 쓴다: 이슈 본문과 코멘트, 런 저널, 커밋, 그리고 원세션의 대화. 산출물과
검증은 다른 절이다. 검증은 앞 단계가 했고 이 페이지는 그 값을 인용한다 —
테스트·스윕을 다시 돌리지 않고 어긋난 값의 원인을 조사하지 않는다. 영수증은
한 번만 열어 조건 한 줄을 읽는다. 기록에 없으면 없다고 적는다.

## 작성 규칙

- 표준 용어를 쓴다. 이미 이름이 있는 개념에 새 이름을 만들지 않는다.
- 비유를 쓰지 않는다. 뜻을 직접 쓴다.
- 표 머리글과 분류명은 중립 명사로 쓴다(문제, 현상, 영향, 결과, 판정, 근거).
- 「X이지 Y가 아니다」, 「X가 아니라 Y」 대조 구문을 쓰지 않는다. Y만 쓴다.
- 원인을 모르면 「원인 미상」이라고만 쓰고 뒤에 추측을 붙이지 않는다.
- 구어체와 과장을 쓰지 않는다. 숫자로 쓴다.
- 의인화하지 않는다. 코드·프로세스·게이트를 주어로 「기다린다」, 「판단한다」,
  「붙잡는다」를 쓰지 않는다.
- 상태 태그는 한 페이지에서 한 벌만 쓴다.

## 실제 보고서의 문장과 고친 문장

- 나쁨: 「나온 것: 커밋 3개 6af733af5·536fa167d·cdf768ae7(7파일 +571/−7).
  신규 시험 10건과 3건.」 — 작업 목록이다. 문제가 풀렸는지 말하지 않는다.
  고침: 「재기동 직후 첫 요청의 대기 시간은 미확인이다. 답을 디스크에 남기는
  코드는 master에 들어갔고 파일 두 개가 쓰였지만, 그 파일로 첫 요청에 답한
  재기동은 아직 없다.」
- 나쁨: 「ask2-ed276b47 — 부모가 freeze-and-close로 답했고 delegate.allow에
  없어 abstention으로 기록됐다.」
  고침: 「이 브랜치는 착지하지 않는다. 같은 변경이 사용자의 인수 PR로 이미
  master에 있다. 브랜치를 닫을지는 런 페이지의 차단 처분 질문에서 정한다.」
- 나쁨: 「살아 있는 트레인의 basetemp가 삭제되면서 그 뒤의 테스트가
  무너졌다.」
  고침: 「실행 중인 트레인의 basetemp가 삭제되어 tests/test_merge_ready.py
  12건이 실패했다.」
- 나쁨: 「표적 시험은 사용자 지시로 skip했으므로 green 표적 영수증이
  없고(T=no)」
  고침: 「사용자 지시로 표적 테스트를 실행하지 않았다. 수정 PR까지 포함한
  트리의 테스트 결과는 아직 없다.」

## 제출 전 점검

맨 위 다섯 줄만 읽고 두 가지를 말할 수 있는지 확인한다: 원래 문제가
풀렸는가, 독자가 무엇을 해야 하는가. 말할 수 없으면 맨 위를 다시 쓴다. 이어서
본문에 해시·노드 이름이 남았는지, 빈 절이 있는지, 위 작성 규칙을 어긴 문장이
있는지 본다.

## 쓸 자리

- `claunch report path --issue <이슈 id> --since <회차 시작>`이 찍은 경로에만
  쓴다. 배치 회차는 대표 이슈 하나의 id로 쓰고, 실린 이슈는 완료 기준 표에서
  모두 다룬다. 회차 시작은 ISO 8601 시각이고, 그 뒤에 찍힌 파일만 다시 쓰므로
  앞 회차의 페이지는 남는다. 다른 곳에서 쓴 파일은 `claunch report save <파일>
  [--since <회차 시작>]`.
- 외부 CSS·스크립트·이미지 없는 단독 파일 하나로 쓴다. 데몬은 CSP sandbox로
  내보내므로 바깥 참조는 열리지 않는다.
- 파일 이름이 색인이다. 이름을 바꾸면 색인에서 빠진다. `<html` 태그가 있고
  최소 크기를 넘어야 보고서로 센다. `claunch report ls`로 확인한다.
"""


def write_skill(skills_dir: Path) -> Path:
    path = skills_dir / "round-report" / "SKILL.md"
    fsplan.write_text(path, SKILL_MD)
    return path
