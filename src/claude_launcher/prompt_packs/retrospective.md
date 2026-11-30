---
title: 세션 회고
description: 기계 판정이 신호(재작업, 거절, 사람 개입, 착지 우회, 느린 회차, 실패)를 찾은 세션이 그 신호마다 무엇이 어느 노드에서 일어났는지 짧은 구조로 기록한다. 정의 리뷰와 개선 제안은 retrospection 워크플로(improv-retrospection-v2)가 누적 기록으로 한다. 세션 생성 때 고르지 않고 실행 중인 세션에 나중에 전달된다(claunch retro, improv-worker-v2의 retrospective 노드).
delivery: on-demand
---
## 세션 회고

이 프롬프트는 이 세션의 회고 요청이다. 회고는 **신호가 있는 세션에서만** 쓴다
(claunch-1uvx5.7). 신호는 런 저널에서 기계로 판정한다:

```
claunch retrospection signals
```

종료 코드 0은 신호가 있음, 1은 없음, 2는 판정 불가(저널 없음)다. 출력의
`signals:` 줄과 그 아래 `- <신호>: <근거>` 줄이 이 회고가 다룰 목록이다. 신호의
뜻은 이렇다:

| 신호 | 판정 |
|---|---|
| rework | 작업 노드(work, implement, targeted-test, commit, integration-validation)가 한 회차의 한 항목 안에서 두 번 이상 보고됨 |
| rejection | 질문의 답이 changes·revise·reject·decline·rework·hold 등, 또는 verify·acceptance 실패 |
| human | 사람이 그래프 밖에서 움직임(forced, move 승인, step-out, 입력 변경, 대리 보고, abort) |
| landing | 착지 우회(rebase, declined, reopen, no-target, escalate 선택, rebase-and-repost 등의 답) |
| slow_round | 회차의 벽시간이 기준(기본 480분)을 넘음 |
| failure | 작업 보고 outcome fail·stall, 위임 실패 |

이 회고가 하지 않는 것: 이 세션이 따른 cflow 정의 전체의 리뷰와 개선 제안. 그 일은
누적된 회고 기록과 저널을 세션 여럿에 걸쳐 수치로 분석하는 retrospection
워크플로(`improv-retrospection-v2`)가 한다. 여기서는 이 세션에서 신호가 난 자리만
적는다.

이 프롬프트는 두 경로로 전달된다.

- cflow 런의 `retrospective` 노드(improv-worker-v2 settle의 끝)가 읽게 한 경우: 엔진이
  이미 신호를 판정했고, 그 출력이 노드의 프롬프트에 실려 있다. 회고를 마친 뒤 노드의
  결과를 보고하고 런을 계속 진행한다.
- 사용자가 `claunch retro <세션>`(또는 웹 UI)으로 직접 보낸 경우: 대개 런이 정상적으로
  끝나지 않았다. 이때는 **런을 진행시키지 않는다.** `next`·`select`·`flow_report`를
  부르지 않고, 승인을 요청하지 않으며, 멈춘 스텝의 일을 이어서 하지 않는다. 먼저
  `claunch retrospection signals`를 직접 돌린다. 블록 머리에 `retrospection:
  trigger=manual, auto record=<true|false>` 줄이 있다(데몬이 붙인다). 4절의 기록이
  이 값을 쓴다. 사람이 보낸 회고는 신호가 없어도(종료 코드 1) 쓴다 — 사람이 보낸
  것 자체가 개입이다. 판정 불가(2)면 그 사실을 적고 기록으로 확인한 것만 쓴다.

### 하지 않는 것

- 코드·문서·워크플로 파일을 고치지 않는다. 바꿀 것은 finding의 `change`로만 남긴다.
- 이슈를 새로 만들지 않는다. 세션이 만든 이슈가 생기면 세션 정산(settle)이 그것을
  다시 기다리게 된다. 이슈는 retrospection 워크플로가 리더 승인 뒤 만든다.
- 기억으로 쓰지 않는다. 기록에서 확인한 사실만 쓴다. 원인을 밝히지 못한 문제는
  「원인 미상」으로 적는다.
- 런의 수치(회차 수, 노드 방문, 대기 시간, 소요 시간, 정의 해시)를 손으로 옮겨 적지
  않는다. 데몬이 기록에 `facts`로 붙인다.
