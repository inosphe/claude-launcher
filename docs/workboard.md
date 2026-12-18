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
- 에이전트 세션이 만들었지만 어느 행에도 속하지 않은 열린 일감은 그 세션의 이벤트에
  실려 흐름 그래프와 상세 카드 안에 표시한다.
- 세션 집합 튜플의 서브셋을 후보 키로 두고 우선순위 지표로 고른 가상 그룹으로 에픽 행을
  묶어 보여 준다. 그룹은 행을 대신하는 합성 행이 아니라 행 목록 위의 헤더다.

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
| favorite 저장소 (`FavoriteStore`) | 행과 이벤트 카드의 favorite |

한 출처를 읽지 못하면 나머지로 답하고 `sources`에 그 출처의 오류를 적는다. 페이지는 `ok`와
`absent`를 제외한 출처를 오류 줄로 표시한다. `?project=`는 행을 그 프로젝트로 거른다.

응답의 행은 다음 필드를 갖는다: `id`, `kind`(`epic`·`issue`·`session`), `issue_id`,
`issue`, `title`, `project`, `pinned`, `needs_user`, `parked`, `live`, `busy`, `sessions`,
`ended`, `progress`(`total`, `done`, `current`, `percent`), `last_activity_at`,
`first_activity_at`, `activity_span`, `active_days`, `activity_count`, `counts`,
`issue_edges`, `waits`, `bottlenecks`, `events`, `favorite`, `favorite_weight`,
`favorite_at`. 행 정렬은 favorite 누적 가중치(`favorite_weight`) 내림차순 → 최근 favorite
시각(`favorite_at`) 내림차순 → `pinned` → 사용자 결정 대기 → 실행 세션 있음 → 최근 활동
순이다. `favorite`가 없는 행은 가중치 0이므로 기존 정렬이 그대로 적용된다.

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
- `session` 이벤트의 `created_issues`: 그 세션이 만들었지만 어느 행에도 속하지 않은 열린
  일감 목록(최신 생성 순). `created_by`가 에이전트 세션 이름 패턴 `^s\d+`에 맞거나 세션
  레지스트리에 있는 세션이고, 종료 상태(`closed`·`deferred`·`done`·`cancelled`·`tombstone`)가
  아니며, 그 루트가 어떤 행에도 속하지 않는 일감이다. 각 항목은 `{id, title, status,
  priority, issue_type, assignee, created_by, created_at, updated_at, parent, root, board,
  project}`이고 `project`는 만든 세션이 지금 세션 레지스트리에 있으면 그 세션의
  프로젝트, 없으면 `default`다. 할당된 세션이 살아 있거나 진행 중인 일감은 행이 있으므로
  들어오지 않는다. `?project=`로 행이 걸러지면 그 행의 세션 이벤트와 함께 빠진다.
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

가상 세션 집합 그룹(`workboard.compute_groups`):

- 에픽 행마다 `S_i` 세션 집합을 출처별로 모은다. `creator`는 루트와 하위 일감의
  `created_by` 가운데 에이전트 세션, `thread`는 그 행의 일감을 가리키는 스레드(없으면
  소유 세션이 속한 행)의 구성원(`ThreadStore.work_threads`의 `participants`: 소유 세션 +
  guests + work report 항목 `sessions`), `working`은 기존 행 연결로 계산하는
  `row_sessions`다. `union`은 셋의 합집합이다. `user`·`system`·`operator:*`와 빈 이름은
  뺀다.
- 후보 키는 `S_i`의 비어 있지 않은 부분집합 가운데 크기가 `GROUP_SUBSET_LIMIT`(4) 이하인
  것과 `S_i` 전체다. 순서 없는 튜플 `tuple(sorted(...))`로 정규화한다. 후보가 되는 행
  집합 `G_T`는 `T ⊆ S_i`인 행이며 2개 이상이어야 한다. `min_purity`가 0보다 크면
  `|T| / |S_i| < min_purity`인 행을 `G_T`에서 뺀다.
