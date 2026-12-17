# 작업 보드 (claunch-7oy1d)

대시보드 rail 메뉴 **Work**(`#/work`)가 여는 페이지다. 목적은 진행 중인 모든 작업의 맥락을
한 화면에서 모아 보는 것이다. 화면의 기본 구조는 에픽 단위의 행과, 각 행 안의 가로
시간 흐름 그래프이다(2026-12-17 사용자 요청으로 2차원 매트릭스에서 바뀌다).

- 행: 최상위 beads 일감(에픽). 이슈에 속하지 않는 세션 트리는 세션 행으로 따로 둔다.
- 흐름 그래프: 행의 모든 진행 요소(세션, 하위 일감, plan, 스레드, mesh 메시지, 사용자 결정이
  필요한 게이트·nudge, interest pin)를 노드로 두고, 시간순으로 왼쪽에서 오른쪽으로
  배치한다(오른쪽이 최신). 관련된 작업은 가로 밴드(flow)로 묶는다.
- 노드를 누르면 그래프 아래 상세 패널이 열리고 세션 노드에는 `type for this session`
  입력창이 붙는다.
- 사용자 결정을 기다리는 이벤트가 관심(pin)을 건 일감 행에 있거나 그 이벤트 자체에 pin이
  걸려 있으면 `hot`으로 강조하고, 페이지 위의 「관심 대기」 띠에 모아 보여 준다.
- 일감 사이의 대기(`blocks` 엣지)를 대기·동기화·병목으로 드러낸다: 기다리는 일감은 「대기」
  (둘 이상을 기다리면 「동기화 N」), 둘 이상이 기다리는 일감은 「병목 N」 배지로 표시하고,
  같은 행 안의 대기는 점선 `wait` 선으로 잇는다.
- 에이전트 세션이 만들었지만 어느 행에도 속하지 않은 열린 일감은 페이지 위의
  「미할당 에이전트 일감」 목록에 모아 보여 준다.

claunch-29dda의 작업 트리 보드를 대체했다. 옛 주소 `#/timeline`·`#/context`는 여전히 이
페이지를 연다.

## 1. 단위

| 단위 | 내용 |
|---|---|
| 행 (에픽) | `parent-child` 관계로 최상위에 있는 beads 일감. 아래에 연결된 세션, 진행 중인 하위 일감(`in_progress`·`in_review`·`blocked`), 또는 pin이 있으면 행이 된다 |
| 세션 행 | 이슈와 연결되지 않은 세션 트리(루트 세션과 그 자식). 루트의 `task_line`을 제목으로 쓴다 |
| 이벤트 | 행의 흐름 그래프에 놓이는 모든 진행 요소. 공통 필드 `id`, `kind`, `issue`, `session`, `title`, `detail`, `at`, `href`, `needs_user`, `urgent`, `pinned`, `parked`, `interested`를 갖는다 |
| 밴드 (flow) | 노드를 묶는 가로 줄. 에픽 밴드(루트와 어떤 세션도 작업하지 않은 일감)와 세션 계보 밴드(spawn 트리 루트가 같은 세션들)가 있다. 하위 일감은 자기 밴드를 만들지 않고 그 일감을 작업한 세션의 밴드에 들어가거나(담당 세션 → 연결 세션 → 부모 일감의 밴드 순) 에픽 밴드에 남는다 |

## 2. 이벤트의 종류

| kind | 내용 |
|---|---|
| `nudge` | 사용자의 결정을 기다리는 flow nudge(`flow_nudge.NudgeBoard`) |
| `gate` | 열린 cflow 런 게이트. 부모 세션이 답하는 게이트는 `for_parent: true`이며 `needs_user`가 아니다 |
| `ask` | 답이 없는 thread 질문 중 런 게이트가 없는 것 |
| `qa` | 열린 QA 질문 |
| `spawn`·`kill`·`adopt`·`restart` | 대기 중인 승인 요청 |
| `session` | 담당 세션과 상태, 역할, `type for this session` 입력창(`input: true`) |
| `plan` | 세션 plan의 제목, 단계 진행(`done`/`steps`), 결정 대기 수(`waiting`) |
| `issue` | 에픽 아래의 하위 일감과 상태·담당·우선순위, 대기 관계(`waits_on`, `waiters`, `waiter_count`, `waiting`, `sync`, `bottleneck`) |
| `thread` | 관련 thread의 제목, 주제, 마지막 메시지 요약, 열린 질문 수(`open_asks`) |
| `message` | 관련 세션이 보내거나 받은 최근 mesh 메시지(최근 24시간) |
| `pin` | 세션이 이 일감에 건 interest pin과 그 설명(`note`) |

