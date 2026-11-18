# 참조 그래프 (claunch-5cijd.15)

세션·이슈·스레드 메시지·QA·게이트·커밋·메시 메시지·knowledge 기록 사이의 참조 관계를 추가 전용 간선으로
기록한다. context 페이지(주의 경로 복기, claunch-5cijd.12/.13)가 체류 구간의 참조, 레인 사이 간선, 역방향
조회에 쓴다. 렌더링은 이 문서의 범위 밖이다.

코드: `daemon/refgraph.py`(노드·id 추출·존재 확인·모델 후보), `daemon/refgraph_store.py`(파일),
`daemon/refgraph_extract.py`(추출기와 스캐너), `daemon/refgraph_api.py`(읽기 API).

## 간선 행

파일은 `<데몬 디렉터리>/refgraph.sqlite`다. 한 행이 한 간선이다.

| 열 | 내용 |
|---|---|
| `at` | 간선이 가리키는 사건의 시각(메시지·커밋·이슈의 시각, 없으면 기록 시각) |
| `from`, `to` | 노드 `kind:id` |
| `rel` | 관계 이름 |
| `src` | `code`(결정적 추출) 또는 `model`(구간 요약 패스의 후보) |
| `evidence` | 간선을 만든 원천 참조(메시지 id, 커밋, `segment:<n>` 등) |
| `conf` | model 간선의 확신도(0~1). code 간선은 비어 있다 |
| `quote` | model 간선의 원문 인용 |

- 같은 `(from, rel, to, src, evidence)`를 다시 기록하면 무시한다. 그래서 스캔은 원천을 통째로 다시 읽어도 된다.
- 이미 쓴 행은 고치지 않는다. 철회는 `rel`이 `retract:<rel>`인 행을 더한다. 읽는 쪽은 같은
  `(from, rel, to, src)`의 마지막 행이 철회이면 그 간선을 뺀다.
- 노드의 제목·상태는 저장하지 않는다. 읽기 API가 응답 시점에 원본에서 읽는다.

## 노드 종류

`session`, `issue`(보드 id), `thread`(`th-…`), `tmsg`(스레드 메시지 `m-…`), `qa`(`qa-…`), `gate`(`ask2-…`),
`mesh`(`msg-…`), `commit`(전체 sha), `pr`, `knowledge`, `segment`(ctxsum 구간 id), `file`(저장소 경로), `report`.

## 결정적 추출(`src=code`)

| 원천 | 간선 |
|---|---|
| 세션 기록의 `parent` | `session spawned session` |
| 보드 assignee | `issue assigned session` |
| 보드 의존 `parent-child` | `issue parent_of issue`(부모 → 자식) |
| 보드 의존 `blocks` | `issue blocks issue`(막는 쪽 → 막힌 쪽) |
| 보드 의존 그 밖의 유형 | `issue related issue` |
| 커밋 트레일러 `Claunch-Session` | `session committed commit` |
| 메시 로그 | `session authored mesh`, `mesh reply_to mesh` |
| 스레드 저장소 | `tmsg in thread`, `tmsg reply_to tmsg`, `thread subject qa`(`threads.qa`) |
| QA 저장소 | `qa filed_from thread`(`questions.thread`) |
| knowledge 기록의 `refs` | `knowledge refs *` |
| 이슈 설명·커밋 메시지·메시 본문·스레드 메시지·QA 제목과 본문 속 id | `* mentions *` |

본문 속 id는 보드 id(알려진 보드 접두어 + `-` + 3~8자, `.n` 접미 허용), `qa-`, `th-`, `m-`, `ask2-`, `msg-`,
커밋 해시(소문자 16진수 7자 이상, 숫자와 문자를 모두 포함)다. category 트리의 `items`는 추출 원천이 아니다.

스레드 메시지와 커밋은 커서(메시지 `seq`, 저장소별 마지막 커밋 시각)부터 읽는다. 나머지 원천은 패스마다
전부 읽는다.

## 모델 추정 간선(`src=model`)

ctxsum 구간 요약 호출의 응답에 `relations` 필드가 있다(`docs/context-summary.md`의 format 2). 후보는
`{from, rel, to, quote, conf}`다. 구간 요약이 기록될 때 한 번 읽히고 `evidence`는 `segment:<구간 id>`다.
소급 변경은 하지 않는다.