- 후보 우선순위는 `explained = Σ_{i∈G_T} |T| / |S_i|` → `|G_T|` → `|T|` →
  `source_rank` → `T`의 사전식 오름차순이다. `source_rank`는 키의 각 세션에 대해 생성과
  쓰레드 양쪽이면 3, 생성만이면 2, 쓰레드만이면 1, 작업만이면 0을 주고 구성원 전체의
  최댓값을 세션별로 구한 뒤 평균낸 값이다.
- 높은 후보부터 꺼내 아직 배정되지 않은 구성원이 2개 이상이면 그 전원을 그룹에 배정한다.
  한 행은 한 그룹에만 속하고, 배정되지 않은 행은 단독 행이다.
- `mode`는 `creator`·`thread`·`working`·`union`, 기본 `auto`다. `auto`는 네 출처 각각을
  계산해 `(배정된 행 수, explained 합, 평균 purity, -그룹 수)`가 가장 높은 출처를 고른다.
  같으면 `GROUP_MODES` 순서에서 앞선 출처가 이긴다.
- 응답: 각 행의 `group`은 `{id, key, sessions, source, purity}` 또는 `null`이고, 보드의
  `groups`는 `{id, key, sessions, source, row_ids, explained, purity, source_rank, counts,
  pinned, last_activity_at}` 목록이다(`counts`는 행 수·고정·결정 대기·실행·작업 중·대기·
  병목·favorite 가중치 합). 그룹 정렬은 구성원 favorite 가중치 합 내림차순 → 구성원 고정
  여부 → 결정 대기 합 → 실행 세션 합 → 최근 활동 → id 순이다. 보드 `counts.groups`가
  그룹 수이고, `grouping`은 `{requested, selected, min_purity, metrics}`다.
  `GET /api/workboard`는 `?group=auto|creator|thread|working|union`,
  `?purity=0..1`, `?session=<name>`을 받는다. `session`을 주면 그룹은 전체 보드에서 먼저
  계산한 뒤 그 세션과 관련된 그룹(그룹 키에 세션이 있거나, 구성원 행의 세션 집합에
  세션이 있음)과 그 구성원 행만 남긴다. 응답의 `session`은 그 이름 또는 `null`이고
  `groups`·`rows`·`counts`·`attention`·`favorites`는 남은 행 기준이다.

## 5. interest pin과 favorite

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

### favorite

행이나 이벤트 카드에 사용자가 favorite 표시를 걸어 강조하고 상단으로 정렬한다. favorite은
데몬 디렉터리의 `work_favorites.json`에 `{kind: "row"|"event", row_id, event_id, title, at}`로
저장한다(`daemon/work_favorites.py`, `paths.work_favorites()`). 최대 500개이고 한 항목의
`row_id`·`event_id`는 240자, `title`은 300자다.

| 경로 | 호출 |
|---|---|
| HTTP 목록 | `GET /api/work/favorites` |
| HTTP 추가 | `POST /api/work/favorites` — 본문 `{kind, row_id, event_id?, title?}` |
| HTTP 삭제 | `DELETE /api/work/favorites` — 본문 또는 쿼리 `{kind, row_id, event_id?}` |

누적 가중치는 한 행에 대해 행 favorite이면 `FAVORITE_ROW_WEIGHT`(3), 그 행의 favorite
이벤트 카드마다 `FAVORITE_EVENT_WEIGHT`(1)를 더한 값이다. 행의 `favorite_weight`가 이
값이고 `favorite`는 행 favorite 여부, `favorite_at`은 행과 이벤트 favorite 가운데 가장 늦은
시각이다. 이벤트마다 `favorite`·`favorite_at`이 붙는다. 행 정렬과 그룹 정렬은 이 가중치
합을 먼저 본다. 보드 응답의 `favorites`는 `{rows: [{id, at}], events: [{row_id, event_id,
title, at}]}`이고 `counts.favorite_rows`·`counts.favorite_events`가 수를 센다. 페이지가
나중에 합성하는 이벤트 id(`msgstack:...`, `issue:...`)에 건 favorite도 같은 방식으로
행 가중치에 포함되며 응답의 `favorites.events`로 내려가 화면에서 다시 붙는다.