한 행의 이벤트 순서는 `pinned` 우선, 그다음 사용자 결정 대기(`needs_user`이고 `parked`가
아님), 종류 순서, 최신순이다. 반복되는 이벤트에는 상한이 있다(`ISSUE_EVENT_LIMIT`,
`THREAD_EVENT_LIMIT`, `MESSAGE_EVENT_LIMIT`). 전체 수는 행의 `progress`·`counts`에 남는다.

### 결정의 상태

- `needs_user`: 사용자가 결정하거나 답해야 하는 이벤트다.
- `parked`: 기다리는 세션이 실행 중이 아닐 때(보류·일시정지·지연·실패) 참이다. 이벤트는
  표시하지만 행의 `needs_user` 수에 넣지 않고, 행 정렬에서도 실행 중 대기 뒤에 둔다.
- `for_parent`: 부모 세션이 답하는 게이트다. `needs_user`는 거짓이다.
- `interested`: 이벤트 자체에 pin이 걸렸거나 그 이벤트가 pin이 걸린 행에 있을 때 참이다.
  `interested`이면서 `needs_user`이고 `parked`·`for_parent`가 아니면 `hot`이다. `hot`
  이벤트는 보드 응답의 `attention` 목록에 `{row_id, row_title, row_issue, event_id, kind,
  kind_label, title, session, at, href, urgent}`로 실려 페이지 위 「관심 대기」 띠에
  표시되고, 흐름 그래프에서도 「관심 · 결정」 배지와 강조 테두리로 그려진다. 수는
  `counts.interested_waiting`이다.

## 3. 세션과 일감의 연결

세션은 다음 중 하나로 일감과 연결된다.

- `sdef.issue`가 그 일감이거나 그 하위 일감이다.
- 세션 task 본문의 `issue: <id>` 참조(`beads.issue_refs`).
- 일감의 `assignee`가 그 세션이다.
- 세션이 그 일감(또는 하위 일감)에 `work_pin`을 걸었다.

세션에 직접 연결된 일감이 없으면 spawn 부모의 연결을 물려받는다. 이슈와 연결되지 않는
세션 트리는 세션 행이 된다. 일감 행의 `project`는 그 행에 연결된 세션의 프로젝트로 정하고,
세션이 없으면 `default`다.

## 4. 데이터 (`GET /api/workboard`)

요청마다 데몬의 기록에서 바로 만든다. 별도 원장과 백그라운드 수집기, LLM 호출이 없다.

| 출처 | 읽는 것 |
|---|---|
| 세션 레지스트리 | `running`·`hold`·`paused`·`delayed`·`failed` 범주 세션. `archived`·`killed`는 읽지 않는다 |
| beads 보드 (`Board.work_boards`) | 각 보드의 이슈 목록과 의존성 엣지. `issues_or_stale`로 캐시를 쓰고, 목록이 엣지를 담고 있으면 추가 조회를 하지 않는다 |
| 게이트 레지스트리 | 열린 cflow 게이트 |
| spawn·kill·adopt·restart 게이트 | `pending`(adopt는 `moving` 포함) 요청 |
| QA 저장소 | `open`·`stale` 질문 |
| thread 저장소 (`ThreadStore.work_threads`) | 실행 중 세션의 thread와, work report가 이슈를 가리키는 thread |
| plan 저장소 (`PlanStore.rail`) | 세션별 plan 요약 |
| nudge 보드 (`app["flow_nudge"]`) | `pending` nudge |
| mesh (`MeshManager.meshes_for_session`·`history`) | 관련 세션의 최근 메시지 |
| pin 저장소 (`PinStore`) | 모든 세션의 pin |

