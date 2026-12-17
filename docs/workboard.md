# 작업 보드 (claunch-7oy1d)

대시보드 rail 메뉴 **Work**(`#/work`)가 여는 페이지다. 목적은 진행 중인 모든 작업의 맥락을
한 화면에서 모아 보는 것이다. 화면의 기본 구조는 2차원 매트릭스이다.

- 왼쪽(행): 최상위 beads 일감(에픽). 이슈에 속하지 않는 세션 트리는 세션 행으로 따로 둔다.
- 오른쪽(진행): 담당 세션, 하위 일감, 관련 thread 메시지, 사용자 입력(`type for this session`),
  메시지, plan, 사용자 결정이 필요한 게이트·nudge, 그리고 세션이 건 interest pin.

claunch-29dda의 작업 트리 보드를 대체했다. 옛 주소 `#/timeline`·`#/context`는 여전히 이
페이지를 연다.

## 1. 단위

| 단위 | 내용 |
|---|---|
| 행 (에) | `parent-child` 관계로 최상위에 있는 beads 일감. 아래에 연결된 세션, 진행 중인 하위 일감(`in_progress`·`in_review`·`blocked`), 또는 pin이 있으면 행이 된다 |
| 세션 행 | 이슈와 연결되지 않은 세션 트리(루트 세션과 그 자식). 루트의 `task_line`을 제목으로 쓴다 |
| 이벤트 | 행 오른쪽에 놓이는 모든 진행 요소. 공통 필드 `id`, `kind`, `issue`, `session`, `title`, `detail`, `at`, `href`, `needs_user`, `urgent`, `pinned`, `parked`를 갖는다 |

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
| `issue` | 에픽 아래의 하위 일감과 상태·담당·우선순위 |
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
`ended`, `progress`(`total`, `done`, `current`, `percent`), `last_activity_at`, `counts`,
`events`. 행 정렬은 `pinned` → 사용자 결정 대기 → 실행 세션 있음 → 최근 활동 순이다.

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

- 머리줄: 제목, 요약(행·응답 대기·고정·실행 세션·작업 중), 프로젝트 선택, 새로 읽기 버튼,
  기준 시각.
- 매트릭스 머리줄: 「에픽 · 최상위 일감」, 「결정 필요」, 「세션」, 「plan」, 「하위 일감」,
  「스레드」, 「메시지」, 「pin」의 8열.
- 행 왼쪽: 일감 id 링크(또는 세션 루트 링크), `pin` 표시, 결정 수 배지, 제목, 상태·종류·
  우선순위·프로젝트·세션 수·최종 활동, 하위 일감 진행 막대.
- 행 오른쪽: 열마다 그 종류의 이벤트 카드. 이벤트 카드는 종류 배지, 제목 링크, 경과 시간,
  본문, 선택지, 마감 시각을 담는다. `needs_user` 이벤트는 강조하고, `parked` 이벤트는
  흐리게 표시한다.
- 세션 이벤트에는 `type for this session` 입력창이 있다. Enter는 `POST /api/sessions/<name>/keys`로
  한 줄(또는 줄바꿈이 있으면 붙여넣기)을 보낸다. 종료된 세션은 데몬이 입력 일지에 대기시키고
  그 결과를 표시한다. 입력 중인 초안과 포커스는 15초 주기의 다시 그리기에서도 유지한다.
- 페이지가 보이는 동안 15초마다 다시 읽는다. 다른 페이지로 가면 멈춘다(`WorkboardPage.stop`).
  좁은 화면에서는 열을 세로로 쌓는다.

## 7. 이 회차에서 하지 않은 것

- 페이지 안에서 게이트·승인 요청을 직접 눌러 답하는 버튼. 지금은 세션 링크로 이동해 답한다.
- 일감의 담당 이동·상태 변경. 그 일은 beads 보드와 `claunch beads update`가 맡는다.
- pin 해제의 자동 만료. 일이 끝나면 세션이 `work_unpin`을 부른다.