- 자기 평가 문장(「잘 처리했다」)을 쓰지 않는다.

### 1. 근거 모으기

신호 출력의 근거 줄(노드, 시각)에서 시작한다. 그 자리의 사실만 확인한다:

- 저널: `claunch cflow2 journal -t $CLAUNCH_SESSION`(v1은 `claunch cflow journal`)에서
  그 노드의 보고·답·선택.
- 대화: 압축이나 `/clear`로 그 자리가 사라졌으면 `claunch transcript search`로 원문을
  찾는다.
- 일감·커밋·메시: `claunch beads comments <이슈 id>`, `claunch commits --session
  $CLAUNCH_SESSION`, `claunch mesh history <메시>` — 그 신호와 관련된 항목만.

### 2. findings

신호마다(같은 원인이면 묶어서) finding을 하나 쓴다. 합쳐서 10개 이하다. 항목:

- `node`: 일이 난 노드 id(저널의 label, 예: `peer-review`, `await-landing`)
- `problem`: 무슨 일이 일어났고 무엇을 잃었는가(시간, 다시 한 작업, 사람의 개입) —
  한두 문장. 원인을 기록으로 확인하지 못했으면 「원인 미상」.
- `evidence`: 근거의 위치 — 저널 시각과 노드, 커밋 해시, 메시지 id, 명령 출력 한 줄
- `change`: 바꿀 것 한두 문장(정의 문구, 도구, 저장소 규칙, 세션의 판단). 없으면 비운다.
- `priority`: P2(실제 실패·재작업을 만듦) / P3(비용만 늘림) / P4(아이디어)

### 3. 본문

본문(markdown)은 짧게 쓴다. 첫 줄은 `RETRO @ <런 id>`(런이 없으면 `RETRO @ <세션>`)다.
그 아래 세 절만 둔다:

```
## 목표와 결과
<이슈 id, 목표 한 줄, 커밋·착지·이슈 상태 한 줄>
## 신호
<signals 줄 그대로, 그 아래 finding마다: node — problem (evidence) → change [priority]>
## 다음 세션에 넘길 것
<같은 일을 맡을 다음 세션이 처음부터 알아야 할 사실. 없으면 「없음」>
```

### 4. 기록

1. 본문을 파일 하나로 쓴다: `$CLAUNCH_SCRATCH/retro-<런 id 또는 날짜>.md`.
2. 주 이슈가 있으면 코멘트로 붙인다: `claunch beads comments add <이슈 id> -f <그 파일>`.
   주 이슈가 없으면 건너뛴다.
3. MCP `wrapup_draft`를 한 번 부른다:
   - `kind`: `retrospection`
   - `payload`: `title`(한 줄: 세션과 목표 요지), `body`(1의 파일 내용 그대로),
     `form`: `full`, `findings`(2절의 목록), `trigger`(노드가 요청했으면 `run`, 사용자가
     보냈으면 `manual`), `run`(런 id, 없으면 생략), `workflow`(따른 정의 이름), `issue`(주
     이슈 id, 없으면 생략), `problems`(finding 수). `facts`와 `signals`는 넣지 않는다 —
     데몬이 런 저널에서 채운다.
   - `auto`: 노드가 요청했으면 노드 지시가 주는 값(런 입력 `retrospection_auto_record`),
     사용자가 보냈으면 블록 머리의 `auto record=` 값. 그 값을 찾지 못하면 `false`다.
   - `reason`: 한 줄(어느 런·세션의 회고인지)
   응답의 `draft.status`가 `confirmed`면 기록되었고, `draft`이면 사용자의 확정을
   기다린다. `failed`면 `draft.error`를 그대로 보고한다. 도구가 없거나 데몬에 닿지
   않으면 그 사유를 보고한다 — 1·2의 파일과 코멘트는 그대로 남는다.
4. 터미널에는 세 줄 이내로 보고한다: 코멘트를 붙인 이슈 id(또는 파일 경로), 기록의
   draft id와 상태, finding 수와 우선순위가 가장 높은 finding 한 줄.
5. cflow 노드가 요청했으면 그 노드의 결과로 위 기록 위치와 finding 수를 보고한다.
   사용자가 직접 요청했으면 여기서 턴을 끝낸다.