한 출처를 읽지 못하면 나머지로 답하고 `sources`에 그 출처의 오류를 적는다. 페이지는 `ok`와
`absent`를 제외한 출처를 오류 줄로 표시한다. `?project=`는 행을 그 프로젝트로 거른다.

응답의 행은 다음 필드를 갖는다: `id`, `kind`(`epic`·`issue`·`session`), `issue_id`,
`issue`, `title`, `project`, `pinned`, `needs_user`, `parked`, `live`, `busy`, `sessions`,
`ended`, `progress`(`total`, `done`, `current`, `percent`), `last_activity_at`,
`first_activity_at`, `activity_span`, `active_days`, `activity_count`, `counts`,
`issue_edges`, `waits`, `bottlenecks`, `events`. 행 정렬은 `pinned` → 사용자 결정 대기 →
실행 세션 있음 → 최근 활동 순이다.

활동 분산 필드:

- `first_activity_at`: 행의 이벤트 시각, 세션의 `created_at`·`last_activity_at`·
  `held_at`, 루트 일감의 `created_at`·`updated_at` 가운데 가장 이른 시각.
- `last_activity_at`: 같은 값들 중 가장 늦은 시각.
- `activity_span`: `last_activity_at - first_activity_at`(초).
- `active_days`: 이벤트 시각이 걸친 UTC 날짜 수(활동한 날의 수, 최대 86399초까지의
  같은 날 이벤트는 하루로 센다). `activity_count`: 시각이 있는 이벤트 수.

흐름 그래프를 그리기 위한 필드:

- `issue_edges`: 행의 이슈 집합(루트와 그 하위 일감) 안에 양 끝이 있는 엣지
  `{from, to, type}`. `parent-child`(`from`이 자식)와 의존성 엣지(`blocks`·`related` 등)를
  담고, 부모 엣지가 빠진 하위 일감에는 `parent-child`를 합성해 넣는다.
- `issue` 이벤트의 `parent_issue`: 그 하위 일감의 부모 id(없으면 `null`).
- `session` 이벤트의 `issues`: 그 세션에 연결된 일감 id 목록(정렬). 이벤트 공통 필드
  `issue`는 행의 루트 id이므로 세션 연결에는 쓰지 않는다.
- `pin` 이벤트의 `pin_issue`: 세션이 pin을 건 일감 id.
- 보드 응답의 `attention`과 `counts.interested_waiting`(위 「결정의 상태」 절).

대기 관계(`blocks` 엣지: `from`이 `to`를 기다린다):

- `issue` 이벤트의 `waits_on`: 이 일감이 기다리는 열린 blocker 목록
  `{id, title, status, assignee, row}`(id 정렬). `waiters`: 이 일감을 기다리는 열린 일감
  목록(최대 `WAITERS_LIMIT`건), `waiter_count`: 전체 수. `waiting`: `waits_on`이 비어 있지
  않음, `sync`: `waits_on`이 2건 이상, `bottleneck`: 열린 waiter가 2건 이상.
- `status`가 `closed`·`deferred`·`done`·`cancelled`인 일감과 그런 blocker는 대기 계산에서
  빠진다(`WAIT_ENDED_STATUSES`).
- 행의 `waits`: 행의 이슈 집합(루트와 하위 일감)이 기다리는 모든 관계
  `{from, to, from_title, to_title, to_status, to_row, to_in_row}`. blocker가 다른 행이나
  보드 밖에 있으면 `to_in_row: false`이고 `to_row`가 그 일감의 루트 id다.
- 행의 `bottlenecks`: 행의 이슈 중 waiter가 2건 이상인 일감
  `{id, title, status, assignee, row, waiter_count, waiters}`(많은 순).
- `counts.waiting`(대기 중인 이슈 수), `counts.bottlenecks`, 보드 `counts.waiting_issues`·
  `counts.bottlenecks`.

미할당 에이전트 일감(`unclaimed`):