## 6. 화면 (`web/static/workboard-page.js`)

- 머리줄: 제목, 요약(행·응답 대기·고정·실행 세션·작업 중·관심 대기·대기·병목·그룹·
  favorite 행·이벤트), 프로젝트 선택, 표시 기준 선택, 그룹 방식 선택(자동·생성 세션·
  쓰레드 구성원·작업 세션·합집합), 최신 기간 선택, 기준 설명, 새로 읽기 버튼, 기준 시각.
  그룹 방식을 바꾸면 `?group=`으로 다시 읽는다.
- favorite: 행 머리(에픽 헤더)·흐름 노드·상세 이벤트 카드·에픽 상세 카드에 별 버튼을
  두어 `POST`/`DELETE /api/work/favorites`로 켜고 끈다. 켜면 즉시 로컬 상태를 바꿔
  다시 그리고 보드를 다시 읽어 가중치 정렬을 반영한다. 행과 이벤트 노드·카드는 노란
  강조선과 배경, 별 배지로 표시하고, 행/그룹 머리에는 `★ N` 가중치 배지와 그룹 헤더의
  favorite 합계가 붙는다. 페이지가 다시 읽을 때 `board.favorites`로 화면이 만든
  합성 이벤트 id까지 되살린다(`hydrateFavorites`).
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
- 만든 세션의 이벤트: `session` 이벤트의 `created_issues`를 `layoutRow`가 그 자리에서
  `issue` 이벤트 노드로 펼친다(`expandCreatedIssues`). 각 노드는 생성 시각(`created_at`)에
  놓이고 만든 세션과 같은 밴드에 붙으며, 세션 노드에서 `attach` 엣지로 이어진다. 세션
  노드에는 「만든 일감 N」 배지가 붙고, 세션 이벤트 카드는 「만든 미할당 일감 N」 목록
  (상태·id 링크·우선순위·종류·제목 링크·담당·생성 경과 시간)을 보여 준다. 노드를 누르면
  상세 패널에 그 일감 카드(제목 링크, 상태·우선순위·상세, 만든 세션)가 열린다.
- 가상 그룹(`arrangeGroups`, `groupHead`): 행 필터를 통과한 행을 `row.group.id`로
  묶고, 같은 그룹의 표시 행이 2개 이상일 때만 그룹을 그린다. 그룹은 첫 표시 행 자리에
  놓이고 구성원 행들은 그룹 안에 행 순서대로 이어진다. 표시 행이 1개만 남은 그룹의 행은
  그룹 없이 단독으로 표시한다.
  - 그룹-간 구분: 그룹이 하나라도 있으면 행 목록을 카드 사이 간격(`12px`)이 있는 세로
    배치로 바꾸고, 그룹마다 `section.wb-group` 카드(왼쪽 4px 강조선 `#d29922`)로
    감싼다. 그룹 헤더에는 `그룹` 배지, 접기·펴기 버튼, 세션 이름 칩 링크(최대 4개와
    `+N`), 출처 배지(`생성`·`쓰레드`·`작업`·`합집합`), 표시 행 기준 합계(일감·고정·결정·
    정리·실행·작업 중·대기·병목), 대표성(`purity` 백분율), 최근 활동 시각이 붙는다.
  - 그룹-내 구분: 구성원 행은 `section.wb-group` 안의 `div.wb-group-rows`(왼쪽 들여쓰기
    10px, 2px 세로 구분선, 어두운 배경 `#0a0e14`)에 들어가고 `in-group` 클래스와
    `data-group`을 받는다. 그룹 밖 행은 `section.wb-standalone` 카드에 모아 상단에
    `단독 행` 배지와 `그룹 없음 · N개` 머리줄을 두어 그룹 안의 행과 구분한다. 그룹이
    하나도 없으면 기존의 단일 `wb-rows` 목록을 그대로 쓴다.
  - 접은 그룹은 헤더만 남기고 구성원 행을 숨긴다. 접기 상태는 페이지 메모리에만 두고
    그룹 방식을 바꾸면 초기화한다.