후보는 다음 규칙을 순서대로 통과할 때만 간선이 된다(이슈 코멘트 MODEL SAMPLE JUDGMENT,
`refgraph.model_edges`). 걸린 후보는 `unresolved`에 `src=model`로 센다.

| 순서 | 규칙 | 걸렸을 때의 kind |
|---|---|---|
| 1 | `rel`이 `decides`, `blocks`, `fixes`, `follows`, `caused-by` 가운데 하나(`refgraph.MODEL_RELS`). `mentions`·`answers`·`implements`는 MODEL SAMPLE JUDGMENT에서 제외됐다 | `drop:rel` |
| 2 | `conf`가 0.6 이상(`refgraph.MODEL_MIN_CONF`) | `drop:conf` |
| 3 | 양 끝이 원본에 있음(`self`는 그 세션) | 끝의 kind |
| 4 | 같은 두 노드를 잇는 살아 있는 `src=code` 간선이 방향과 관계없이 없음(`Graph.joined`) | `drop:code` |

규칙 4는 기록 시점의 그래프를 본다. 결정적 추출이 나중에 같은 두 노드를 이어도 이미 기록한 model 간선은
남는다.

프롬프트는 `decides`의 `to`를 결정된 질문이나 이슈로 적으라고 지시한다(규칙이 아니라 문구다).

## 존재 확인

간선은 양 끝이 원본에 실제로 있을 때만 기록한다.

| 종류 | 확인 |
|---|---|
| `issue` | 접두어로 보드를 고르고 그 보드의 이슈 목록에 있는지. 접두어가 어느 보드에도 없으면 미확인 |
| `commit` | 7자 이상이고 알려진 보드 저장소 가운데 하나에서 `git rev-parse --verify <h>^{commit}`이 성공. 전체 sha로 바꿔 기록 |
| `session` | 데몬의 세션 기록(종료 포함)에 있는지 |
| `thread`, `tmsg`, `qa` | 스레드·QA 저장소의 행 |
| `gate` | `cflow2/asks/<id>.json` 색인, 또는 ctxsum 원장의 gate 사건(답한 ask는 색인 파일이 지워진다) |
| `mesh` | 메시 로그의 메시지 id |
| `knowledge` | 작업공간 knowledge 기록 |
| `file` | 저장소 안의 경로 |

확인되지 않은 문자열은 간선이 되지 않고 `unresolved`에 날짜·`src`·kind별 건수와 표본 하나로 남는다.
같은 문자열은 하루에 한 번만 센다 — 스캔은 보드·메시·QA·지식 기록을 매 회차 전체로 다시 읽으므로,
이미 센 문자열은 `unresolved_seen`(날짜·`src`·kind·문자열)에 남겨 두고 건수에 다시 더하지 않는다.

## 읽기 API

| 경로 | 응답 |
|---|---|
| `GET /api/refgraph/node?id=<kind:id>[&direction=out\|in\|both][&src=]` | 그 노드에 닿는 살아 있는 간선과, 양 끝 노드의 `title`·`status`(원본에서 지금 읽음) |
| `GET /api/refgraph/edges?since=&until=[&src=][&rel=][&describe=1][&owners=1]` | `at`이 창 안인 간선. 기본 창은 최근 하루. `owners=1`이면 간선 끝 가운데 `thread:`·`tmsg:` 노드의 소유 세션을 `owners`(`{노드: 세션}`)로 함께 준다. 스레드 저장소의 `threads.session`을 읽기만 하고, 저장소에 없는 id는 빠진다(claunch-5cijd.12, `refgraph_api.thread_owners`) |
| `GET /api/refgraph/stats?since=&until=` | `src`·`rel`별 간선 수와 미확인 건수 |
| `POST /api/refgraph/scan` | 결정적 추출 한 번 |

`since`/`until`은 epoch 초 또는 ISO 8601이다.

## 실행 시점

스캐너는 `daemon.ctxsum`이 켜져 있는 동안 600초마다 결정적 추출을 한 번 돈다. 꺼져 있어도
`POST /api/refgraph/scan`은 동작한다. 모델 간선은 구간 요약이 기록될 때마다 들어온다.