- 에이전트 세션이 만든(`created_by`가 세션 이름 패턴 `^s\d+`에 맞거나 세션 레지스트리에
  있는 세션) 일감 중 종료 상태(`closed`·`deferred`·`done`·`cancelled`·`tombstone`)가
  아니고, 그 루트가 어떤 행에도 속하지 않는 것을 최신 생성 순으로 나열한다. 할당된 세션이
  살아 있거나 진행 중이면 행이 생기므로 여기 들어오지 않는다. 에이전트가 만든 뒤 할당이나
  진행 없이 남은 일감이 행 흐름에서 사라지지 않게 보드 위에 남기는 목록이다.
- 각 항목은 `{id, title, status, priority, issue_type, assignee, created_by, created_at,
  updated_at, parent, root, board, project}`이다. `project`는 만든 세션이 지금 세션
  레지스트리에 있으면 그 세션의 프로젝트이고, 없으면 `default`다.
- `?project=`는 행과 같은 방식으로 이 목록에도 적용된다. 보드 `counts.unclaimed`가 수다.

## 5. interest pin

세션은 어떤 일감의 진행에 자신이 기여하지만 그 일감이 `sdef.issue`가 아닐 때, 그 일감에
약한 관심 관계를 걸 수 있다. pin은 `assignee`를 바꾸지 않고 일감 그래프에 엣지를 더하지
않는다. 세션당 최대 50개다.

| 경로 | 호출 |
|---|---|
| MCP | `work_pin(issue, note?)`, `work_unpin(issue)`, `work_pins(session?, all?)` |
| CLI | `claunch work pin <issue> [--note ...]`, `claunch work unpin <issue>`, `claunch work pins` |
| HTTP | `POST /api/work/pins`, `DELETE /api/work/pins/{issue}?session=`, `GET /api/work/pins` |

pin은 데몬 디렉터리의 `work_pins.json`에 `{session, issue, note, at}`로 저장한다
(`daemon/work_pins.py`, `paths.work_pins()`). pin이 걸린 일감의 행은 `pinned: true`로 앞에
오고, pin 자체가 `pin` 이벤트로 그 행에 표시된다. 지침은 MCP instructions와 prompt pack
`mcp-work`에 있다.

## 6. 화면 (`web/static/workboard-page.js`)

- 머리줄: 제목, 요약(행·응답 대기·고정·실행 세션·작업 중·관심 대기·대기·병목·미할당),
  프로젝트 선택, 표시 기준 선택, 최신 기간 선택, 기준 설명, 새로 읽기 버튼, 기준 시각.
- 행 필터(`FILTER_MODES`, 페이지 상태이며 다시 읽지 않고 즉시 적용):
  - `focus`(기본): 최신 또는 롱테일.
  - `recent`: 최신만. `last_activity_at`이 최근 `recentDays`일 이내(기본 7일, 1·3·7·14·30일
    선택).
  - `longtail`: 롱테일만. `activity_span`이 7일 이상이고 `active_days`가 2일 이상인 행
    (`LONGTAIL_MIN_SPAN_DAYS`, `LONGTAIL_MIN_ACTIVE_DAYS`). 오래 반복된 일감을 최신
    일감과 함께 보기 위한 기준이다.
  - `all`: 전체 행.
  - `pinned` 행과 `needs_user`가 있는 행은 어느 기준에서든 항상 표시한다(「관심 대기」 띠가
    가리키는 행이 사라지지 않게).
  - 요약의 행 수는 `표시/전체`로 표시하고, 맞는 행이 없으면 기준을 바꾸라는 안내를 보여
    준다.
- 「관심 대기」 띠: `hot` 이벤트를 종류 배지·제목·행 id·세션·경과 시간과 함께 나열한다.
  항목을 누르면 그 행의 노드로 스크롤하고 상세 패널을 연다.
- 「미할당 에이전트 일감」 목록: `unclaimed`를 상태·id 링크·우선순위·종류·제목·담당·만든
  세션 링크·생성 경과 시간과 함께 최신 생성 순으로 보여 준다(높이 220px 안에서 스크롤).
- 같은 `unclaimed`를 행 목록 맨 위의 합성 행(`workboard-page.js`의 `unclaimedRow`,
  `kind: unclaimed`, 밴드 라벨 「미할당」)으로도 그린다. 각 일감이 생성 시각(`created_at`)에
  놓이는 `issue` 이벤트 노드가 되어 왼쪽이 오래된 것, 오른쪽이 최신이다. 노드를 누르면
  상세 패널에 그 일감 카드(제목 링크, 상태·우선순위·상세, 만든 세션)가 열린다.