- closed 행(`isClosedRow`: `row.issue.status === "closed"`): 기본 상태에서는 에픽 헤더만
  그리고 흐름 그래프와 상세 패널을 그리지 않는다. 헤더의 `▸ 펼치기` 버튼을 누르면
  `expandedClosed`에 기억해 그 행의 그래프와 상세 패널을 펼치고 버튼이 `▾ 닫기`로 바뀐다.
  다시 닫으면 헤더만 남는다.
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
    준다(`routeEdges`, 클래스 `wb-edge sel`). 각 엣지는 선을 만든 근거
    `evidence` 목록을 함께 싣는다: `parent`·`dep`는 일감 이벤트(또는 `issue_edges`
    항목), `works`·`spawn`은 세션 이벤트, `thread`·`pin`·`message`·`attach`는 해당
    이벤트, `wait`는 `row.waits` 항목과 관련 일감 이벤트다. `dep` 사슬을 합칠 때도
    근거를 합친다.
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
- 연관 이벤트(`relatedRelations`, `relatedSection`): 노드를 선택하면 이벤트 카드 아래에
  선택 노드에 닿은 모든 선을 관계 유형 배지(`부모 일감`·`일감 의존`·`일감 작업`·`세션 생성`·
  `스레드 연결`·`pin 연결`·`연결 이벤트`·`일감 대기`·`밴드 시간 순서`·`밴드 진입 연결`),
  방향(`→`/`←`), 상대 노드 버튼과 함께 나열한다. 각 항목에는 선을 만든 구체적인 이벤트
  근거(`evidence`: 종류 배지·제목·상세·경과 시간)가 붙고, 그래프 노드가 있는 근거는 그
  버튼을 눌러 해당 노드로 이동할 수 있다. 합성된 밴드 시간 순서와 진입 연결은 두 끝 노드의
  이벤트를 근거로 보여 준다.
- 페이지가 보이는 동안 15초마다 다시 읽는다. 다른 페이지로 가면 멈춘다(`WorkboardPage.stop`).
  작업 보드 응답은 크고 데몬이 바쁠 때 수 초가 걸리므로, 이 읽기는 공유 `api()`의 30초
  제한 대신 자체 120초 제한(`REQUEST_TIMEOUT_MS`)을 쓰고 `noBatch`로 다른 화면 읽기와
  같은 배치에 묶이지 않게 보낸다. 실패하면 5초 뒤(`RETRY_MS`) 다시 읽는다.
- 세션 페이지의 work 패널(`work-pane.js`, `WorkPane`): 세션 헤더의 `◈ work`
  (`term-workbtn`) 버튼으로 여는 세션 패널이다. `WorkboardPage.create({host, session,
  pane: true})`로 페이지와 같은 렌더러의 별도 인스턴스를 만들고, `GET
  /api/workboard?session=<세션>&group=auto`를 읽는다. 패널은 관련 그룹 수·행 수와
  새로 읽기 버튼을 머리에 두고, 각 관련 그룹을 페이지와 같은 `groupSection`(그룹 헤더,
  행, 흐름 그래프, 상세 패널, favorite, closed 접기)으로 그린다. 관련 그룹이 없으면
  빈 상태 안내를 보여 준다. 패널은 도킹·플로팅 창·캔버스 패널 창에서 같은 인스턴스
  규칙(`mount`/`unmount`/`create`)을 쓴다.

## 7. 이 회차에서 하지 않은 것

- 페이지 안에서 게이트·승인 요청을 직접 눌러 답하는 버튼. 지금은 세션 링크로 이동해 답한다.
- 일감의 담당 이동·상태 변경. 그 일은 beads 보드와 `claunch beads update`가 맡는다.
- pin 해제의 자동 만료. 일이 끝나면 세션이 `work_unpin`을 부른다.
- favorite의 MCP 도구와 CLI 명령. 지금은 페이지의 별 버튼과 HTTP 경로만 제공한다.
- 세션 work 패널의 독립 필터·그룹 방식 선택. 패널은 자동 그룹(`auto`)과 세션 관련
  그룹만 보여 준다.