- 행 머리: 일감 id 링크(또는 세션 루트 링크), `pin` 표시, 결정 수 배지, 병목 배지, 제목,
  상태·종류·우선순위·프로젝트·세션 수·대기 수·최종 활동, 하위 일감 진행 막대, 병목 일감
  id 목록.
- 흐름 그래프(`workboard-page.js`의 순수 함수 `layoutRow`가 계산): 한 열에 노드 하나가
  놓이고 열은 시간순이다(에픽 루트 노드가 있는 행은 맨 왼쪽 0열에 루트 노드). 밴드는
  에픽 루트 밴드와 세션 계보 밴드(spawn 트리 루트가 같은 세션들)가 있고, 에픽 루트
  밴드가 먼저 온다. 하위 일감은 자기 밴드를 만들지 않는다: 그 일감을 작업한 세션
  (담당 세션 → 연결 세션 → 부모 일감의 밴드 순)의 밴드에 들어가고, 작업한 세션이 없으면
  에픽 밴드에서 시간축을 따라 흐른다. 첨부(plan·결정·pin·스레드·메시지)는 세션을 따르고,
  세션이 없는 스레드는 일감을 따른다. 그래프 위에는 열별 시각 눈금이 있고 호(弧) 엣지가
  관계를 그린다: `parent`(이슈 트리, 부모→자식), `dep`(의존성), `works`(일감→세션),
  `spawn`(세션 부모→자식), `thread`(일감→스레드), `pin`(일감→pin),
  `attach`(세션→plan·스레드·메시지·결정·pin). 부모 관계가 순환해도 레이아웃이 멈추지
  않는다.
- 화면에 기본으로 그리는 선은 정확한 유향 그래프가 아니라 분류된 시계열 작업 순서다
  (`workboard-page.js`의 `flowGraph`).
  - **밴드 시간 축선**: 각 밴드의 노드를 시간순으로 이어, 같은 밴드 안에서 이웃한 두
    노드 사이를 가로 직선으로 잇는다. A→B 관계가 B→C로 이어진다고 보는 통합이라,
    루트가 모든 하위 일감을 가리키는 별 모양의 선이 생기지 않는다.
  - **진입 연결선**: 루트 밴드가 아닌 밴드마다 에픽 루트(세션 행이면 루트 세션)에서
    그 밴드의 첫 노드로 가는 선 하나만 그린다.
  - **대기 선**: 같은 행 안의 대기 관계(`layout.waits`, 한쪽 끝이 행 밖이면 그리지 않음)를
    점선 `e-wait` 선으로 그린다. 대기 선의 레일은 밴드 중심에서 6px 옮겨 시간 축선과
    겹치지 않게 한다. 행 밖 blocker를 기다리는 관계는 노드의 「대기」/「동기화」 배지와
    상세 패널의 「막는 일감」 목록, 에픽 상세의 「행 밖 일감 대기」 목록에 나타난다.
  - 노드를 선택하면 그 노드에 실제로 연결된 관계 엣지만 상세 패널과 함께 강조해 보여
    준다(`routeEdges`, 클래스 `wb-edge sel`).
- 엣지 선은 곡선 없이 둥근 모서리의 격자(수직·수평)로만 그린다(`routeEdges`).
  - 맨해튼 거리(`|dx|+|dy|`)가 360px 이상이거나 열을 3개 이상 건너는 긴 엣지는
    출발·도착 사이 가운데 열 사이의 세로 트랙에서 꺾고, 짧은 엣지는 출발 열 바로 옆
    트랙에서 꺾는다. 세로 트랙은 열 사이 빈칸(24px) 안에서 4px 간격의 자기 x 슬롯을
    받으므로 세로 구간끼리 겹치지 않는다.
  - 같은 밴드 안의 가로 구간은 세로 위치를 레일로 나눈다(밴드 중심 ±33px, 3px 간격,
    최대 23개). x 구간이 겹치는 두 가로 구간은 서로 다른 레일을 받으므로 같은 y에
    겹쳐 그려지지 않는다.
  - 관계 엣지 데이터(`layoutRow().edges`)에서는 같은 두 노드를 잇는 관계가 여러
    종류면 한 선으로 합치고(`parent` > `spawn` > `dep` > `works` > `thread` >
    `pin` > `attach` 우선), 다른 `dep` 경로로 도달할 수 있는 전이적 `dep` 엣지는
    지우며, A→B→C처럼 일직선 `dep` 사슬은 중간 노드를 `via`로 갖는 하나의 엣지로
    합쳐 선형 의존 관계로 평탄화한다.
- 그래프 캔버스는 처음 그려질 때 오른쪽 끝(가장 최신 쪽)으로 스크롤해 시작한다.
  사용자가 스크롤한 캔버스는 15초 주기의 다시 그리기에서도 그 위치를 유지한다.
  마우스나 펜으로 끌어 가로로 이동할 수 있다(터치는 네이티브 스크롤). 4px 넘게 끌면
  노드 클릭으로 처리하지 않는다.
- 노드: 종류 배지, 제목, 상태·경과 시간. 같은 두 세션 사이의 1:1 메시지가 2건 이상이면
  방향과 관계없이 한 `msgstack:<a>|<b>` 노드로 묶는다(`stackMessageEvents`). 노드는 가장
  최근 메시지의 시각 위치에 놓이고 `×N` 배지를 단다. 방향이 하나면 제목이 `a → b`,
  `a → b`와 `b → a`처럼 두 방향 이상이면 `a ↔ b`다. 클릭하면 상세 패널에 모든 메시지가
  최신순으로 방향·종류·mesh·시각·본문과 함께 나열된다. 받는 세션이 둘 이상인 broadcast
  메시지는 묶지 않고 각각 노드로 둔다. `hot`은 「관심 · 결정」 배지와 강조 테두리,
  `urgent`는 「긴급」, `needs_user`는 「결정」, `pinned`는 `pin` 배지로 표시한다.
  `parked`는 흐리게, `for-parent`는 점선 테두리다. `waiting`은 「대기」, `sync`는
  「동기화 N」(막는 일감 수), `bottleneck`은 「병목 N」(기다리는 일감 수) 배지와 테두리
  색으로 표시한다.
- 상세 패널의 일감 카드에는 「막는 일감」과 「이 일감을 기다리는 일감」 목록(각각 id 링크,
  상태, 제목, 담당)이 붙는다. 에픽 루트 카드에는 그 행의 병목 일감과 행 밖 일감 대기
  목록이 붙는다.
- 상세 패널: 노드를 누르면 그래프 아래에 그 이벤트 카드가 열린다. 이벤트 카드는 종류 배지,
  제목 링크, 경과 시간, 본문, 선택지, 마감 시각을 담는다. 세션 노드의 패널에는
  `type for this session` 입력창이 있다. Enter는 `POST /api/sessions/<name>/keys`로 한 줄
  (줄바꿈이 있으면 붙여넣기)을 보낸다. 입력 중인 초안과 포커스, 그래프의 가로 스크롤
  위치는 15초 주기의 다시 그리기에서도 유지한다.
- 페이지가 보이는 동안 15초마다 다시 읽는다. 다른 페이지로 가면 멈춘다(`WorkboardPage.stop`).
  작업 보드 응답은 크고 데몬이 바쁠 때 수 초가 걸리므로, 이 읽기는 공유 `api()`의 30초
  제한 대신 자체 120초 제한(`REQUEST_TIMEOUT_MS`)을 쓰고 `noBatch`로 다른 화면 읽기와
  같은 배치에 묶이지 않게 보낸다. 실패하면 5초 뒤(`RETRY_MS`) 다시 읽는다.

## 7. 이 회차에서 하지 않은 것

- 페이지 안에서 게이트·승인 요청을 직접 눌러 답하는 버튼. 지금은 세션 링크로 이동해 답한다.
- 일감의 담당 이동·상태 변경. 그 일은 beads 보드와 `claunch beads update`가 맡는다.
- pin 해제의 자동 만료. 일이 끝나면 세션이 `work_unpin`을 부른다.
