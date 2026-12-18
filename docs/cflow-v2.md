# cflow v2 — 조합자 문법, statechart IR, 위임 실행, 명세

이슈: `claunch-yq80p`. 설계 논의 기록은 그 이슈의 ANALYSIS-1~7 코멘트에 있다.
이 문서는 v2의 정본 규격이다. 구현은 `src/claude_launcher/cflow2/`에 있고,
v1(`src/claude_launcher/cflow/`)과 병행한다.

## 0. 결정 사항

| 항목 | 결정 | 출처 |
|---|---|---|
| 런타임 | v1과 별도 런타임. v1 엔진·상태 디렉터리를 공유하지 않는다 | 사용자 선택 |
| IR | 표면 문법과 실행 사이에 IR을 둔다. IR은 계층적 statechart(SCXML 계열)다 | ANALYSIS-6 |
| 재귀 | 같은 런 안의 재귀 호출은 금지한다. `call`은 컴파일 시점에 펼친다 | 사용자 결정 |
| 실행 주체 | `inline`, `subagent`, `session` 세 가지. 첫 단계에서 지원하던 `headless`는 claunch-xjbrh에서 제거했다(6.4) | 사용자 결정 |
| capability | 실행 주체가 기대는 하네스·provider 기능을 원자 단위로 정의하고 `~/.claude-launcher/.claunch.yaml`의 provider에서 기술한다. 기능에 따라 갈라지는 모든 경로에 fallback을 정의한다 | 사용자 결정, 6절 |
| 정의 | 첫 v2 정의는 `improv-worker-v2`. v1 정의는 deprecated 표시 후 유지한다 | 사용자 선택 |

## 1. 파일과 레이어

- v2 정의는 각 레이어의 `v2/` 하위 디렉터리에 둔다.
  - 패키지: `src/claude_launcher/workflows/v2/*.yaml`
  - 전역: `~/.claude-launcher/workflows/v2/*.yaml`
  - 프로젝트: `<repo>/.claunch/workflows/v2/*.yaml`
- 우선순위는 v1과 같다: 프로젝트 → 전역 → 패키지.
- 데몬은 기동할 때 패키지 레이어를 `<데몬 디렉터리>/cflow2-package/`로 복사하고,
  종료할 때까지 패키지 레이어를 그 사본에서 읽는다(`layers.pin_package`,
  claunch-nzrdb). 데몬은 editable 설치로 돌기 때문에 Python 코드는 기동 시점의
  것이 유지되고, YAML은 체크아웃이 갱신될 때 함께 바뀐다. 사본이 없으면 기동 뒤
  master가 fast-forward될 때 구 컴파일러가 새 키를 쓴 정의를 거절한다(예:
  `unknown key 'member_executor' in group`). 디스크의 패키지 파일이 사본과
  달라지면 정의 목록(`GET /api/cflow/workflows`)의 항목이 `package_drift`
  (`files`, `pinned_at`)를 싣는다. 여기에는 그 정의 자신의 파일과 그 정의가
  include·call하는 패키지 파일이 포함된다. 같은 응답의 `package_pin`에는
  `changed`·`added`·`removed` 파일 목록이 들어가고, 런 상세
  (`GET /api/cflow2/run`)에는 `package_drift`가 들어간다. 새 세션·spawn 폼과
  런 페이지의 시작 패널, 런 화면은 이 값을 안내 줄로 표시한다. 새 정의를
  적용하려면 데몬을 재기동한다. 전역·프로젝트 레이어는 고정하지 않는다.
  세션의 MCP 프로세스와 CLI는 고정하지 않고 디스크의 패키지 디렉터리를 읽는다.
  그래서 데몬이 시작한 런(`cflow2_web.start_run`: 세션 생성·spawn과 함께
  시작되는 런, 대시보드의 시작 버튼)의
  `state.source`는 사본 경로(`<데몬 디렉터리>/cflow2-package/<이름>.yaml`)를
  가리키고, MCP·CLI로 시작된 런은 패키지 디렉터리의 경로를 가리킨다. 다음
  회차는 이름으로 먼저 다시 읽으므로(`runtime._next_round_chart`) 두 경우의
  동작은 같다. `source`는 그 회차를 컴파일한 파일의 위치를 기록할 뿐이다.
- 생성 파일(PM이 자식마다 쓰는 절차 파일): `<세션 디렉터리>/.cflow2/generated/*.yaml`.
  레이어 탐색 대상이 아니며 spawn의 `workflow`에 절대 경로로 넘긴다(v1의
  `.cflow/generated/`와 같은 규칙). 데몬은 그 경로가 요청 세션(또는 부모 세션)의
  `.cflow2/generated` 디렉터리 안에 있는지 확인한 뒤에만 읽는다
  (`daemon/cflow2_web.choose`).
- 정의는 이름으로만 찾는다. `include`, `call`, `group.run`, `GET /api/cflow2/definition`,
  이름으로 시작하는 런은 정의 이름(레이어 파일의 stem)만 받고, 절대 경로·상대
  경로·경로 구분자가 든 이름·`.yaml` 접미사는 거절한다(`layers.find`, 프런트엔드
  `_definition_name`). 경로로 읽는 유일한 경우는 위의 생성 파일을 시작하는 것이며,
  생성 파일 안의 `include`도 레이어에서 이름으로 찾는다. 포함하는 파일의 디렉터리
  (형제 파일)는 레이어가 아니므로 탐색하지 않는다.
- `include`는 대상 파일의 `kind`와 관계없이 그 파일의 `fragments`·`rules`·
  `procedures`를 가져온다. 그래서 `improv-worker-v2`는 회차의 구간을
  `procedures`로 정의하고 `body`에서 호출하는 형태로 작성한다
  (작성 가이드: `docs/cflow-v2-guide.md`).
- v1의 탐색(`state._candidates`, `bundled_workflows`)과 저장소 도구
  (`tools/sync_project_layer.py`, `tools/check_tmp_paths.py`)는 디렉터리를
  재귀하지 않으므로 v2 파일은 v1 경로에 들어가지 않는다.
- 모든 v2 파일의 첫 키는 `cflow: 2`다. v2 로더는 이 키가 없는 파일을 거절한다.
  v1 파서는 모르는 최상위 키를 거절하지 않으므로(`model.parse_doc`), 형식 키와
  디렉터리 분리를 함께 쓴다.
- 이름 충돌: 병행 기간 동안 v2 정의는 v1과 다른 이름을 쓴다(`improv-worker-v2`).
  목록 API는 두 버전을 한 목록에 싣고 `version` 필드로 구분한다.

## 2. 표면 문법

### 2.1 최상위 키

| 키 | 의미 |
|---|---|
| `cflow` | 형식 버전. 값은 `2` |
| `name`, `description` | 정의 이름과 설명 |
| `kind` | `workflow`(기본), `procedure`(다른 정의가 `call`로 부르는 정의), `library`(`include`로만 쓰는 정의, 2.10) |
| `default_role`, `filter_roles`, `default_child_cflow`, `priority` | v1과 같은 의미 |
| `params` | 입력 선언. `{name: {type, required, default}}` |
| `returns` | 결과 선언. `{outcome: {field: type}}` |
| `data` | 런 데이터 모델의 초기값 |
| `include` | 다른 v2 파일의 `fragments`·`rules`·`procedures`를 가져온다 |
| `fragments` | 이름 붙은 산문 조각 |
| `rules` | 전역 규칙(불변식의 산문 표현과 근거) |
| `procedures` | 이 파일 안에서 정의하는 프로시저 |
| `nodes` | 이름 붙은 작업(task) 정의 |
| `body` | 조합자 트리. 런의 시작점 |
| `spec` | 명세(8절) |
| `max_visits` | 한 노드에 들어갈 수 있는 횟수의 상한. 정수 0 이상, 기본 200. IR의 `meta.max_visits`. 반복 안의 노드는 가장 가까운 반복의 현재 회차 안에서 센 횟수로, 반복 밖의 노드는 런 전체에서 센 횟수로 판정한다(4.2, claunch-1ltj1). 넘으면 그 인스턴스가 `waiting_approval`(reason `visit_limit`)로 멈추고 사람이 `extend --visits`(웹 UI의 「Allow one more visit」, `POST /api/cflow2/extend` 본문 `visits: true`)로 답한다. `0`은 상한 없음이다(세션 수명의 side 런처럼 회차 경계가 없는 정의). 반복의 `max`는 그대로 필요하고, `force_target` 노드가 있는 정의에만 검사 경고 `unbounded-visits`가 붙는다 |
| `inputs` | 시작 입력 선언(2.6). IR의 `meta.inputs` |
| `collections`, `collection_types` | 컬렉션 선언과 재사용할 선언(2.7). IR의 `meta.collections` |
| `question_types` | 질문 형식 선언(2.10). IR의 `meta.question_types` |
| `sides` | side 런 선언 `{<이름>: <정의 이름>}`(2.9). IR의 `meta.sides` |
| `gates` | 런 수준 gate의 위임 선언 `{move\|report: {from, timeout, delegate}}`(2.11). IR의 `meta.gates` |
| `recur` | `true` 또는 `{auto: true}`. 끝난 회차 뒤에 다음 회차를 요청한다(아래 「recur」). IR의 `meta.recur`(`{auto: bool}`) |
| `requires` | `ro` 또는 `rw`. 이 정의가 드라이버 세션에 요구하는 권한을 작업의 `effects` 계산 대신 선언한다(아래 「필요 권한」). IR의 `meta.requires` |
| `to_parent` | 자식 런이 부모 세션에 보내는 신호의 특수화(아래 「부모-자식 신호」, claunch-0d6c2). IR의 `Chart.to_parent` |
| `from_children` | 부모 런이 자식 세션에게서 받는 신호와 전달 위치(아래 「부모-자식 신호」, claunch-0d6c2). IR의 `Chart.from_children` |

#### 부모-자식 신호 (`to_parent` / `from_children`, claunch-0d6c2)

부모-자식 세션의 신호는 데몬의 한 기본 구현(`daemon/session_state.py`)이 판정하고 알린다.
cflow2 시계는 알림을 직접 보내지 않고 자식 런이 선 대기(`on: run:<대기>`)와 그 경과를
상태 요약에 넘긴다. 워크플로는 이 최상위 키로 그 기본 동작을 특수화한다. 선언이 없으면
기본값을 따른다.

```yaml
to_parent:                     # 자식 런 — 부모에게 보냄
  signals: [stalled, error, gone, restarted, result-ready, window-reclaimed]
  stalled:
    after: 1200                # 초. 생략하면 설정 session_stall_after (900)
    measure: run-wait          # run-wait | session-quiet
    deepest-call: true         # call 중이면 가장 안쪽 callee 슬롯에서 잰다
    ignore-screen-only: true   # 런 대기가 있으면 터미널만 조용한 것은 무시
    suppress:
      labels: [decision-wait, hold]   # 이 라벨이 붙은 이슈면 stalled 억제
      nodes: [await-scope, report]    # 이 노드의 대기면 stalled 억제
      on-waits: [assign]              # 이 이름의 대기면 stalled 억제
from_children:                 # 부모 런 — 자식에게서 받음
  signals: [stalled, error, gone, restarted, result-ready, window-reclaimed]
  deliver: task                # terminal(기본) | task
  task: woke                   # deliver: task 일 때 사건을 받는 작업
  group-restarts: true         # 데몬 재시작의 자식 여럿을 부모당 한 건으로 묶는다
```

- 기본값: `to_parent.signals` = `[error, gone, stalled, restarted]`,
  `from_children.signals` = `[stalled, error, gone, restarted]`, `deliver: terminal`.
  job·window 대기는 기본 구현이 늘 제외한다.
- 쌍 판정: 자식의 `to_parent` 와 부모의 `from_children` 양쪽이 그 신호를 이름해야
  보낸다. 한쪽만 선언했으면 선언하지 않은 쪽은 기본값이다.
- `deliver: task`: 데몬이 부모 런에 저널 `children_signal`(`child`, `signal`, `on`,
  `issue`, `task`, `line`)을 남기고 `runtime.report` 로 지정 작업을 결과
  `{event: "<한 줄>"}` 로 끝낸다(묶음이면 줄바꿈으로 이은 줄들). 한 줄은
  `signal: <종류> · issue: <범위> · child: <세션> · on: run:<대기>` 이다. 지정 작업이
  열려 있지 않거나 보고가 거절되면 터미널 블록(`# claunch: child-<종류>`)으로 폴백한다.
- 계층: include 로 가져온 파일과 `kind: library` 는 선언할 수 없다(컴파일 오류). 레이어
  (프로젝트 `.claunch/workflows/v2/` > 전역 > 패키지)는 같은 이름 파일을 통째로 고르고,
  생성 파일(`.cflow2/generated/*.yaml`)의 선언이 그 런의 선언이다. `call` 로 연 런에
  선언이 없으면 세션 main 런의 `to_parent` 를 상속한다. `procedure` 는 자기 선언을
  가질 수 있다.
- 끄기: 데몬 설정 `notify_parent`(기본 true)와 spawn 의 `notify_parent: off`
  (`SessionDef.notify_parent`). 옛 `cflow2_child_stall`·`cflow2_child_stall_after`
  키는 읽지 않으며 데몬 기동 때 경고를 남긴다.
- 갱신: 실행 중인 런의 스냅샷은 `runtime.update_definition`(`flow_update`/API
  `POST /api/cflow2/definition-update`)이 레이어에서 다시 컴파일한 차트로 바꾸고,
  `to_parent`/`from_children` 도 그 차트에서 읽힌다(파일 mtime 캐시).
- `window-reclaimed` 를 보낸 뒤에는 같은 대기의 stalled 시계를 처음부터 다시 잰다.
- `milestone-worker-v2`·`milestone-scope-v2` 는 `to_parent` 를(1200초, decision-wait·hold·
  awaiting-integrate 라벨, worker main 의 배정 대기·범위 런·완료 보고/병합 대기 노드 억제 —
  scope(call 노드) 억제는 call 을 열기 전·닫은 뒤 main 슬롯이 서 있는 틈만 덮고 callee
  대기는 callee 런의 판정; scope-v2 는 노드 억제 없음 — build 는 구현·시험 노드이며
  publish 뒤 integrate 대기 중인 워커도 여기 서므로 `awaiting-integrate` 라벨로 억제한다.
  그 라벨은 워커의 `claunch milestone publish`(scope/<id> 브랜치)가 붙이고 `integrate` 가
  결과(merged/failed/held/deferred·반려)와 함께 떼며, 이미 떠 있는 후보 범위에는
  `claunch milestone awaiting-integrate --spec <이름>` 이 붙인다),
  `milestone-scheduler-v2` 는 `from_children`(`deliver: task`, `task: woke`,
  `group-restarts: true`)을 선언한다.

#### recur

상주 서비스 루프(v1 `recur`, 예: `improv-leader`)를 그래프 안의 반복 없이 쓰는
방법이다. 회차 하나는 끝까지 가고, 다음 회차는 런의 수명 규칙이 연다.

- 대상: `kind: workflow`만. `procedure`의 `recur`는 컴파일 오류다. 중첩 위임 런은
  요청을 남기지 않는다.
- 요청: 런이 결과 `ok`로 끝나면(acceptance 검사 통과 뒤) `state.json`에
  `next_round: {by: recur, auto, round, requested, not_before}`를 남기고 저널에
  `round_requested`를 쓴다. `failed`·`aborted`로 끝난 회차는 요청을 남기지
  않는다. 루프는 사람이 원인을 봐야 하는 자리에서 멈춘다. 차트의 `returns`가
  선언한 다른 결과로 끝난 회차(`done`)도 요청을 남기지 않는다. 정의가 루프를
  스스로 끝내는 방법이 이것이다(예: `improv-leader-v2`의 교대 종료는
  `return: wound_down`).
- 최소 간격: `recur: {auto: true, min_gap: S}`(초, 기본 60, 0 이상). 요청에
  `not_before`(회차가 끝난 시각 + `min_gap`)가 실리고, clock은 그 시각이 지나기
  전에는 다음 회차를 시작하지 않는다. 회차 본문이 곧바로 끝나는 정의(대기 없는
  본문)가 clock 틱마다 회차를 여는 것을 막는다. `recur: true`도 같은 값을 싣지만
  시작은 드라이버가 한다.
- 회차 번호: 슬롯의 상태 `round`. 새 런은 이전 런(같은 슬롯, 같은 정의 이름)에
  `next_round`가 있으면 그 번호 + 1, 없으면 1이다. `flow_status`가 `round`를 싣는다.
- 세션 누적 런 번호 `session_run` (claunch-m2fcu): 같은 슬롯에서 워크플로 종류와
  무관하게 센 런의 순번이다. 런이 시작할 때 보관된 런 수 + 1을 상태 `session_run`에
  저장하고(중첩 호출 런은 제외), `flow_status`가 첫 키로, `rail_entry`가 필드로
  싣는다. `claunch cflow2 status`는 첫 줄을 `run #N <워크플로> [...]`로, 대시보드
  레일·차트·허브 라벨은 `run #N · <워크플로> · ...`로 시작한다. 키가 없는 옛 런은
  같은 계산으로 읽는다. `round`·`round_now` 계산은 바꾸지 않는다.
- 표시용 회차 `round_now` (claunch-oxmso, claunch-oxmso.1): `recur`하지 않고 같은
  런 안의 루프로 회차를 도는 정의(`improv-worker-v2`·`perf-monitor-v2`의 `rounds`)는
  `round`가 1에 머물므로, `flow_status`·`rail_entry`·`run_detail`이 표시용 값
  `round_now`를 따로 싣는다. `recur` 정의에서는 `round`와 같다. 그 밖에는 런이
  보유한 회차 수 `state.round_seq`이다(claunch-t9m6j.1): `rounds: true`로 선언한
  루프가 반복을 시작할 때마다, 그리고 그 루프의 새 인스턴스가 강제 이동으로 열릴
  때마다 1 증가하며 줄지 않는다. 그래서 루프를 벗어난 강제 이동 뒤의 재진입,
  `flow_extend`의 횟수 초기화, 루프가 끝난 뒤의 마감 단계(`settle`)에서도 번호가
  1로 돌아가지 않는다 — plan 저장소가 (run, round)로 봉인한 회차를 다시 가리키지
  않는다. `round_seq`가 없는 기존 런은 종전대로 살아 있는 `rounds` 루프 인스턴스
  가운데 가장 바깥 것의 `frame.iter - frame.base`를 읽고, 다음 반복에서 그 값을
  이어받는다. 회차를 한 번도 시작하지 않은 런과 끝난 런(`done`·`aborted`)에는
  실리지 않는다 — 화면은 그때 `round`로 떨어진다. 어떤 루프가 회차인지는 정의가 밝히고,
  엔진은 「가장 바깥 루프」처럼 모양으로 추측하지 않는다: `operator-v2`의 `service`
  같은 감시 루프(`claunch operators watch` 폴링)는 회차가 아니므로 선언하지 않으며,
  그 런의 표시는 `round`(1)에 머문다. `round`의 의미는 바뀌지 않는다 — 런 이력과
  공용 API는 계속 `round`를 읽는다.
- `recur: true`: 드라이버가 다음 회차를 시작한다(`flow_start`). 끝난 런의
  `flow_status`가 `next_round`와 그 안내를 싣는다.
- `recur: {auto: true}`: 데몬의 cflow2 clock이 끝난 슬롯에서 `next_round.auto`를
  보면 `runtime.start_next_round`로 다음 회차를 시작하고(저널 `round_auto_started`),
  드라이버 세션에 「next round started」 블록을 보낸다. 정의는 이름(없으면 기록된
  생성 파일 경로)으로 다시 읽으므로 고친 정의는 회차 경계에서 적용된다. 읽지
  못하면 이전 회차의 `chart.json`을 쓴다. 이전 회차의 `params`, 시작 입력
  (`data.inputs`, 다시 읽은 정의일 때), 드라이버, capability를 그대로 넘긴다.
  컬렉션은 `lifecycle.inherit` 규칙대로 넘어간다(2.7). 요청은 한 번만 쓰인다:
  시작이 끝난 런을 보관하므로 다음 틱은 아무것도 시작하지 않는다. 그사이 다른
  시작이 슬롯을 차지했거나 요청이 취소됐으면 시작하지 않는다 — `start`가 슬롯
  잠금 안에서 그 런과 `next_round.auto`를 다시 확인한다(`next_round_of`). 정의를
  다시 읽는 사이에 들어온 `recur --cancel`이 이긴다.
- 멈춤: 사람이 `claunch cflow2 recur --cancel [--reason R]`로 끝난 런의 요청을
  지운다(`round_cancelled`). 드라이버 세션 안에서는 거절된다(사람의 명령, 2.2
  「사람의 명령」). 회차가 진행 중일 때는 그 회차가 끝난 뒤에 취소한다.

### 2.2 작업(task)

`nodes:` 아래의 항목 하나가 작업 하나다. 작업은 에이전트가 수행하는 단위다.

```yaml
nodes:
  work:
    title: 작업 실행
    prompt: |
      피처 브랜치에서 목표를 구현한다.
      ${frag:no-premature-rebase}
    done_when: 범위의 구현이 커밋으로 존재한다
    verify: "uv run --no-sync pytest -q tests/test_x.py"
    executor: inline                  # 또는 선호 순서 목록 [session, subagent, inline]
    session_workflow: oneshot-job-v2  # session 자식이 받아 뜨는 v2 런(7절), executor에 session이 있을 때만
    session_inputs: {mode: "$params.mode"}  # 그 런의 시작 입력(7절), session_workflow가 있을 때만
    needs: [tools.restrict]           # 실행 주체에 추가로 요구하는 capability
    returns:
      ok:   {files: list, summary: str}
      fail: {reason: str}
    effects: [fs.write, git.commit]
    budget: {seconds: 1800}
    rules: [no-master-merge]
    ask: {prompt: 진행할까요?, from: [{role: leader}], otherwise: human}
```

- `prompt`는 템플릿이다. `${frag:NAME}`과 `${pack:팩#절}`(2.5.1)은 컴파일 시점에
  전개한다. `${NAME.path}`
  형태의 값 참조는 렌더 시점에 런 데이터로 채운다. text id는 전개 후의 템플릿에서
  계산하므로 값 참조가 text id를 바꾸지 않는다.
- `returns`가 없으면 결과는 `{outcome: ok}` 하나다.
- `returns` 필드 형식 `commit`(`commit?`)은 커밋 해시다(claunch-ega6b). 검사는
  `str`과 같고, 작업 보고(`flow_report`, 보고 이동 요청)에서 엔진이 값을 런
  체크아웃(`data.workspace_move.worktree`가 있으면 그 워크트리)에서
  `git rev-parse --verify <값>^{commit}`으로 풀어 40자 전체 해시를 기록한다.
  16진수 4자 이상이 아니거나, 그 체크아웃에 없거나, 여러 커밋에 해당하면 보고를
  거절하고 필드 이름과 이유를 돌려준다. 런 디렉터리가 git 체크아웃이 아니면 판정할
  수 없으므로 값을 그대로 둔다. 정본 워크플로는 착지 기록으로 흐르는 tip(pr-open,
  landing-reissue-mark, rebase, integration-request, landed)을 이 형식으로 선언한다
  — 줄여 쓴 tip이 `data.landing.tip`에 그대로 남아 landed-check가 판정 불가를 낸
  사고가 그 근거다.
- `sims: deny`(선택, 값은 `deny` 하나): 이 작업이 활성인 동안 드라이버 세션의
  `sim_start`·`sim_round`를 sim API가 거절한다(claunch-efnbt.9). 컴파일러는 IR 작업
  노드의 `props["sims"]`에 싣고, 판정은 `sim/run_gate.py`가 한다. 같은 표시가 있는
  작업이 `calls`에 시뮬레이션 절차(`sim-run`)를 선언하면 검사기가
  `sims-deny-call` 오류로 거절한다. 정본 워크플로는 목표 수립 단계에 이 표시를
  붙인다. v1 단계도 같은 키를 받는다(`cflow/model.py`의 `Step.sims`).
- `requires: ro|rw`(선택): 이 작업이 드라이버에 요구하는 권한을 `effects` 계산 대신
  선언한다. IR 작업 노드의 `props["requires"]`. 다른 값은 컴파일 오류다.

#### 필요 권한 (claunch-fnu6g)

런을 시작할 때 `runtime.start`가 정의의 필요 권한(`ir.required_access`)을 계산한다.
작업의 `effects` 가운데 `ir.TREE_WRITE_EFFECTS`(`fs.write`, `git.commit`,
`git.branch`, `git.rebase`, `git.merge`, `git.push`)가 하나라도 있으면 `rw`다.
`fs.write:<scope>`는 scope가 `ir.TREE_OUTSIDE_SCOPES`(`reports`, `scratch`)이면
작업 트리 밖 쓰기로 보고 세지 않는다. `git.worktree`(워크트리 생성)는 쓰기 효과가
아니다. 작업의 `requires`가 그 작업의 계산을, 최상위 `requires`가 정의 전체의 계산을
대신한다.

필요 권한이 `rw`이고 드라이버 세션의 권한이 `ro`이면 시작이 `FlowError`로 거절된다
(`cflow2/access_gate.py`). 거절 문구는 세션의 현재 권한과 그 이유, 쓰기를 요구한
작업과 effect, 권한을 바꾸는 방법(대시보드 세션 상세 패널의 ro/rw 버튼)을 적는다.
세션 권한의 규칙은 `daemon/tree_access.py`가 정한다: 사람이 정한 값이 우선이고,
기본값은 quick-fork·메시 역할 reviewer·pm이면 `ro`, 위치 기록이 있으면 `rw`, 없으면
`ro`다. 권한은 대시보드 로그인(쿠키)만 바꿀 수 있고 세션 토큰의 요청은 403이다
(`POST /api/sessions/<name>/access`).

판정하는 세션은 데몬이 확인한 세션이다. 데몬 안의 MCP 호출은 envelope의 세션,
stdio MCP·CLI는 `CLAUNCH_SESSION`이 같은 환경의 세션 토큰(`CLAUNCH_MCP_TOKEN`)과
맞을 때의 그 세션이다. 맞지 않으면 신원 미확인으로 거절한다. 데몬 토큰 파일을 읽어
다른 세션의 토큰을 계산하는 경우는 막지 못한다. 데몬이 답하지 않거나(데몬 없음, 이
변경 전 데몬) 이 데몬 프로세스가 기동 backfill을 아직 돌리지 않았으면 거절하지 않고
시작 응답의 `access_check`에 경고만 싣는다.

#### 노드 진입 검사와 종료 대조 (claunch-fnu6g D)

작업 트리를 쓰는 작업(위의 `TREE_WRITE_EFFECTS`)과 `git.worktree` 작업에는
`cflow2/tree_guard.py`의 검사가 붙는다.

진입: 런의 cwd가 linked worktree이면 그 트리의 기록(`daemon/tree_access.py`가 쓰는
`trees.json`)을 읽어 드라이버가 owner이거나 co-writer grant를 가진 세션인지 본다.
아니면 작업을 시작하지 않고 `fail` outcome의 reason에 그 사실을 적는다. 문구에는
owner의 이름과 그 거절 사유를 바꾸는 길을 적고 재시도를 안내하지 않는다: 세션이
ro면 상세 패널의 ro/rw 토글(`tree_access.CHANGE_HOW`), 소유 거절이면 상세 패널
권한 절의 take over·co-writer 지정(`tree_access.TREE_CHANGE_HOW`, `POST
/api/trees/action`, 대시보드 로그인만)이다 — ro/rw 토글은 소유 기록을 바꾸지
않는다(claunch-bxqxw). 위반 기록에는 사유 종류(`reason`: `read-only`·`not-owner`·
`co-writer`), `tree`, `owner`가 함께 남고, 데몬의 cflow2 clock이 소유 거절마다
사람이 승인하는 워크트리 권한 요청(`daemon/tree_requests.py`)을 만든다. 승인되면
기록이 바뀌고 세션에 다시 실행하라는 알림이 가며, 거절된 노드는 그대로 실패로
남는다(docs/session-tree-permissions.md). main checkout은 owner가 없으므로
이 소유 검사에서 빠지고(D9) 세션 ro/rw 검사만 적용한다. 기록이 없는 linked
worktree도 거절하지 않는다. 거절은 이 데몬 인스턴스가 backfill
(`tree_access.STATE.enforced`)을 끝낸 뒤에만 서고, 권한 값은 런 시작 검사와 같은
문(`cflow2/access_gate.lookup`)에서 읽는다.

co-writer는 `git.commit`·`git.branch` 효과를 선언한 작업에 진입할 수 없다(D6).
owner는 둘 다 쓸 수 있다.

종료: 진입 때 HEAD 커밋, 체크아웃된 브랜치 이름, index 트리(`git write-tree`)를
찍고 작업이 끝날 때 같은 값을 대조한다(D4). 그 작업의 effects가 허용하지 않는
변화만 위반이다 — `git.commit`은 HEAD·index, `git.branch`는 HEAD·브랜치 이름,
`git.rebase`·`git.merge`는 HEAD·index를 허용한다. 위반은 작업의 outcome을 바꾸지
않고 두 곳에 같은 문구로 남는다: 드라이버의 그 호출을 `FlowError`로 끝내는
`Run.deferred_error`, 그리고 런 상태 `tree_violations`를 읽어 만드는 대시보드
카드(`daemon/cflow2_clock.py`). 미커밋 작업 트리 변경은 대조에 쓰지 않는다
(D4′: co-writer가 있으면 누구 것인지 구분할 수 없다). `git.worktree` 작업은 진입
검사가 면제되고, 원래 트리의 세 값이 그대로여야 한다(C).

#### 시작의 차트 스냅샷과 이벤트 루프 (claunch-5jwx2, claunch-lrt95.6)

`runtime.start`는 슬롯 락을 잡은 채 런의 `chart.json` 스냅샷을 먼저 쓰고 그다음
상태를 만들고 저장한다(한 트랜잭션, `_start_txn`). 스냅샷(`RunStore.write_chart` — IR
직렬화와 fsync가 붙은 원자 교체)과 저장(SQLite 커밋과 체크포인트 원자 교체)은 디스크가
밀리면 초 단위가 된다. 세션 생성 경로(`daemon/onboard`)는 데몬의 이벤트 루프에서 시작을
부르므로, `daemon/cflow2_web.start_run_async`가 시작 전체를 시작 전용 실행기
(`daemon/pools.cflow2_start`, 워커 2개)에서 실행한다. 같은 scope의 두 번째 시작·보고는 슬롯
flock에서 자기 스레드로 기다리고, 락 없이 읽는 쪽은 원자 교체된 파일만 본다(이전 런 또는
런 없음). background 풀은 클록의 scan이 함께 쓰므로 워커가 모두 scan에 있으면 시작이 그중
하나가 끝날 때까지 기다렸다(합성 측정 2.8 s, scan 한 건 최대 118 s). interactive 풀은 같은
데몬의 17분 창에서 큐 대기 합이 547 s였다. 이 실행기는 `/api/daemon/executor`의
`cflow2-start` 풀로 계측된다.
`daemon/api._cflow2_start`는 같은 시작을 `asyncio.to_thread`로 부른다. 그 밖의 호출자(CLI,
stdio MCP, 데몬의 착지·재기동 클록 스레드)는 동기 `start`를 자기 스레드에서 부른다.

#### verify

- 표기: 명령 문자열, argv 목록, 또는 `{run, timeout}`(`run` 대신 v1 키 `command`도
  받는다). 컴파일러는 `{run, timeout}`으로 정규화해 IR에 싣는다. `timeout`을
  생략하면 런타임이 v1 기본값 900초를 쓴다.
- 값 참조: 아래 「명령 안의 값 참조」를 따른다. 명령 문자열과 argv 항목 안의
  `${...}`는 컴파일 오류이고, 엔진은 명령을 렌더하지 않는다. 값은 환경 변수로만
  전달된다(아래 「실행 위치와 환경」). 런타임은 다른 경로로 만들어진 차트(컴파일을
  거치지 않은 IR)에 대해 시작 시점에 한 번 더 검사한다. 그 검사에서 문자열 명령의
  `${params.NAME}`·`${data.NAME}`은 환경 변수 참조 `"${CFLOW_IN_NAME}"`·
  `"${CFLOW_DATA_NAME}"`로 바뀌고(큰따옴표 안에서는 따옴표 없이), 그 밖의 참조,
  작은따옴표 안의 참조, argv 항목 안의 참조는 시작 오류다. 이 런타임 검사는
  `${HOME}`처럼 런 값 이름이 아닌 참조를 셸의 전개로 보고 그대로 둔다(컴파일러는
  이 형태도 거절하므로 정의 파일에서는 `$HOME`으로 쓴다).
- 실행 시점: 작업이 `ok`로 보고될 때. 다른 결과(`fail` 등)는 verify를 거치지 않는다.
- 실행 위치와 환경: 런의 cwd. 프로세스 환경에 `CFLOW2_RUN`, `CFLOW2_NODE`,
  `CFLOW2_INSTANCE`, `CFLOW2_SCOPE`, param마다 `CFLOW_IN_<NAME>`(시작 입력 위에 런의 params,
  그 위에 작업이 속한 프로시저의 params를 덮은 값), 최상위 `data`마다
  `CFLOW_DATA_<NAME>`을 더한다. 스칼라는 텍스트로, 스칼라가 아닌 값(`bind`로
  묶인 결과 등)은 JSON 텍스트로 싣는다. JSON이 64KB를 넘는 값은 빠진다(wait·
  모니터의 probe와 같은 규칙, `runtime.verify_env`). 예: improv-leader-v2의
  checkpoint-check verify는 integrate가 묶은 `data.merged`를
  `CFLOW_DATA_MERGED`로 읽어 머지한 저장소의 검증 작업 기록을 판정한다
  (claunch-6xg, claunch-61xvf). `CLAUNCH_SESSION`은 프로세스의 값 대신 런의 driver(없으면 scope가 가리키는
  세션, 관리되지 않는 런이면 빈 값)로 덮어 싣는다 — probe와 같은 규칙이다.
  데몬이 verify를 실행하는 경로(사람의 report, 이동 요청 처리, 위임 결과 제출)에서
  데몬 프로세스의 값은 어느 세션도 아니므로, `tools/`의 게이트가 「내 체크아웃」
  「내 보고서」를 찾지 못했다(claunch-2yiij.2).
- 실행 셸: 문자열 명령은 POSIX 셸에서 돈다(`runtime.shell_command`). POSIX에서는
  `shell=True`가 그 셸이고, Windows에서는 PATH에 있는 `bash`로 `bash -c <명령>`을
  돌린다 — `shell=True`는 cmd.exe를 골라 `"$CFLOW_IN_KEY"`를 전개하지 않으므로,
  같은 verify가 bash에서는 통과하고 cmd.exe에서는 인용부호가 붙은 채 프로그램에
  닿는다(claunch-2kz0r). POSIX 셸이 없는 Windows에서는 종전대로 cmd.exe로 돌아간다.
  argv 명령(argv 목록)은 셸 없이 그대로 실행한다. `CLAUNCH_CFLOW_SHELL`로 덮어쓴다:
  `cmd`·`cmd.exe`·`default`·`platform`은 플랫폼 셸, 그 밖의 값은 그 셸의 경로다.
  wait·모니터의 probe도 같은 규칙이다(`daemon/cflow2_clock.run_probe`).
- 비동기 실행: `flow_report`는 작업을 `verifying` 상태로 두고(저널
  `verify_started`) 바로 돌아온다. 응답에 `verifying`이 실린다. 명령은 MCP 서버
  프로세스의 백그라운드 스레드에서 런 잠금 밖으로 실행된다. 끝나면 잠금을 잡고, 같은
  인스턴스가 아직 같은 verify를 기다릴 때만 결과를 적용한다. 그사이 인스턴스가
  사라졌으면 아무것도 적용하지 않는다. `flow_status`의 `verifying`이 진행 중인
  verify를 보여 준다.
- 종료 코드 0: `verify_passed`와 `reported`를 남기고 보고를 적용한다. 0이 아니거나
  시간 초과(코드 124): `verify_failed`(출력의 마지막 40줄 포함)를 남기고 작업을 다시
  활성 상태로 둔다. `flow_status`의 그 작업에 `last_verify`(종료 코드, 사유, 출력 끝)가
  실린다.
- 프로세스 처리: 명령은 자기 프로세스 그룹에서 실행되고, 출력은 파이프 대신 임시
  파일로 받는다. 종료 후(시간 초과 포함) 그룹 전체를 종료한다. 명령이 남긴 자손
  프로세스가 출력을 붙잡아 결과 수집이 멈추는 일이 없다.
- 유실: verify를 실행하던 프로세스가 사라져 `timeout + 120`초가 지나도 결과가 없으면
  다음 시간 틱이 `verify_failed`(`lost`)를 남기고 작업을 다시 활성 상태로 둔다.
- halt 중에 통과한 verify는 결과를 보관했다가 halt가 해제될 때 적용한다.
- 위임 결과: 평탄한 위임(아래 7절)의 `ok` 결과는 하위 트리에서 `verify`를 선언한
  작업마다 그 명령을 순서대로 실행해 모두 통과해야 받아들인다(같은 비동기 방식,
  위임 레코드 상태 `verifying`). 실패는 잘못된 결과 1회로 센다(첫 번째는 재실행
  요청, 두 번째는 노드 `fail`). 중첩 위임 런의 작업은 그 런 안에서 보고되므로 보고
  시점에 각자 verify를 거친다.

#### restart

작업에 프로젝트 고유의 재기동 명령을 붙인다. 실행은 데몬이 하고 에이전트는 하지
않는다(AGENTS.md 「데몬 재기동·정지는 사용자의 명령이다」). v1 스텝의 `restart:`와
같은 형태다.

```yaml
nodes:
  reflect:
    prompt: …
    restart:
      windows: 'powershell -NoProfile -ExecutionPolicy Bypass -File tools/restart_live.ps1'
      linux: 'bash tools/restart_live.sh'
      timeout: 900          # 기본 120, 상한 900
```

- 표기: `windows`, `linux` 중 하나 이상(명령 문자열), `timeout`(초, 0 초과 900
  이하). 명령은 적힌 그대로 셸에서 실행하며 `${...}`는 컴파일 오류다(「명령 안의 값
  참조」).
- 허용 목록: 명령은 `tools/restart_live.sh` 또는 `tools/restart_live.ps1`을
  실행하는 형태만 받는다(`ir.RESTART_SCRIPTS`, `ir.restart_refusal`). 형태는
  `[<인터프리터> [플래그 [값]]...] <스크립트> [인자]`이고, 인터프리터는
  `bash`·`sh`(플래그 없음), `pwsh`·`powershell`(`-NoProfile`, `-NonInteractive`,
  `-NoLogo`, `-ExecutionPolicy <값>`, `-File`)이다. 셸 연산자(`; & | \` $ < > ( )`)가
  있으면 거절한다. 컴파일(그래서 `flow_start`)이 그 밖의 명령을 오류로 거절한다.
  데몬은 이 명령을 자기 권한으로 실행하므로, 에이전트가 쓴 정의(프로젝트 레이어,
  `.cflow2/generated/`)가 `claunch daemon stop` 같은 명령을 데몬에게 실행시키는 경로를
  막는다. 허용 목록 이전에 컴파일된 차트 스냅샷에 그 밖의 명령이 있으면 clock은
  실행하지 않고 기록을 `failed`(출력 `refused: …`, 저널 `restart_refused`)로 남긴다.
- 실행 시점: 작업 인스턴스가 활성(`await: task`, ask가 있으면 승인 뒤)이 되면 데몬의
  cflow2 clock이 다음 틱에 한 번 가져간다(`runtime.claim_restarts`). 인스턴스
  하나가 방문 하나이므로 반복으로 다시 들어온 작업은 다시 실행한다. halt 중인 런과
  중첩 위임 런의 작업은 가져가지 않는다.
- 플랫폼: 호스트의 `platform.system()`이 `Windows`(win*)면 `windows`,
  `Linux`면 `linux`. 해당 명령이 없으면 기록 `unsupported`(`restart_unsupported`).
- 실행: clock은 기록을 `running`(데몬 boot id, token 포함)으로 저장하고
  (`restart_requested`) 패스가 끝난 뒤 별도 작업에서 v1
  `RestartClock._execute`로 명령을 실행한다: 런의 cwd, 출력은 임시 파일,
  `timeout` 초과 시 종료 코드 없음. 환경의 `CLAUNCH_SESSION`은 런의 드라이버
  세션이다. 그래서 명령 안의 `claunch daemon restart`는 웹 UI의 승인 게이트로
  올라간다(`daemon/restart_gate.py`).
- 결과: `runtime.complete_restart`가 종료 코드 0이면 `succeeded`, 아니면
  `failed`로 기록하고 출력의 끝 4000자를 남긴다(`restart_completed`). 그사이
  인스턴스가 사라졌거나 token이 다르면 아무것도 쓰지 않는다. 실행기 자체가
  예외를 내면(임시 파일·프로세스 생성 실패 등) 종료 코드 없음과 예외 문구로
  `failed`를 기록한다 — 기록이 `running`에 남아 보고가 데몬 재기동까지 막히지 않게
  한다.
- 중단: 다른 boot가 남긴 `running` 기록은 `interrupted`가 되고 다시 실행하지
  않는다(`restart_interrupted`). 명령이 데몬 자신을 재기동했을 수 있기 때문이다.
- 통지: 가져갈 때와 결과가 나올 때 드라이버 세션에 블록을 보낸다.
- 보고: 기록이 끝난 상태(`succeeded`, `failed`, `interrupted`, `unsupported`)가
  되기 전에는 그 작업의 `flow_report`를 거절한다. 데몬 clock이 꺼져 있으면 기록이
  `pending`에 머물고, 이 경우 런은 사람이 `abort`한다.
- `flow_status`의 작업 항목에 `restart`(`status`, `requested_at`, `completed_at`,
  `exit_code`, `output`, `platform`)가 실린다.
- 위임 실행 단위 안의 작업에 `restart`가 있으면 정적 검사 오류
  `delegated-restart`다.

#### ask

`ask`는 작업에 들어가기 위한 승인이며 방문마다 다시 요구된다(v1과 같은 의미).
`from`·`otherwise`·`timeout`은 v1 파서(`cflow.model._parse_delegate`)로 검증하므로
후보 표기(`role`, `scope`, `connect`)와 오류 문구가 v1과 같다.

```yaml
ask:
  prompt: 진행할까요?
  from: [{role: reviewer, scope: sibling}, {role: leader, scope: ancestor}]
  otherwise: human        # human(기본) | self | self:<option>(options가 있을 때)
  timeout: 900            # 그룹마다의 응답 기한(초). 없으면 기한 없음
  on_decline: declined    # 거절 시 작업의 결과 이름(기본 declined)
  on_unroutable: unrouted # 선택. 명단을 읽지 못해 아무도 찾지 못했을 때의 결과 이름
  urgent: true            # 선택. 사람의 응답을 바로 기다리는 승인(기본 false)
  notify_after: 300       # 선택. 응답자가 쥔 동안 알림 채널에 올리기 전 대기(초)
  criteria: [deferrable]  # 선택. 이 질문의 알림이 갖는 기준 키워드(기본 없음)
  remind_before: 300      # 선택. 남은 시간이 300초 미만이면 미응답 응답자에게 재촉 1회
  extend: {max: 2, seconds: 600}  # 선택. 응답자의 기한 연장 요청 한도
  invite: "${data.review_thread.thread_id}"  # 선택. 라우팅된 응답자를 손님으로 세울 쓰레드
  # options: {pass: {outcome: ok, description: …}, changes: {description: …}}
```

- 형태 두 가지:

  | 형태 | 답 | 결과 |
  |---|---|---|
  | 승인(`options` 없음) | `approve`, `decline` | `approve`면 작업이 활성화된다. `decline`이면 작업이 `on_decline` 결과(기본 `declined`)로 끝난다 |
  | 결정(`options` 있음) | 옵션 이름 | 작업이 그 옵션의 `outcome`(기본은 옵션 이름)으로 끝난다. 값은 `{decision, reason, by, ask}` |

- 옵션의 입력 선언(claunch-9wghc): 결정 ask의 옵션과 `choose`의 옵션은
  `input: required | optional`과 `input_label: "<입력창 안내문>"`을 가질 수 있다.
  `input`은 그 옵션을 고르는 답이 함께 보내는 글(답의 `reason`)을 다음 단계가
  읽는다는 선언이다.
  - `required`: 사유가 비어 있는 답을 런이 거절한다. 사람의 답도 거절한다. 이것이
    「사람은 사유 없이 답해도 된다」(2.11)의 유일한 예외다. 이 옵션을 고르면 대시보드의
    알림 카드와 스레드 카드가 보내기 전에 입력창을 띄운다. 터미널 빠른 선택과 run
    페이지도 사유 칸을 채워야 보낸다.
  - `optional`: 글을 줄 수도 있고 비워 둘 수도 있다. 알림 카드와 터미널 빠른 선택은
    같은 입력창을 띄우되 빈 칸으로도 보낸다(claunch-wulwa). 스레드 카드와 run 페이지는
    칸이 비어도 보낸다. 웹은 차트가 선언한 값만 따른다 — `required`로 컴파일된 옛
    차트는 계속 빈 답을 막는다.
  - `input_label`은 입력창에 보이는 한 줄이다. `input` 없이 쓰면 컴파일 오류다.
  - status 페이로드(`asks[].options[]`, `choices[].options[]`, 대시보드 rail,
    `thread_ask gate=`의 옵션)는 선언된 키만 싣는다. 선언하지 않은 옵션은 전과 같다.

- `on_decline`의 대응: v2에는 goto가 없으므로 `on_decline`은 노드 라벨 대신 결과
  이름을 받는다. 작업 이름은 조합자 매핑이 아니어서 `on`을 붙일 수 없으므로, 거절된
  작업은 그 결과로 끝나고 감싸는 `try`의 `catch`(또는 감싸는 조합자의 `on`)가 그
  결과를 처리한다. 처리하는 곳이 없으면 비-ok 결과의 일반 규칙대로 런이 `failed`로
  끝난다(차트의 `returns`가 그 결과를 선언하면 `done`).
- 작업에 들어가면 인스턴스가 `await: approval`이 되고 ask 레코드
  (`state.json`의 `asks`, id `ask2-<hex>`)가 열린다. 드라이버는 그 작업을 보고할 수
  없다. `flow_status`의 `asks` 항목이 질문, 작업 프롬프트(`task_prompt`), 답 목록,
  현재 해소 단계(`resolution`), 다음 행동(`how`)을 싣는다.
- 해소 단계:

  | resolution | 의미 | 답하는 쪽 |
  |---|---|---|
  | `routing` | 다음 `from` 그룹을 메시 명단에 대해 해석해야 함 | 데몬 클럭 또는 드라이버의 다음 MCP 호출이 라우팅 |
  | `asked` | 응답자 세션에게 질문이 나감(`deadline`까지) | 그 응답자(`flow_answer`) |
  | `human` | 모든 그룹이 소진되고 `otherwise: human` | 사람(`claunch cflow2 approve`, 웹 UI). 런은 `waiting_approval`(reason `ask`) |
  | `self` | 모든 그룹이 소진되고 `otherwise: self` | 드라이버(`flow_approve`) |

  `otherwise: self:<option>`이면 그룹 소진 시점에 그 옵션을 응답자 없이 택한다
  (`ask_answered`의 `by`가 `unanswered`).
- `on_unroutable`(claunch-5itbf): 그룹이 소진된 이유가 「그 역할을 가진 세션이
  없음」이 아니라 「명단에서 풀을 만들 수 없음」(세션이 팀 메시 여럿에 있는데 런이
  메시를 지정하지 않음, 메시 소속 없음, 명단 미루기 한도 뒤에도 데몬 무응답)이면
  작업이 `otherwise` 대신 이 결과로 끝난다. 값은 `{reason, ask, mesh, meshes?}`이고
  (`meshes`는 소속 메시 목록), ask 레코드의 `status`는 `unroutable`이며 저널에는
  `fallback`(`route: ask -> <결과>`)만 남고 `ask_answered`는 없다. `ok`는 쓸 수 없다.
  없으면 두 경우 모두 지금처럼 `otherwise`로 간다. 예: `improv-worker-v2`의
  peer-review는 `unrouted`를 에이전트 선택 `review-unrouted`(retry / direct-pass /
  direct-changes / skip, reason 필수)로 받는다 — 리뷰 없이 지나가는 경우가
  기본값이 아니라 기록된 선택이 된다. 사람의 답은 해소 단계와 관계없이 적용되고,
  질문을 받고 있던 응답자에게는 질문이 닫혔다는 `fyi` 메시지가 간다.

#### 기한 임박 재촉과 응답자의 기한 연장 (claunch-yfgz4)

`remind_before`와 `extend`는 응답자 그룹의 기한(`timeout`)을 다룬다. 둘 다 리터럴
`timeout`이 있어야 선언할 수 있고, 선언하지 않은 ask의 동작은 바뀌지 않는다.

- `remind_before: N`(초, `0 < N < timeout`): 질문이 응답자에게 나간 뒤(resolution
  `asked`) 남은 시간이 N초 미만이 되면, 아직 답하지도 기권하지도 않은 응답자에게 메시
  `say` 메시지를 한 번 보낸다(ref kind `cflow2.ask.reminder`). 본문은 ask id, 남은 초,
  `flow_answer` 호출 형식, 연장이 남아 있으면 `flow_ask_extend` 호출 형식이다. 저널에는
  `ask_reminded {ask, to, remaining, deadline}`이 남는다. 판정은 데몬 클럭의 틱(기본
  10초 간격)에서 하며, 재촉은 런의 이동으로 세지 않으므로 드라이버를 깨우지 않는다.
  같은 기한에 두 번 보내지 않는다(`rec.reminded`). 질문이 다음 응답자로 라우팅되거나
  기한이 연장되면 그 기한에 대해 다시 한 번 보낸다.
- `extend: {max, seconds}`: 질문을 받은 응답자가 MCP `flow_ask_extend {ask_id, reason,
  seconds?}`로 기한을 늘린다. `reason`은 필수이고 저널 `ask_extended {ask, by,
  by_session, reason, seconds, deadline, count, max}`에 남는다. `seconds`를 생략하면
  `extend.seconds`이고, 지정하면 `0 < seconds ≤ extend.seconds`다. 요청 횟수는 질문이
  응답자에게 라우팅될 때마다 0에서 시작하며 `max`를 넘으면 거절된다. 한도 안의 요청은
  누구의 승인도 거치지 않고 적용된다 — 드라이버는 그 동안 턴을 끝내고 기다리는
  단계이고, 사람도 남은 시간 안에 답한다는 보장이 없으므로, 승인은 선언한 한도가
  대신한다. 호출자는 `CLAUNCH_SESSION`으로 식별되며, 질문을 받은 응답자가 아니거나
  기권했거나 런 자신의 세션이면 거절된다. 거절은 상태를 바꾸지 않는다.
- 응답자에게 가는 질문 메시지에 재촉 시점과 연장 방법이 한 줄씩 붙고,
  `flow_asks`의 항목에 `extensions_left`·`extend_seconds`가 실린다.
- 예: `improv-worker-v2`의 peer-review는 `timeout: 900`, `remind_before: 300`,
  `extend: {max: 2, seconds: 600}`이다 — 리뷰어 1인당 기한 상한은 2100초다.

#### 런 안에서 만료된 응답자의 그룹 건너뛰기 (claunch-az237.29)

같은 런에서 같은 노드의 앞선 질문이 기한을 넘겨 끝나면, 그 질문이 기다린 핸들을 그
ask 레코드의 `expired`에 남긴다. 다음 질문의 라우팅은 같은 노드의 앞선 기록에서 그
핸들을 모아(`asks.expired_in_run`), 그 핸들이 속한 `from` 그룹을 통째로 건너뛴다
(`asks.plan_route`의 `expired`).

- 기한 값은 바뀌지 않는다 — 기한을 줄이는 대신 그 그룹을 이 런에서 다시 묻지 않는다.
  사용자 결정 th-b9775b가 그룹 단위 건너뛰기만 채택했다.
- 범위는 한 런이고 한 노드다. 다음 런은 그 응답자에게 다시 묻고, 다른 노드의 질문은
  영향받지 않는다. 질문 하나 안에서 같은 그룹의 다음 멤버로 넘어가는 동작(위
  `reviewer` 그룹의 한 명씩 묻기)은 그대로이고, 이 규칙은 *다음 질문*에만 걸린다.
- 건너뛴 그룹은 `skipped`에 사유(`<핸들> ran out its deadline earlier in this run, so
  this group is not asked again in it`)와 함께 남고, 저널에는 `ask_timeout` 뒤에
  `fallback`(`route: group N -> next group`)이 남는다. 카드의 라우팅 경로도 그
  사유를 그대로 보여 준다.
- `ask_withdrawn`은 만료가 아니다 — 철회·취소·다른 곳의 답에도 나므로 아무도
  표시하지 않는다.
- 미리보기(`flow_status`의 라우팅 안내, `cflow2 responders`)는 런 상태를 읽지 않으므로
  이 건너뛰기를 반영하지 않는다.

#### 질문 시점의 쓰레드 초대 (claunch-kvh4l)

`invite`는 쓰레드 id다. 리터럴이거나 `${...}` 참조이고, 참조는 질문이 열릴 때 런의
값으로 렌더된다. 값이 null이면(쓰레드가 아직 없다) 아무도 초대하지 않는다.

- 질문이 응답자 그룹에 라우팅될 때마다(`asks.route`) 이번 라우팅이 질문한 세션을 그
  쓰레드의 손님으로 세운다(`POST /api/threads/<id>/guests`, 소유자는 런의 세션).
  기권·기한 초과로 다음 응답자에게 넘어가면 그 응답자가 그 라우팅에서 초대된다.
  이미 손님이면 `added: false`이고 바뀌는 것이 없다.
- 저널: 성공은 `ask_invited {ask, node, thread, guest, handle, added}`, 실패는
  `ask_invite_failed {..., reason}`이다. 실패해도 질문은 그대로 서 있다.
- 이 데몬이 호스트하지 않는 세션은 손님이 될 수 없다(사용자 결정 th-885c2d). 그 멤버는
  `responders.answerable`이 라우팅에서 빼므로 질문도 초대도 받지 않는다. 초대 요청이
  데몬에서 거절되면(`h_invite`의 404 등) `ask_invite_failed`가 남는다.
- 예: `improv-worker-v2`의 peer-review는 리뷰 보고 쓰레드를 `invite`로 지목한다. 리뷰어는
  질문을 받는 순간 손님이 되어 판정 전에 워커와 논의하고, 그 뒤 보드 판정 → `answer`
  순서로 답한다.

#### 응답자 위계에서 고아 제외 (claunch-u3hmg)

`from`의 `scope`는 메시 명부가 출판하는 위계로 풀린다(`cflow/responders.py`). 명부의
행은 `parent`(가장 가까운 *등록된* 조상의 핸들)와 함께 `orphan_of`를 싣는다 — 이
읽기가 실을 수 없는 부모가 기록에는 있는 경우다. 둘은 다른 사실이고, 합치면 라우팅이
틀린다.

- **왜 갈라야 하는가.** 명부의 기본 `state=current`는 failed·archived 멤버를 빼므로,
  스폰한 리드가 종료된 리뷰어는 `parent: null`로 도착한다. 그것은 오퍼레이터가 직접
  띄운 세션과 똑같은 모양이고, `sibling`·`root`의 정의(「부모가 없으면 오퍼레이터의
  root」)가 그 둘을 함께 집었다. 실측: 메시 `claunch`의 현재 멤버 279명 중 4명이 그
  모양이었고, 그중 둘(살아 있는 리뷰어)이 s7358의 리뷰 질문을 받았다(2026-11-16).
- **규칙.** `orphan_of`가 있는 멤버는 `sibling`에서도 `root`에서도 빠진다 —
  `collateral`이다. root가 안전한 이유(오퍼레이터가 띄웠으므로 어떤 런도 그것을 만들지
  못했다)는 스포너가 떠난 세션에 대해서는 서지 않는다.
- **남는 관계 하나.** 같은 잃어버린 부모의 두 고아는 서로 형제다. 그 스폰 간선은
  실제로 있었고, 부모의 부재가 그 간선을 남의 것으로 만들지 않는다.
- **값의 출처.** `daemon/mesh.py`가 멤버 행에 실을 때 세션 정의의 `parent`·`orphan_of`를
  읽는다(`_orphan_of`). 필터된 명부만 보는 독자는 나머지를 볼 수 없으므로, 두 번째
  읽기를 시키지 않고 답에 함께 싣는다. 이 필드가 없는(예전) 데몬의 명부는 지금까지대로
  읽힌다 — 모든 null 부모가 root다.

- `urgent`(claunch-x76l8.1): `true`/`false` 리터럴만 받는다(기본 `false`). 켜진 ask가
  `human` 해소 단계에 들어가면 웹 대시보드가 그 질문을 알림 채널에 올린다 — 코너
  카드(답 버튼, 클릭 시 런을 모는 세션의 터미널로 이동), 알림 기록의 「Waiting on
  you」, 종 배지의 대기 수. 다른 승인 게이트(restart·goto·reposync)와 같은 방식이고
  다른 세션 화면에서도 뜬다. 답이 어디서 나오든(카드, 터미널 위 스트립, 런 페이지,
  `claunch cflow2 approve`) 다음 폴링에서 카드가 내려가고 기록 행에 결정이 남는다.
  런 페이지·터미널 스트립의 표시는 그대로다. 출처는 `/api/cflow2/rail` 행의
  `urgent_asks`(열림·응답됨, 결정)와 `answers[]`의 `urgent`·`ask`이며,
  `flow_status`의 `asks` 항목도 `urgent`를 싣는다. 끄면 지금까지와 같다.
  예: `improv-worker-v2`의 coding-approval.
- `notify_after: N`(claunch-az237.9): 라우팅된 응답자 가운데 런을 모는 세션의
  부모가 질문을 쥐고 있는 동안(`resolution: asked`), 웹 대시보드의 알림 채널(코너
  카드·알림 기록·종 배지의 대기 수)은 ask가 열린 뒤 N초 동안 그 질문을 올리지 않는다.
  이 키가 없으면 부모가 쥔 ask도 열리는 즉시 알림 채널에 오른다(claunch-rbn72가
  `owed`에 싣고 claunch-whm4e.1이 `owed` 전부를 카드로 올린다). N초 안에 부모가 답하면 끝까지 올리지
  않고, N초가 지나면 지금처럼 카드가 뜬다. 응답자의 기한(`timeout`)은 바뀌지 않아
  카드가 뜬 뒤에도 부모는 기한까지 답할 수 있고, 사람 단계(`resolution: human`)로
  넘어간 질문은 대기 없이 바로 올린다. 런 페이지·터미널 스트립은 처음부터 답을
  받는다. 리터럴 `from`이 있어야 하고, `timeout`이 있으면 N은 그보다 작아야 한다.
  출처는 `/api/cflow2/rail` 행 `answers[]`의 `notice_at`(`opened_at + N`, 데몬
  시각)이다. 예: `improv-worker-v2`의 parent-plan-accept(`notify_after: 300`).
  그 사이의 `flow_nudge`도 이 질문을 대기 항목으로 세지 않는다(`daemon/flow_nudge.py`
  `_not_withheld`) — 다른 대기가 없으면 「사람에게 물을 것이 없다」로 거절된다.
  `emergency_nudge`는 대기 목록을 읽지 않는 비상 경로라 그대로다.
- `criteria`: 이 알림이 갖는 **기준 키워드** 목록(기본 없음). 순위가 아니라
  선언이다 — 대시보드는 알림을 순위로 줄 세우지 않고, 어떤 말을 가졌는지로 보여 줄지
  정한다. `ask`와 `choose`가 같은 목록을 읽는다(claunch-o1ubj): 사람이 고르는
  선택도 알림이고, 자기 알림의 성격을 같은 말로 선언한다. 스텝이 선언할 수 있는
  말은 셋이다.
  - `deferrable`: 「지금 답하지 않아도 되는 질문」. 알림 창의 「Waiting on you」가
    접혀 있을 때 그 행을 접힌다(스레드 th-3b3470, 2026-10-30).
  - `history-only`: 코너의 floating 카드를 띄우지 않고 알림 기록에만 남긴다.
  - `silent`: 대시보드 어디에도 띄우지 않는다 — 카드도, 알림 기록도, 알림 창의
    대기 목록도, 종 배지의 수효도 아니다. 런 페이지와 터미널 스트립에서는 그대로
    답할 수 있다(사용자 지시, 2026-11-09 thread th-795435). 게이트는 조용히 열린
    채로 남으므로, 답이 오지 않으면 그 요청은 열린 채로 서 있다 — 그 사실을
    대시보드로 알리려면 `silent`를 쓰지 않는다. 스텝이 `silent`를 선언했으면
    드라이버의 `flow_nudge`도 함께 끈다: 도구가 만드는 요청은 기준과 무관하게
    카드로 그려지기 때문이다.
  나머지 말은 대시보드가 알림 자체에서
  유도한다 — `fatal`(리더가 멈춰 프로젝트가 서 있음), `blocking`(게이트 종류),
  `urgent`(`urgent: true`), `expiring`(기한이 30분 안). `deferrable`은 `urgent`나
  `fatal`에 지므로, 두 선언이 겹치면 보이는 쪽이 이긴다. 목록의 기본값은 빈
  목록이고, 이 키가 없는 워크플로(예전에 컴파일된 차트 포함)는 지금과 같다.
- 첫 진입 억제(claunch-0a5nk.1.1): 페이지를 처음 열 때 이미 대기 중이던 요청은
  카드로 올리지 않는다. 페이지를 연 사람에게 그것은 새 사건이 아니고, 다섯 개가
  쌓이면 폰 화면을 다 덮었다. 그 요청들은 종 배지의 수효와 알림 창의 「Waiting on
  you」에 그대로 남고, 행의 `Show card`로 카드를 올릴 수 있다. 페이지가 선 뒤에
  도착한 요청은 지금까지대로 카드를 올린다.
  `ask` 종류는 피드가 둘이다 — v1 cflow 폴(`/api/cflow`)과 v2 rail 폴
  (`/api/cflow2/rail`). `personGateRecords`가 두 캐시를 합쳐 한 목록을 만들므로,
  종류 단위 prime을 먼저 답한 폴이 정하면 v1 런이 없는 보드(v1 폴이 빈 목록으로
  답한다)에서 종류가 빈 채로 prime되고 rail의 대기 건이 전부 신규로 보인다. 그래서
  `app.js`의 `gateFirstLoadPrimeAsk`가 두 피드의 첫 답을 각각 받아 합집합으로
  prime하며, 그 전에는 카드도 스윕도 돌리지 않는다(4초 안에 다른 피드가 답하지
  않으면 답한 것만으로 prime한다). `refreshLeaderFaults`·`refreshFaultResets`는
  `boot()` 목록에 없어 첫 `pollTick`에서 처음 도는데, 그 첫 답도 같은 규칙으로
  행만 남긴다.
  부분 응답(claunch-3jw1i): 데몬은 포트를 먼저 열고 세션 기록을 그 뒤에 적재하므로
  (`boot.phase`가 `restoring`인 구간) 그동안 두 피드는 적재된 세션만 싣는다. 그
  응답에는 `partial: true`가 붙고(`api.fleet_partial`), 페이지는 그 응답으로 캐시를
  갱신하지 않으며 어느 한 피드라도 partial이면 `runGateFeed`가 게이트 목록을 넘기지
  않는다. 목록에 없는 요청을 종료로 읽으면 Hide·read·Remind·첫 진입 억제 표시가
  삭제되고, 전체 응답이 돌아올 때 숨겨 둔 카드가 재기동마다 다시 표시된다. 복원
  중에 연 페이지는 첫 전체 응답으로 prime한다.
  `/api/cflow2/rail`의 `answers[]`와 `flow_status`의 `asks`·`choices` 항목이
  `criteria`를 싣는다. 예: `improv-worker-v2`의 `release-decision`·`end-decision`이 `silent`다(두 종료 질문은 2026-11-12 사용자 지시로
  조용해졌다 — 그 전에는 `deferrable`과 `deferrable`+`history-only`였다).
  `ask.criteria`는 브리프 질문(`ask.brief`를 쓰는 `ask-common`의 `ask-pose` 같은 것)에도
  실린다: 값을 `${params.<p>}`로 받는 자리에서는 정의를 여는 쪽이 그 말을 소유하므로
  어휘 검사가 질문이 열릴 때 `runtime._brief_ask`에서 일어나고, 어휘에 없는 말이면
  브리프가 깨졌을 때와 같이 그 태스크가 `fail`로 끝난다(조용히 버리지 않는다).
  `opened_at`(epoch 초)이 실린다 — 런이 그 요청으로 사람을 기다리기 시작한 시각이다.
  ask는 `asks` 기록의 `opened`(열 때 `utcnow()`)에서, `choose`는 인스턴스의
  `entered_at`에서, move는 요청의 `at`에서, 루프·방문 한도와 halt·acceptance는
  그 hold를 만드는 자리에서 온다. 대시보드 알림 카드의 `*s ago`가 이 값으로 계산된다
  — 「이 브라우저가 처음 본 시각」이 아니라 「요청이 기다린 시간」이다. 시각 출처가
  없는 종류는 필드를 비우고, 화면은 그때 지금까지대로 도착 시각을 쓴다. 응답의
  `now`(데몬의 epoch 초)는 두 시계의 차이를 보정하는 값이다 — `opened_at`은 데몬
  시계이고 나이는 페이지 시계로 재므로, 페이지가 차이를 빼고 센다. 그 차이는
  응답마다 편도 지연만큼 크게 읽히므로 페이지는 가장 작은 값을 유지하고, 최소값보다
  30초 이상 큰 값은 지연이 아니라 시계 보정(NTP·절전 복귀)으로 보고 그 값으로
  다시 시작한다. 데몬과의 연결이 끊겼다 돌아오면 그 값을 버리고 다음 응답에서
  다시 읽는다. `flow_status`의 `asks`·`choices`·`loop_limits`·`visit_limits` 항목도
  같은 `opened_at`을 싣는다.
- 런을 세우지 않는 게이트(claunch-hbmhk): `settle: race`·`any` concurrent의 갈래에 서 있는
  `choose`는 형제 갈래가 끝나면 엔진이 그 갈래를 취소하므로(`_par_child_done`이
  `_cancel_children`을 부른다) 고르지 않아도 런이 진행된다. 레일은 그런 선택을
  `owed`에 넣지 않고 행의 `optional` 목록(`optional: <라벨>`)에 싣고, 행의
  `blocking`이 `owed`가 비었는지를 말한다(`gated`는 둘 중 하나가 있으면 참).
  `answers[]`의 `choose` 항목과 `flow_status`의 `choices` 항목도 `optional`을 싣는다.
  판정은 워크플로 선언이 아니라 구조다 — `runtime.optional_choice`가 인스턴스의 부모
  사슬에서 가장 가까운 `concurrent`을 찾아 settle로 답한다(`race`/`any`는 갈래가 둘 이상일
  때, `quorum:K`는 K가 갈래 수보다 작을 때 optional이고, `all`·`allSettled`와
  판독할 수 없는 구조는 막는 게이트로 남는다). 화면은 이 값을 나눠 쓴다: 세션 레일
  칩은 `○`와 평범한 색으로 그리고 호버에 「런은 이 선택 없이 계속된다」를 덧붙이며
  (막는 게이트는 지금까지대로 `⚑`와 호박색), 알림 카드의 제목은
  「has an optional gate open: <라벨>」이고 나이는 기다린 시간(`5m ago`)이 아니라
  열려 있던 시간(`open 5m`)이다. `blocking`이 없는 응답(이 필드가 생기기 전의
  데몬)은 막는 게이트로 읽는다. 레일 밖의 `gated` 소비처도 같은 값을 읽는다
  (claunch-hbmhk.1): Hive 페이지는 상태 행을 `· 사람 대기`(막는 게이트)와
  `· 선택 열림`(선택만 있는 런)으로, Mega threads는 세션 행의 cflow 줄을 `⚑`와
  `○`로 나누고, 터미널 위 답변 스트립(`#term-cflow`)은 선택만 있는 런에도 서되
  머리에 `· ○ optional`을 붙이고 박스에 `optional` 클래스를 단다 — 그 런의 버튼은
  그대로 눌리는 실제 선택이므로 스트립을 없애지 않는다. Observer 페이지도 같은
  판정을 쓴다(claunch-hbmhk.1.1): `activity()`의 대기 판정과 `actionCount()`의
  빚진 것 수는 `gated`이면서 `blocking !== false`인 런만 세므로, 선택만 열려 있는
  세션은 「응답·작업 대기」가 아니라 「유휴」로 남고 좌측 배지 수에 더해지지 않는다.
- 사람 게이트의 창이 닫히는 시각(claunch-pgsuo.1): `/api/cflow2/rail`의 `answers[]`
  항목과 `flow_status`의 `asks`·`choices` 항목은 감싸는 `timeout` 노드의 기한을
  `closes_at`(ISO)으로 싣는다. `deadline`과 다른 필드다 — `deadline`은 응답자
  라우팅 그룹의 기한이고 사람에게 내려오면 `_ask_fall`이 `None`으로 지우는 반면,
  `closes_at`은 그 게이트를 감싼 창이 닫히는 시각이다. `choose`는 사람에게 자기
  기한이 없으므로 이 값만 갖는다. 인스턴스의 부모 사슬을 올라 `ir.T_TIMEOUT`이고
  `frame["phase"] == "body"`인 인스턴스의 `frame["deadline"]` 가운데 **최솟값**을
  쓴다(중첩이면 먼저 닫히는 창이 답이다. 이미 `else`로 간 창은 더 이상 경계가
  아니다). 값을 내는 곳은 `runtime.enclosing_deadline`이고, 레일 답변에서는
  `cflow2_web._rail_closes`가 epoch 초로 바꿔 싣는다. 감싸는 창이 없는 런은 키를
  아예 넣지 않는다(이 필드가 생기기 전의 payload와 같은 모양). 작업 보드
  (`daemon/workboard.py`, claunch-29dda)는 카드의 `closes_at`을 결정 행의
  `closes_at`으로 실어 「N분 후 마감」을 그린다. 알림 카드는 이 값을 `gate timer` 줄로
  그린다(`app.js`의 `runGateClockLine`, claunch-kjh99.1).
- plan 대기의 구분과 기한(claunch-kjh99, claunch-kjh99.1): probe가 `claunch gate
  plan-waiting`인 `wait`의 answer는 kind가 `plan-wait`이고, `gate`가 두 게이트를
  구분한다. probe에 `--scope start`가 있으면 `start`(label `plan`), 없으면
  `closure`(label `closure`)다(`cflow2_web._plan_wait_gate`). 표시줄은 앞의 것을
  `plan — plan-wait`, 뒤의 것을 `closure — closure-wait`로 적는다. `seconds`가 있는
  대기는 자기 `due`를 `closes_at`으로 싣는다 — 이 값은 감싸는 `timeout` 창이 아니라
  그 대기 자신의 기한이다.
- 질문 본문의 markdown(claunch-ns4kd): `/api/cflow2/rail`의 `answers[]` 항목은
  `prompt`(한 줄로 접고 400자에서 자른 값 — 터미널 스트립과 상태 줄이 읽는다)와
  `prompt_md`(ask가 쓴 그대로의 줄바꿈을 보존하고 1600자에서 자른 값)를 함께 싣는다.
  대시보드의 알림 카드와 기록 행은 `prompt_md`를 markdown으로 그리고, 없는 응답
  (이 필드가 생기기 전의 데몬, 그리고 v1 런 — 그쪽은 런 행의 `ask.prompt`를 쓴다)은
  지금까지대로 `prompt`를 평문으로 그린다. 두 상한은
  `cflow2_web.RAIL_PROMPT_MAX`·`RAIL_PROMPT_MD_MAX`다.
  `prompt`는 한 줄로 접기 전에 markdown 표시자를 벗긴다(claunch-ns4kd.1,
  claunch-edhbu) — `cflow2_web._rail_strip_markdown`이 줄 머리의 제목(`#`)·
  인용(`>`)·목록 표시자와 짝지은 `***`·`**`·`__`·`~~`·`~`·backtick, 링크·그림
  문법을 걷어내고, 코드 펜스와 구분선 줄은 버린다. 표는 구분선 행(`|---|`)을
  버리고 파이프로 시작하는 행을 칸으로 나눠 공백으로 잇는다 — 한 칸짜리 표
  (`| a |`/`|---|`/`| 1 |`)의 구분선도 같은 자리에서 버린다(claunch-edhbu.1). 터미널
  스트립(`#term-cflow`)과 운영자 상태 줄은 이 필드를
  평문으로 그리므로, 벗기지 않으면 `## 선택지`·`- **approve-once**`·`| 칸 |`이
  그대로 보인다. 표시자처럼 보이지만 아닌 글자(`a_b_c`, `2*3`,
  `2026. 11. 2. 회의`, `~/.config`, `a | b`)는 그대로 둔다.
  `prompt_md`는 벗기지 않는다 — 카드가 그리는 값이다.
- 세션 상태(claunch-6vq2m): 세션이 끝나도 그 세션이 남긴 런은 디스크에서 계속
  사람을 기다린다. 그래서 `/api/cflow2/rail`의 행마다 그 세션의
  `session_category`(`running`·`hold`·`delayed`·`failed`·`killed`·
  `paused`·`archived`, `session.session_category`)와 `session_status`(살아 있으면
  `busy`·`idle`·`starting`, 끝났으면 `exited`)를 응답마다 싣는다. 대시보드는
  `archived` 세션의 게이트로 코너 카드·「Waiting on you」 레코드를 만들지 않는다
  (런 페이지에서는 여전히 답할 수 있다). 알림 카드와 기록 행의 세션 이름 옆에는 이
  상태가 표시되고, 세션 폴과 rail 폴이 끝날 때마다 다시 읽힌다.
- 게이트 레지스트리(claunch-6vq2m.1, `daemon/gate_registry.py`): 사람을 기다리는
  게이트(위 `answers[]`의 항목)는 데몬 디렉터리의 `gates.db`에 한 번 열리고 한 번
  닫히는 행으로 기록된다. 열 때는 `opened_at`(런의 시각, 없으면 처음 기록한 시각)을,
  닫을 때는 `closed_at`과 사유(`resolved` 답함·런 진행, `run ended` 런 종료·abort·
  아카이브, `session archived`, `session removed`)를 남긴다. 쓰는 쪽은 데몬
  하나다 — 원천은 계속 런의 `state.json`이고, 데몬은 슬롯 파일의 stamp가 바뀐
  경우에만 런을 다시 읽어 레지스트리와 비교한다(`cflow2_web.rail_entries`). 비교가
  일어나는 자리는 rail 폴, cflow2 clock의 패스(이 데몬이 모는 live·hold·paused 세션,
  대시보드가 열려 있지 않아도), 세션 종료 직후 한 번이다. 세션이 아카이브되거나
  레코드가 지워지면(`SessionManager.filed_hooks`) 그 세션의 열린 게이트가 닫힌다.
  kill·fail·hold·pause로 끝난 세션의 게이트는 열린 채로 남는다. rail 폴이 폴마다
  stat하는 것은 살아 있는 세션, hold(`held_at`, delayed 포함, 아카이브 제외)된 세션,
  열린 게이트가 있는 종료 세션의 런 파일뿐이다. hold는 프로그램만 내리고 런을
  보존하므로 열린 게이트가 없어도 기본 폴이 그 행을 남긴다 — 종료 세션의 행과
  같은 포인터(`RAIL_EXITED_FIELDS`)이고, 카드의 `Run ↗` 라인과 ⬒ run 라이트가
  hold 동안 유지된다(claunch-0f88e.1). 열린 게이트가 없는 killed·paused·failed
  종료 세션은 기본 폴에서 빠지고 `?names=`·`?session=`·`include=all`이 읽을 때
  데몬 프로세스마다 한 번 읽어 캐시에서 내주며(`answers`는 비운다 — 카드를
  만들지 않는다), 아카이브된 세션도 같은 방식으로
  내주되 레지스트리와 비교하지 않는다 — 닫힌 게이트를 다시 열지 않고, 행의
  워크플로·시작 입력은 「Spawn same setup」의 시드로 남는다.
  `answers[]` 항목은 `gate_id`(레지스트리 행의 `seq`)를 싣는다. 레지스트리가 처음 생길 때 이미 열려 있던 게이트는 데몬
  기동 시 한 번 기록된다(`gate_registry.backfill`, 아카이브되지 않은 세션만,
  멱등, 결과는 `meta`의 `backfilled_count`). `GET /api/gates?state=open|closed|all
  [&session=][&limit=]`가 행과 그 결과를 돌려준다.
- 세션 cwd 밖의 슬롯(claunch-gwxi6): 슬롯 이름은 `<세션>@<데몬>`뿐이라 워크트리가
  이름에 들어가지 않는다. 같은 세션이 다른 체크아웃에서 두 번째 런을 시작하면
  (`cd <다른 워크트리> && claunch cflow2 start`) 슬롯은 디스크에 둘이 되지만 데몬은
  세션 cwd의 슬롯만 읽었다 — 그 런은 시계가 틱하지 않아 wait·재촉이 멈추고, 사람
  게이트는 `/api/gates`에도 카드에도 오르지 않았다.
  - 시작을 실행한 쪽(세션의 MCP 서버나 CLI)이 `POST /api/cflow2/slot {cwd, scope}`로
    그 디렉터리를 알린다(`runtime.announce_slot`). 시계는 슬롯이 있는 동안
    그 디렉터리를 스캔하고, 없어지면 버린다(`Cflow2Clock.take_cwd`).
  - 그 알림의 답이 시작의 성패에 들어간다(claunch-miiov). `announce_slot`은 셋을
    돌려준다: `registered`(시계가 그 디렉터리를 스캔한다), `no-daemon`(데몬이 없거나
    응답하지 않았다 — 런은 데몬 없이도 서므로 경고만), `refused`(데몬이 거절했다).
    거절 사유는 `/api/cflow2/slot`의 `why`로 온다 — 이 데몬이 모는 슬롯이 그
    디렉터리에 없다, 또는 스캔 집합이 상한(`MAX_EXTRA_CWDS`, 64)이다. 거절이면
    `claunch cflow2 start`는 exit 1과 그 사유를 낸다(시작만 하고 아무도 틱하지 않는
    런을 성공으로 보고하지 않는다). MCP `flow_start`는 payload에 `slot_announce`를
    싣는다. 같은 디렉터리를 다시 알려도 집합 항목은 늘지 않는다.
  - `@` 뒤는 데몬 id다(claunch-18tlr). `claunch cflow2 start --scope s1@<워크트리
    이름>`처럼 그 자리에 다른 것을 넣으면 그 슬롯은 이 데몬의 것이 아니라 시계가
    처음부터 건너뛴다 — 그래서 `start`는 이 프로세스의 데몬이 아닌 이름을 받으면
    파일을 쓰기 전에 exit 1과 「`@` 뒤는 데몬 이름입니다. 워크트리·브랜치는 세션
    이름에 넣지 않습니다」로 거절한다(`store.foreign_daemon`). 다른 데몬의 슬롯을
    일부러 세우는 경우는 `--foreign-daemon`을 준다 — 그러면 런을 만들고
    「이 데몬은 이 런을 스캔하지 않는다」를 경고한다. MCP `flow_start`는 애초에
    제 세션의 슬롯 밖 scope를 받지 않는다.
  - 데몬 재기동은 메모리의 집합을 잃으므로, 시계가 그 집합을 데몬 상태 디렉터리의
    `cflow2-cwds.json`에 적고 기동 때 다시 싣는다(`_persist_extra_cwds`,
    `_seed_extra_cwds`). 하트비트 파일(`cflow2_clock.json`)을 쓰지 않는 이유는
    정상 종료가 그 파일을 지우기 때문이다(`shutdown` → `clear_heartbeat`) —
    재기동이 바로 이 저장소가 필요한 경로다. 되실을 때 각 디렉터리에 이 데몬이 모는
    슬롯이 남았는지 다시 확인하고, 사라진 것은 버린다.
  - 세션이 서 있지 않은 디렉터리의 CLI 시작(claunch-miiov): 알림이 받아들여지려면
    시계가 그 슬롯을 자기 것으로 읽어야 한다(`Cflow2Clock.owns`). CLI가 세션 밖
    (일반 셸, `$CLAUNCH_SESSION` 없음)에서 시작하면 런이 이름하는 드라이버 세션에는
    데몬의 레코드가 없으므로, 시작이 슬롯에 드라이버 표시 `.driver`(`daemon`,
    `driver`, `started`)를 남기고 그 뒤에 디렉터리를 알린다. 시계는 표시가 이
    데몬을 지명하고 그 런이 live이면 세션 레코드가 없더라도 그 슬롯을 틱한다
    (`_drives`). 드라이버 세션 레코드가 있는 슬롯은 종전 규칙 그대로다 — 종료된
    세션의 런은 누구도 틱하지 않고, 그 세션이 다시 서면 이어진다. 런이 더 이상
    live가 아니면 시계가 다음 패스에 표시를 지우고 그 디렉터리를 스캔 집합에서
    뺀다. 디스패처가 넣은, 표시 없는 디렉터리는 종전대로 슬롯이 있는 동안 남는다.
    fork 호출의 드라이버가 세션에 없으므로 그 호출은 quick-fork 대신 inline으로
    결정된다 — `queued`로 남지 않는다.
  - 레지스트리는 닫을 때 세션의 모든 행이 아니라 **그 슬롯(cwd)의 행**만 비교한다
    (`GateRegistry.sync`). 그래야 두 슬롯이 패스마다 서로의 게이트를 닫지 않는다.
    디렉터리가 스캔 집합에서 빠지면(슬롯이 사라짐) 그 cwd의 열린 행은 `run ended`로
    닫힌다(`GateRegistry.close_cwd`) — 비교할 슬롯이 없어 영원히 열린 채 남지 않는다.
  - `/api/cflow2/rail`의 행은 세션 하나에 하나다. 행의 정체성(`cwd`·`scope`·`run`·
    `status`·`current`)은 세션 cwd 슬롯이고, 다른 슬롯은 `answers[]`(각 항목에 그
    슬롯의 `cwd`·`scope`·`run`이 붙는다)·`owed`·`optional`·`urgent_asks`를 보탠다.
    `slots[]`가 행이 모은 슬롯을 나열한다. 버튼은 답변이 지목한 슬롯으로 보낸다 —
    터미널 스트립은 `a.cwd || r.cwd`(`app.js` `termCflow2Answers`), 카드는
    `flow_nudge.v2_presses`의 body.
- 런의 메시(`state.mesh`, claunch-5itbf): 질문은 이 메시의 명단으로 라우팅된다.
  시작할 때 고정한다 — 데몬이 만드는 세션의 런은 그 세션이 가입한 메시, MCP
  `flow_start`(`mesh` 인자)와 CLI `start`(`--mesh`)는 인자가 없으면 드라이버가
  지금 속한 단 하나의 팀 메시(`asks.home_mesh`, 여럿이거나 없으면 비움). 비어
  있으면 질문마다 명단이 정하므로, 드라이버가 팀 메시 여럿에 있으면 아무 그룹도
  찾지 못한다. `claunch cflow2 mesh [<이름> | --clear]`가 런의 메시를 보이거나
  바꾼다(드라이버만, 세션 밖의 사람 터미널도 가능; 저널 `mesh_set`). 바꾸면
  라우팅 중인 질문은 다음 라우팅부터 새 메시를 쓰고, 이미 나간 질문은 나간 메시를
  유지한다. `flow_status`가 `mesh`를 싣는다.
- 라우팅(`cflow2/asks.py`): 런 잠금 밖에서 v1의 `responders.pool`로 명단을 한 번
  읽고 `Pool.match`로 그룹을 앞에서부터 해석한다. 후보 규칙(질문한 세션과 그
  하위 세션 제외, `scope`, `connect: true`의 연결 생성, 원격·종료 세션 제외)은 v1과
  같다. 명단을 읽지 못한 경우(데몬 무응답)는 그룹을 소비하지 않고 30초 뒤 다시
  시도하며 최대 4회까지 미룬다(`ask_deferred`). 질문은 v1과 같은 경로
  (`POST /api/mesh/<mesh>/messages`, type `decide`)로 전달되고, ask id → 런 위치
  색인이 `<런처 홈>/cflow2/asks/`에 기록된다. 응답자는 id만으로 답한다.
- 미리 보기(`claunch cflow2 responders <작업> [--role R] [--json]`, claunch-3va8h):
  질문을 열기 전에 그 작업의 `from` 그룹이 지금 누구에게 닿는지 그룹마다 한 줄로
  보여 준다(`asks.who_answers`). 명단을 읽기만 하고 연결은 만들지 않는다.
  런의 메시에서 찾고, `--mesh <이름>`이면 그 메시에서 찾는다. 종료 코드는 0(어느
  그룹이든 닿음), 1(아무도 없음), 2(잴 수 없음 — 런·노드 없음, 명단 무응답, 그리고
  세션이 메시 여럿에 있는데 런이 메시를 지정하지 않음)이다.
  `connect: true` 그룹은 질문이 열릴 때 연결될 응답 가능 멤버를 싣는다. `--role`은
  그 역할을 지명한 그룹만 남긴다. 종료 코드는 0(어느 그룹이 응답 가능한 멤버에
  닿음), 1(아무 그룹도 닿지 않음), 2(판정 불가: 이 디렉터리에 v2 런이 없음, 그런
  노드가 없음, 노드에 `from`이 있는 `ask`가 없음, 명단 무응답)다. v1의 `claunch
  cflow responders`와 같은 판정이며, improv-worker-v2의 reviewer-ensure가 이 명령을
  부른다.
- 런의 신원: 런은 시작 시점에 드라이버 세션을 `state.json`의 `driver`로 기록한다
  (시작한 셸의 `CLAUNCH_SESSION`, 없으면 scope가 가리키는 세션). 명단 조회의 기준
  세션, 자기 응답 거절, 질문 발신자, 통지 대상은 모두 이 값을 쓴다. scope는 신원으로
  쓰지 않는다(다른 이름의 slot에 런을 시작해도 기준 세션은 바뀌지 않는다).
- 응답 권한: `flow_answer`의 세션 신원은 MCP 서버 환경의 `CLAUNCH_SESSION`에서
  읽는다. 라우팅 시점에 기록된 그룹의 세션만 답할 수 있고, 드라이버 세션은 답할 수
  없다(드라이버의 하위 세션은 명단에서 이미 빠진다).
- 답의 이름: 옵션 이름은 대소문자를 구별하지 않고 비교하며, 기록과 결과에는 정의에
  적힌 철자를 쓴다(`LGTM`에 `lgtm`으로 답하면 결과 `LGTM`).
- 리뷰어 그룹은 한 명에게 묻는다: `role: reviewer` 그룹은 응답 가능한 멤버 전원이
  아니라 한 명에게만 질문을 보낸다(`asks.SINGLE_RESPONDER_ROLES`,
  claunch-v0h29.1). 고르는 규칙은 기계적이다 — 이 세션과 이미 연결된 멤버, 그다음
  idle인 멤버, 그다음 그룹의 순서(`Pool.pick_one`). `connect: true`도 그 한 명에게만
  연결한다. 그 한 명이 기권하거나 기한을 넘기면 같은 그룹에서 아직 묻지 않은 다음
  멤버를 같은 규칙으로 골라 다시 묻는다(`ask.passed`에 물은 멤버가 쌓인다). 그룹의
  응답 가능한 멤버를 모두 물은 뒤에 다음 그룹으로 간다. `responders` 미리보기도 그
  한 명을 보여 준다. 다른 역할 그룹은 전원에게 묻는다.
- 기권: `abstain`은 그 응답자만 질문에서 빠지게 한다. 같은 그룹의 다른 응답자는 계속
  답할 수 있다. 그룹의 모든 응답자가 기권하거나 그룹의 `deadline`이 지나면 다음
  그룹으로 간다. 이미 기권한 응답자의 두 번째 답은 거절된다.
- 질문 철회 통지: 질문을 받고 아직 답하지 않은 응답자에게는 질문이 닫힐 때 `fyi`
  메시지가 간다. 닫히는 경우는 사람의 답, 다른 응답자의 답, 기한 초과로 다음
  그룹으로 이동, 작업 인스턴스 취소(concurrent 결정, abort 등), 그룹 전원 기권이다. 저널에
  `ask_withdrawn`이 남는다.
- 기한: 데몬 클럭이 매 틱 `asks.tick`을 호출한다. `asked` 그룹이 `deadline`을
  넘기면 `ask_timeout`을 남기고 다음 그룹으로 간다. 그룹이 남지 않으면 `otherwise`로
  간다. `human`·`self`로 넘어간 ask는 드라이버 세션에 한 번 통지된다. 런을 바꾸는
  모든 호출은 적용 전에 시간 틱을 먼저 돌리므로, 기한이 지난 응답은 다음 클럭 틱
  전이라도 거절된다.
- 사람의 명령: `claunch cflow2 approve|select|extend|resume|abort`와 살아 있는 런
  위의 `start --force`는 사람의 경로다. CLI는 셸의 `CLAUNCH_SESSION`이 그 런의
  드라이버(또는 중첩 위임 런의 담당 세션)이면 실행을 거절한다. 사람은 그 세션 밖의
  터미널이나 웹 UI에서 답한다. 이 검사가 실제로 적용되는 검사다. 하네스 거부 규칙
  (`install.GATE_DENY_RULES`)은 같은 명령을 다른 철자로 쓰는 경우(`uv run claunch`,
  절대 경로, `env X=… claunch`, `python -m claude_launcher`, `start … --force`)까지
  에이전트의 셸 호출을 막는 보조 장치다. 두 장치 모두 런타임을 직접 import하는 코드
  (`python -c`)는 막지 못한다. 보안 경계로 설계된 것은 없다. `claunch cflow`와
  `claunch cflow2`의 하위 명령은 옵션 약어를 받지 않는다(`allow_abbrev=False`).
  거부 규칙은 `--force` 같은 전체 철자에 맞춰져 있어, 약어(`--forc`)가 같은 옵션으로
  해석되면 규칙에 걸리지 않기 때문이다.
- 드라이버가 MCP로 ask에 답할 수 있는 경로는 `self` 해소 단계의 `flow_approve`
  하나다. 위의 셸 경로는 CLI 검사와 거부 규칙이 막지만, 런타임 직접 호출은 막지
  못한다.
- 열린 이유와 거쳐 온 경로(claunch-0rjnn): ask가 어떤 `choose`의 선택지 아래에서
  열리면, 레코드의 `because`에 가장 가까운 그 선택(`choice` 라벨, `option`, 고른
  쪽 `by`, 그 `reason`)이 실린다(`runtime._ask_because`). 선택지 아래가 아니면
  `null`이다. 사람의 강제 이동(force move, 2.11)이 그 선택을 다른 선택지에
  앉히면 `by`와 `reason`은 이동한 쪽과 이동 사유로 바뀐다(사유 없이 이동하면
  빈 값, claunch-hvyof). 앞서 다른 선택지를 고를 때 남은 사유는 남지 않는다.
  `flow_status`·`GET /api/cflow2/run`의 `asks[]`는 `because`와
  `route`(그룹마다 `{group, candidates, who, reason}` — 그 그룹의 후보 선언, 물은
  세션이나 후보, 다음으로 넘어간 사유, 레코드의 `skipped` 순서)를 싣는다.
  `skipped`(사유 문자열 목록)는 그대로 둔다. 응답자 메시지(`asks.question_text`)는
  `because`를 `Why this question is open:` 줄로, 웹 UI의 ask 카드는 둘을 「Why this
  is open」·「Who was asked before you」 칸으로 그린다(`cf2AskWhy`).
- 응답자에게 보내는 본문(claunch-trh9f.8): ask의 `prompt`는 응답자에게 `flow_asks`
  응답으로 한 번 간다. 메시 decide 메시지와 부모에게 직접 타이핑하는 질문
  (`asks.question_text(with_prompt=False)`)은 본문 대신 ask id, 「`flow_asks`로
  읽는다」 줄, MCP를 쓸 수 없을 때의 `claunch cflow2 status --scope <scope> --json`
  (런 cwd에서, `asks[].prompt`) 줄을 싣는다. 머리 줄·`because`·답 목록·
  `flow_answer` 안내·기한·연장·위임 줄은 그대로다. 물은 세션 가운데 하나라도
  harness가 `mcp.claunch`를 선언하지 않았거나(`harnesses.yaml` — pi는 MCP가 없고,
  kimi·agent·devin은 선언이 없다) 그 세션의 harness를 데몬의 `sessions.db`에서 읽을
  수 없으면 본문을 그대로 싣는다(`asks.carries_prompt`). `flow_answer`의 응답은
  `prompt`를 되돌려 주지 않는다 — ask·decision·reason·as·workflow·task·note다.
- 질문과 선택지를 앞 작업의 결과에서 만드는 형태(`brief`, `format`, `choices`)와
  답 `reframe`은 2.10에 있다.
- 위임 실행 단위 아래의 작업에 `ask`가 있거나 `chooser: user` 선택이 있으면 정적
  검사 오류다. 런타임은 그런 위임 지점을 위임하지 않고 그 자리에서(inline) 실행하며
  `fallback`을 남긴다.

#### 프로시저 params 기본값

`call`이 펼친 `scope` 노드는 프로시저의 `params` 선언을 IR에 싣는다. 런타임은
scope에 들어갈 때 `with`에 없는 param에 `default`를 채우고, 기본값도 없으면
`null`을 넣는다. 호출 지점의 필수 param 누락은 컴파일 오류다. `group` 멤버는
`flow_fork`의 `with`가 param이 되며, 선언에 없는 키나 기본값 없는 필수 param이
빠진 fork는 거절된다.

#### `with`·`value`의 값 표기

`with`와 `return`의 `value` 항목은 `$`를 담은 문자열이면 식, 그 밖은 리터럴이다.
`$`를 담은 리터럴 문자열과 `$` 없는 식은 명시 표기로 쓴다: `{lit: V}`(V를 그대로),
`{expr: E}`(E를 식으로 평가). 키가 `lit` 또는 `expr` 하나뿐인 매핑만 명시 표기로
읽는다. 기존 `$` 감지가 기본으로 남는다. 그래서 그 모양의 dict 리터럴 자체(`{lit: 3}`라는
값)는 `{lit: {lit: 3}}`로 쓴다. `{expr: 5}`처럼 문자열이 아닌 값은 그 값의 식(`5`)이 된다.

```yaml
with:
  price: {lit: "cost $5"}        # 리터럴
  label: {expr: "'fixed'"}       # 식
  who: "$params.me"              # 식($ 감지)
```

#### 반환 값의 선택 필드

`returns`가 선택 필드(`str?` 등)로 선언한 필드를 `return`의 `value`에서 생략하면
그 필드는 `null`로 채워진다. 프로시저의 `return`(그 호출의 `returns`)과 런의
`return`(차트의 `returns`) 모두 같다. 레코드마다 `field: null`을 나열하지 않아도
된다(claunch-yq80p.11). 채우는 것은 명시적 `return`뿐이다: 작업의 보고와 `return`
없이 본문이 끝난 프로시저의 값은 받은 그대로다. 식에서 없는 필드는 어차피 `null`로
읽히므로 `== null` 비교는 두 경우가 같고, 다른 것은 값 전체(프롬프트에 보이는 dict)다.

#### 블록 인자와 splice (claunch-yq80p.11)

프로시저 param에 `type: block`을 선언하면 호출 지점이 그 param에 트리(작업 이름,
목록, 조합자 매핑)를 넘긴다. 프로시저 본문은 그 트리를 `{splice: <param>}`로 놓는다.
`call`과 같이 컴파일 시점에 펼친다.

```yaml
procedures:
  guarded:
    params:
      attempt: {type: block, required: true}
      note: {type: str, default: ""}
    nodes:
      recover: {prompt: …, returns: {again: {}, stop: {}}}
    body:
      id: tries
      loop:
        max: 3
        while: "true"
        do:
          try: [{splice: attempt}, {return: ok}]
          catch:
            fail:
              seq: [recover]
              on: {again: {continue: tries}, stop: {return: gave_up}}
body:
  call: guarded
  with:
    attempt: work          # 호출자의 작업
    note: n1
```

- 블록은 **호출 지점의 범위**에서 컴파일한다(hygiene). 규칙:
  - 작업 이름: 호출 지점 파일의 `nodes`에서 찾는다. 프로시저의 작업은 보이지 않는다.
  - `continue`·`break`: 호출 지점을 감싸는 반복을 가리킨다. 프로시저의 반복은
    보이지 않는다(라벨 없는 `continue`도 호출 지점의 가장 안쪽 반복이다).
  - `return`: 블록이 쓰인 자리의 호출(호출 지점이 프로시저면 그 프로시저, 워크플로
    본문이면 런)을 끝낸다. 블록을 받은 프로시저를 끝내지 않는다. IR의 `control`
    노드가 `target`으로 그 scope id(런이면 `$run`)를 갖는다.
  - `$params`, foreach `item`, waterfall `$prev`: 호출 지점의 환경이다. 런타임이
    `call`의 scope에 들어갈 때 호출 지점의 환경을 저장하고, splice 노드가 그 환경으로
    들어간다.
  - `$result.<작업>`, `$data`: 런 전체의 이름 공간이므로 그대로다.
  - `raise`: 결과처럼 splice 위치에서 위로 올라가므로, 컴파일 검사도 splice 위치를
    감싸는 `try`(프로시저의 것과 호출 지점의 것)로 한다.
  - `concurrent` 분기: 분기는 자기 영역이다(직접 쓴 `continue`가 분기 밖 반복에 닿지 않는
    규칙). 블록이 프로시저의 `concurrent` 분기 안에 놓이면 블록의 `continue`·`break`도 호출
    지점의 반복에 닿지 않고 컴파일 오류다.
  - 오류 위치: 블록 안의 오류는 호출 지점의 파일:줄로 보고된다. 블록 노드의 `src`도
    호출 지점이다.
- 결과(outcome)는 lexical하지 않다: 블록 노드의 결과는 splice 위치에서 프로시저의
  구조를 따라 올라간다. 그래서 프로시저의 `try`·`on`이 블록의 `fail`을 잡는다 —
  골격 프로시저(시도 → 실패 처리)가 이것으로 만들어진다.
- 노드 id는 호출의 접두(`<호출 id>/`)를 갖는다. 같은 작업이 여러 호출에 쓰여도 id가
  겹치지 않는다(결과는 라벨로 모인다).
- 표시 라벨: 상태(`flow_status`의 `tasks`·`choices`·`asks` 등), 위임 brief,
  질문 기록이 싣는 `label`은 노드의 라벨이 차트에서 하나뿐이면 그대로이고, 둘 이상의
  노드가 같은 라벨을 가지면(같은 프로시저를 여러 곳에서 호출) 노드 id의 경로 구간마다
  그 구간이 가리키는 작성자 id를 앞에 붙인다(`settle/end-decision/ask-pose`).
  생성된 접미사(`issue-decision.call`)는 그것이 붙은 작성자 id(`issue-decision`)로
  읽고, 작성자 노드가 없는 생성 경로(`body.0`)는 붙지 않는다. 노드를 참조로 받는
  호출(`flow_report`·`flow_select`·질문 승인)은 노드 id와 라벨로 찾지 못한 참조를 표시
  라벨로 한 번 더 찾는다. 결과와 방문 수는 여전히 노드 자신의
  라벨 아래에 모인다(claunch-tm5ki).
- `default`: 블록 param의 기본 트리는 프로시저 자신의 텍스트이므로 splice 위치에서
  프로시저의 범위로 컴파일하고 실행한다 — 프로시저의 작업, 그 자리를 감싸는
  프로시저의 반복, 프로시저의 `$params`. splice 노드는 호출 기록(`call`)을 갖지 않는다.
  기본값이 없는 블록 param을 넘기지 않으면 컴파일 오류다.
  `group`의 멤버 프로시저는 호출 지점이 없으므로 기본값 없는 블록 param을 가질 수
  없다.
- 블록을 다른 호출에 넘길 수 있다: `with: {b: {splice: b}}`. 그 블록은 처음 쓰인
  호출 지점의 범위를 유지한다.
- 재귀 금지는 그대로다: 블록 안의 `call`도 지금 펼치는 프로시저 호출 스택으로
  검사한다(블록이 자신을 받은 프로시저를 다시 부를 수 없다). 펼침이 유한한 경우
  (`call p, with: {b: {call: p, with: {b: w}}}`)도 거절한다 — 보수적 규칙이다.
- 워크플로의 `params`에는 `type: block`을 쓸 수 없다(런은 호출되지 않는다).
- 정적 검사는 펼친 IR을 본다. `return`의 `target`과 splice 노드의 호출 기록을 따라
  호출 지점의 scope를 찾는다.
- 하지 않는 것: 컴파일 시점 계산(조건부 펼침, 반복 생성). 정의를 읽는 사람이 결과
  IR을 계산해야 하므로 넣지 않는다.

### 2.3 조합자

조합자 트리의 항목은 셋 중 하나다: 작업 이름(문자열), 조합자 매핑, 제어 매핑.

| 조합자 | 형태 | 의미 |
|---|---|---|
| `seq` | `seq: [a, b, c]` | 순서대로 실행 |
| `waterfall` | `waterfall: [a, b]` | `seq`와 같고, 각 항목의 결과 값을 다음 항목의 `$prev`로 넘긴다 |
| `cond` | `cond: [{if: EXPR, then: T}, …, {else: T}]` | 식으로 기계가 고르는 분기 |
| `choose` | `choose: {prompt, chooser, options: {name: {description, then: T}}}` | 에이전트나 사용자가 고르는 분기. 옵션에 `when: EXPR`을 붙이면 거짓일 때 고를 수 없다. `interval: SECONDS`를 붙이면 에이전트의 선택이 그 간격으로 제한된다(아래 「choose interval」, 늘어나는 간격은 「대기 간격 전략」). 옵션의 `fields:`는 선택과 함께 넘길 값, `quiet: true`는 드라이버를 보내지 않는 에이전트 선택이다(아래 「choose fields·quiet」) |
| `foreach` | `foreach: {in: EXPR, as: item, do: T, concurrent: false}` | 목록의 항목마다 실행. `concurrent: true`면 항목을 동시에 연다(옛 키 `par`도 받는다) |
| `loop` | `loop: {while: EXPR \| until: EXPR, max: N, do: T, rounds: true, self_answer: {probe, describe}}` | 조건 루프. `max` 필수. `rounds: true`는 이 루프의 반복이 워크플로의 회차라는 선언이다(표시용 `round_now`가 이 값만 회차로 읽는다, 2.1). `self_answer`는 상한에 선 이 반복을 세션 에이전트가 `flow_extend`로 열 수 있게 하는 명령이다(4.2 — 통과할 때만 열린다). `limit_hold: {extend, timeout, release}`는 이 반복의 상한 카드와 본문에 걸린 방문 상한의 답(연장 폭, 입력을 끄고 정상 종료, 시간 초과 시 그 종료)이다(4.2). `visit_hold`는 `limit_hold`의 이전 이름이고 같은 뜻으로 읽힌다(검사 경고 `visit-hold-alias`) |
| `concurrent` | `concurrent: {branches: {a: T, b: T}, settle: all}` | 동시성(concurrent) 영역. 갈래가 동시에 열려 각자 상태를 가지고 진행한다. 물리적으로 같은 시각에 도는 일은 task의 `fork_calls` quick-fork 사본이 맡는다. `settle`은 `all`, `allSettled`, `race`, `any`, `quorum:K`. 옛 키 `par:`도 같은 노드로 컴파일된다 |
| `retry` | `retry: {do: T, max: N, every: SECONDS, until: EXPR, between: T}` | 재시도. `between`은 시도 사이에 실행하는 트리 |
| `timeout` | `timeout: {do: T, seconds: N, else: T}` | 기한 초과 시 `else`로 감. `seconds`는 시작 입력 참조도 받는다(아래 「seconds의 시작 입력 참조」) |
| `try` | `try: T, catch: {OUTCOME: T}, finally: T` | 결과 종류로 예외 경로를 처리하고, 마지막에 정리 트리를 실행 |
| `call` | `call: PROC, with: {…}, bind: VAR` | 프로시저 호출. 컴파일 시 펼친다 |
| `wait` | `wait: {probe: CMD, poll: S 또는 {seconds, strategy, max}, seconds: N 또는 {seconds, strategy, max}, undecided_max: K, wake: {from, types, signals}, describe: …}`, `wait: {checks: [{id, describe, probe}], …}` 또는 `wait: {seconds: N}` | 외부 신호 대기(아래 「wait」) |
| `group` | `group: {name, run: PROC, limit, limit_counts, settle, member_executor, allow, do: T}` | 동적 분기. `do` 실행 중 에이전트가 `fork`로 멤버를 추가하고, `do`를 떠나기 전에 합류. `member_executor`(실행 주체 목록)가 있으면 멤버마다 위임 지점이 된다(6.4의 `fork`). `allow`(식)가 거짓이면 `flow_fork`를 거절하고 `can_fork`가 false다 — `do`는 그대로 돌고 멤버 없이 합류한다. `limit_counts`(claunch-z6uif)는 `limit`이 세는 것이다: `all`(기본, 키가 없을 때와 같다)은 지금까지 fork한 멤버 전부, `live`는 결과가 없는(진행 중) 멤버만이다. `live` 그룹은 끝난 멤버의 `with`·결과와 그 멤버가 만든 끝난 호출 기록(`calls`; 열린 호출·비동기 핸들·masked_fail이 있는 호출은 남고, 취소돼 fork 사본 종료를 기다리는 호출은 클록이 사본을 종료한 뒤(`fork_stopped`) 빠진다)을 런 state에서 빼고 저널(`group_member_done`, `calls_pruned`)에만 남기며, 합류는 끝난 결과의 집계(`tally`: 개수·결과 종류별 수·첫 결과·첫 실패)로 판정한다 — 합류 값은 `{do, members: [], settled: <집계>}`다. 상태의 groups 항목에 `limit_counts`·`live`·`finished`가 붙는다. 합류 값의 멤버 목록을 읽는 그룹에는 쓰지 않는다 |

모든 조합자 매핑에 붙일 수 있는 공통 키:

- `id`: 노드 id. 생략하면 부모 경로에서 만든다.
- `executor`, `needs`, `budget`: 하위 트리 전체를 그 실행 주체에 위임한다(7절).
- `bind: VAR`: 결과 값을 데이터 모델에 저장한다.
- `on: {OUTCOME: CONTROL}`: 결과 종류별 처리.

제어 매핑:

| 제어 | 의미 |
|---|---|
| `{continue: LABEL}` | 감싸는 `loop`·`foreach`·`retry`의 다음 회차로 |
| `{break: LABEL}` | 감싸는 반복을 끝냄 |
| `{raise: OUTCOME}` | 감싸는 `try`의 `catch`로 |
| `{return: OUTCOME, value: {…}}` | 프로시저(또는 런)를 그 결과로 끝냄 |
| `end` | 런 종료 |

`goto`는 없다. 앞 단계로 되돌아가는 경로는 반복 조합자와 `continue`로 쓴다.
사람이 런의 위치를 직접 바꾸는 경로는 2.11의 강제 이동 하나이고, 정의가
`force_target: true`로 표시한 노드로만 갈 수 있다.

#### wait

- `probe`가 없으면 `seconds`초 뒤에 결과 `ok`로 끝나는 타이머다.
- `probe`가 있으면 데몬 클럭이 `poll`초(기본 60)마다 셸 명령을 실행하고 종료 코드로
  판정한다.

  | 종료 코드 | 판정 | 다음 |
  |---|---|---|
  | 0 | 조건이 성립함 | 결과 `ok`로 끝남 |
  | 1 | 아직 아님 | 다음 poll까지 대기. 연속 판정 불가 횟수를 0으로 되돌림. 저널 `probe_waiting`(종료 코드, poll 횟수, 출력 끝부분)을 첫 poll·판정 문장이 바뀔 때·30 poll마다 남긴다 |
  | 그 밖(2, 124, 127, 128 등) | 판정 불가 | 연속 판정 불가 횟수를 1 늘림(저널 `probe_undecided`). `undecided_max`(기본 3)에 닿으면 결과 `undecidable`로 끝남 |

- `probe`와 `seconds`를 함께 쓰면 `seconds`는 상한이다. 그 안에 0이 나오지 않으면
  결과 `timeout`으로 끝난다. `timeout`의 값은 `seconds`·`polls`이고, 1을 한 번이라도
  받았으면 `exit: 1`과 마지막 출력 끝부분 `output`이 더해진다(claunch-1uvx5.5).
  그래서 한 번만 재는 프로브(`poll`이 `seconds`보다 길고 `undecided_max: 1`)는 결과와
  값으로 0·1·그 밖의 코드를 모두 구분한다. 데몬 클럭의 패스는 런마다 차례로
  프로브를 실행하므로 첫 패스가 `seconds`보다 늦게 닿을 수 있다. 한 번만 재는
  프로브(`poll` ≥ `seconds`, `checks` 없음)는 그때도 한 번도 묻지 않은 채 기한으로
  끝내지 않고, 그 틱에 잰 첫 답을 먼저 적용한다(1이면 다음 틱에 `timeout`). 여러 번
  재는 wait(`poll` < `seconds`)는 종전대로 늦은 패스에서 `timeout`이다. 그 틱에 잰
  답이 없으면 `timeout`이고 값에 `exit`이 없다 — 그 경우를 1로 읽지 않는다.
- `undecidable`과 `timeout`은 비-ok 결과이므로 처리하는 곳(`on`, `catch`)이 없으면
  런이 `failed`로 끝난다. 정의는 둘을 명시적으로 처리한다 — 예: `improv-worker-v2`의
  `cut-wait`·`landed-wait`는 둘 다 `chooser: user` 선택(`cut-unreachable`,
  `landed-unclear`)으로 보내 사람이 확인하거나 `held`로 마감하게 한다.
- `undecided_max`는 `probe`가 있을 때만 쓸 수 있다(정수 1 이상).
- `probe`는 명령 문자열이나 argv 목록이다. 아래 「명령 안의 값 참조」를 따른다.
- 예외는 plan 결정을 기다리는 대기 하나다: `probe`의 명령이 `claunch gate
  plan-waiting`이면, plan 패널에서 결정이 저장될 때 데몬 클럭이 깨어나 그 세션의 이
  대기만 `poll`과 무관하게 다시 잰다(claunch-1uvx5.11). 결정 저장 경로는 클럭의
  이벤트만 세우고 돌아오며(스캔 패스를 그 자리에서 돌리지 않는다), 패스가 도는 중에
  들어온 깨우기는 하나로 접혀 그 패스가 끝난 뒤 한 번만 더 돈다. 같은 런의 다른
  probe와 다른 런의 probe는 종전대로 `poll` 간격을 지킨다 — 결정이 답하는 것은 이
  게이트뿐이다.

#### seconds의 시작 입력 참조

`timeout.seconds`와 `wait.seconds`는 숫자 대신 런의 시작 입력 하나를 가리키는 식을
받는다(claunch-jzqu7.2). 예: `wait: {seconds: "$data.inputs.approval_window_s"}`.

- 형식은 `with:`의 식과 같은 `$`가 든 문자열이고, 허용하는 식은
  `"$data.inputs.<이름>"` 참조 하나다. 다른 런 데이터(`$data.<키>`), 노드 결과,
  산술·비교가 섞인 식은 컴파일 오류다.
- 컴파일 검사: 그 정의가 `inputs:`에 선언하지 않은 입력, `type: int`가 아닌 입력,
  음수이거나 숫자가 아닌 `default`를 가진 입력은 컴파일 오류다. `wait.seconds`의
  `{seconds, strategy: fibonacci, max}` 형태와 `wait.backoff`는 숫자 `seconds`만
  받는다 — 둘 다 컴파일 때 `max`를 `seconds`와 견준다.
- 평가 시점은 노드 진입 때 한 번이다. 읽은 값은 인스턴스 frame의
  `seconds_at_entry`에 남고, 기한(`deadline`·`due`), 재기동 뒤 다시 읽은 런,
  `flow_status`의 `waits[].seconds`, 결과 값의 `seconds`가 모두 그 값을 쓴다. 진입
  뒤에 입력이 바뀌어도 이미 시작된 기한은 바뀌지 않고, 다음 진입이 새 값을 읽는다.
  강제 이동(2.11)이 `timeout`을 새로 세우는 것도 진입이다.
- 진입 때 값이 음이 아닌 수가 아니면(비었다, 음수다, bool이다, 문자열이다) 선언된
  `default`를 쓰고 저널에 `seconds_fallback {node, instance, input, got, used}`를
  남긴다. `default`도 없으면 그 노드는 결과 `fail`로 끝난다 — 값의 `reason`에 입력
  이름과 받은 값이 있다. `timeout`은 본문을 시작하지 않고 `wait`는 대기를 시작하지
  않는다. 잘못된 값을 0초로 바꾸지 않는다: 0초 대기는 즉시 끝나므로, 승인 창의
  타이머라면 아무도 답하지 않은 승인이 된다. 강제 이동이 그런 `timeout`을 새로
  세우려 하면 이동을 거절한다.
- 명시적 0은 숫자로 쓴 `seconds: 0`과 같은 유효값이다. 0이 무응답 승인이 되는
  자리의 하한 검사는 그 워크플로가 맡는다.
- `check`의 `set-by-unread`(2.6)는 이 참조를 그 입력의 읽기로 센다.

#### wait backoff · park

`probe`·`checks`·`until`이 없는 타이머(`seconds`)에는 대기 길이를 런이 정하는 두 선언을
붙일 수 있다(claunch-2ybw3.3). 반복문 안에서 같은 노드가 여러 번 들어가는 재조회
대기가 대상이다.

```yaml
timer:
  wait:
    seconds: 600
    backoff: {same: "$result.dispatch.value.digest", factor: 2, max: 3000}
    park: "$result.dispatch.value.parked == true"
event: woke
```

- `backoff`: 들어갈 때마다 `same`을 평가한다. 다음 세 조건이 모두 참이면 대기 길이는
  직전 대기 × `factor`(기본 2, 1보다 커야 함)이고 `max`가 상한이다. 하나라도 거짓이면
  `seconds`다.
  - 같은 노드의 직전 대기가 자기 타이머로 끝났다. 같은 `concurrent`의 다른 갈래가 이겨
    취소됐으면 거짓이다.
  - 그 뒤 사람이 런에 입력하지 않았다. 사람의 select와 `cflow2 input --user`가
    입력이다(상태 `person_seq`).
  - `same` 값(정규화한 JSON)이 직전과 같다. null이거나 평가 오류(저널
    `wait_expr_error`)면 거짓이다.
  - 600초에 `factor: 2, max: 3000`이면 변화가 없는 구간의 대기는
    600 → 1200 → 2400 → 3000 → 3000이다.
- 대기 중에 사람이 런에 입력하면, 기본보다 긴 대기의 만료 시각이 「들어간 시각 +
  `seconds`」로 당겨진다(저널 `wait_reset`).
- 노드별 직전 대기는 상태 `wait_backoff.<노드 id>`(`key`, `seconds`, `fired`,
  `person`)에 있다.
- `park`: 들어갈 때 참이면 그 대기에는 만료 시각이 없다. 같은 `concurrent`의 다른 갈래가
  이길 때만 끝난다. 데몬이 내려가 있는 동안 그 갈래를 끝낼 사건(드라이버 터미널로
  간 메시지)을 놓쳤을 수 있다. 그래서 데몬 클럭은 기동 전에 들어간 park 대기를
  기동 뒤 첫 틱에서 한 번 끝내고(`runtime.wake_parked`, 저널 `wait_unparked`, 값
  `{unparked: "restart"}`), 드라이버에게 런이 움직였다고 알린다. 타이머가 있는
  대기(`backoff` 포함)는 재기동 뒤에도 만료 시각을 그대로 둔다.
- 둘 다 `seconds`가 있어야 하고 `probe`·`checks`·`until`과 함께 쓸 수 없다.
  `backoff`에는 `same`과 `max`(`seconds` 이상)가 있어야 한다.

#### 대기 간격 전략 (strategy: fibonacci)

choose 옵션의 `interval`과 probe·checks 대기의 `poll`은 숫자 대신 맵을 받는다
(claunch-az237.15).

```yaml
nudge:
  interval: {seconds: 600, strategy: fibonacci, max: 1800}
wait:
  probe: 'claunch gate landed-check --landing --require-clean'
  poll: {seconds: 60, strategy: fibonacci, max: 300}
```

- `strategy`는 `uniform`(기본)과 `fibonacci`다. 숫자만 쓰거나 `strategy: uniform`이면
  지금과 같다 — 셋 다 같은 IR(`interval`/`poll`에 숫자)로 컴파일된다.
- `fibonacci`: 간격은 `seconds` × 1, 1, 2, 3, 5, …이고 `max`에서 멈춘다. IR은
  `interval`/`poll`에 `seconds`를 두고 옆에 `pace`(옵션) / `poll_pace`(대기)
  `{strategy, max}`를 둔다. `max`가 있어야 하고 `seconds` 이상이어야 한다.
  `uniform`에 `max`를 주는 것, `batch` 옵션, probe 없는 대기(`seconds`만)의 `poll`에
  `fibonacci`를 쓰는 것은 컴파일 오류다.
- 단계(n)와 리셋 — `wait.backoff`와 같은 뜻으로 맞췄다:
  - choose: 같은 옵션을 연달아 택한 횟수가 n이다(상태 `window_steps`,
    `<노드 id>:<옵션>` → n). 다음 창은 마지막 택 + `interval` × fib(n)이다. 같은
    choose의 다른 옵션을 택하면(새 대기) 0으로 돌아가고 다음 창은 `seconds`다.
    보류 중인 창도 틱마다 다시 계산한다.
  - probe: 직전 poll과 같은 답이 이어진 poll 수가 n이다(대기 frame의 `poll_step`,
    `poll_key`). 비교 키는 종료 코드와 출력 끝부분(`_tail`)이고, checks는 항목별 결과
    전체다. 답이 바뀌면 n은 1이 되어 다음 poll은 `seconds` 뒤다. 매번 바뀌는 문구(시각,
    경과 초)를 내는 probe는 n이 늘지 않아 uniform과 같게 돈다 — 간격이 `seconds`보다
    짧아지는 일은 없다.
  - 사람이 런에 입력하면(사람의 select, `cflow2 input --user`) 둘 다 기본 간격으로
    돌아간다(probe는 저널 `wait_reset`, `why: person`).
- n은 런 상태(`state.json`)에 있으므로 데몬을 재기동해도 이어진다. 저널에서 다시
  계산하지 않는다.
- `flow_status`가 지금 간격을 싣는다: 옵션 항목의 `pace`·`interval_now`, 대기 항목의
  `poll_pace`·`poll_now`.
- 첫 선택·첫 poll은 지금처럼 기다리지 않는다. undecided 판정(`undecided_max`)의 횟수
  세기는 바뀌지 않는다 — 같은 판정 불가 답이 이어지는 동안 간격은 늘지만 세 번째
  답까지의 시각은 `seconds` × (0, 1, 2)로 uniform과 같다.
- improv-worker-v2가 쓴다: `await-landing`의 `nudge`(600·600·1200 s, 루프 상한 4 —
  마지막 재촉 2400 s가 uniform 600 s × 5와 같은 넘김 시점), `landed-wait`(60 s에서
  300 s까지; 24 h 최악의 poll 1440 → 291건, 최대 착지 감지 지연 60 → 300 s).
  `tests/test_cflow2_fibonacci_pace.py`가 그 수치를 잰다.

#### wait wake (메시 메시지로 일찍 끝내기)

probe·checks 대기는 `wake`를 받는다(claunch-az237.16). 드라이버 세션에 전달된 메시
메시지 가운데 조건에 맞는 것이 오면 대기의 창이 끝나기 전에 대기를 끝낸다.

```yaml
- id: landing-watch
  wait:
    probe: 'claunch gate landed-check --landing'
    poll: {seconds: 60, strategy: fibonacci, max: 300}
    seconds: {seconds: 600, strategy: fibonacci, max: 1800}
    wake: {from: [landing-owner], types: [say, ask],
           signals: [landed, rebase, remeasure, decline]}
  on:
    timeout: {continue: landing-watch-loop}
    woken: []
    undecidable: {break: landing-watch-loop}
```

- `from`: 보낸 세션. handle을 그대로 쓰거나 `landing-owner`(런의 마지막 착지 요청이
  라우팅된 세션, `state.landing_request.owner`. 라우팅 전이면 아무도 아니다),
  `parent`(드라이버의 부모)를 쓴다. `types`: 메시지 type(소문자 비교).
  `signals`: 메시지 **첫 줄**이 `landing: <신호>`일 때 그 신호(소문자 비교,
  claunch-az237.20). 셋 중 하나가 맞으면 깨운다. 셋 다 비면 컴파일 오류다
  (`signals`가 비면 차트에서 빠져 예전과 같은 차트가 된다). `signals`와 `from`이
  함께 선언되면 신호는 `from`이 가리키는 발신자의 메시에서만 인정한다 — 첫 줄이
  갈래까지 고르므로, 다른 세션이 쓴 `landing: decline`이 재작업 갈래를 열지 못하게
  하려는 것이다(`from`이 비어 있으면 신호는 지금처럼 보낸 세션을 보지 않는다,
  claunch-az237.27).
- 맞는 메시지가 오면 엔진은 대기를 woken으로 표시하고(저널 `wait_woken`: 메시지
  id·보낸 세션·type, 신호가 있으면 `signal`) probe를 다음 클럭 통과에서 한 번 더
  잰다(poll 간격과 무관). probe가 참이면 대기는 `ok`(값에 `woken`)로 끝나고, 아니면
  결과 `woken`(값 `{woken, exit, output}`)으로 끝난다. 맞지 않는 메시지(위 예의
  다른 멤버 fyi·ack)는 대기를 끝내지 않는다 — 결과가 없으므로 에이전트 선택도
  열리지 않는다.
- 신호는 본문 첫 줄에만 있다: `landing: rebase <sha>`, `landing: remeasure <sha>`,
  `landing: decline <사유>`, `landing: landed <머지 sha>`. 둘째 줄부터는 자유 문장이고
  엔진은 읽지 않는다. 정의는 `woken.signal`로 갈래를 열 수 있다
  (`$result['<대기 id>'].value.woken.signal == 'rebase'`). 신호가 없는 메시지(옛
  형식의 자유 문장)는 지금처럼 에이전트가 읽는다. 섹션 배치(공통 머리말 + 멤버별
  본문)에서는 수신 본문이 머리말로 시작하므로, 공통 머리말이 빈 배치에서만 각자의
  섹션 첫 줄이 신호가 된다.
- 전달 경로: `MeshManager`가 블록을 터미널에 타이핑한 직후 `delivered_hooks`를 부르고,
  cflow2 clock의 `mesh_delivered`가 기록한 뒤 다음 통과의 `wake_waits`가 그 세션이
  구동하는 슬롯(메인·중첩·side)마다 `runtime.mesh_wake`를 부른다. 영수증으로만 기록된
  ack 블록(타이핑하지 않은 것)은 전달이 아니므로 깨우지 않는다.
- **진입 직전에 도착한 메시지도 반영된다**(claunch-gbja0). 전달은 대기가 서 있는
  순간에만 깨우므로, 런이 답을 요청하는 스텝을 아직 끝내는 중에 도착한 메시지는
  대기보다 먼저 전달되어 깨울 대상이 없었다(2026-11-27 하루에 여섯 런이 그대로
  창을 다 쓰고 loop limit에 섰다). 이제 `wake`가 있는 대기에 **들어갈 때** 엔진이
  메시지 기록을 한 번 조회해 같은 규칙(`wake_matches`)을 적용한다 —
  `runtime.WAKE_HISTORY_FN`(데몬은 `MeshManager.wake_history`로 배선)이 세션과 창의
  시작 시각을 받아 그 뒤에 전달된 메시지를 돌려준다. 창의 시작은 **런이 마지막으로
  상태를 바꾼 시각**(`state.updated`, 이 진입의 커밋 전 값)이다. 상태에 커서를 새로
  저장하지 않는다. 조회는 전달과 **같은 술어**를 쓰므로, 그 술어가 좁아지면
  (신호를 발신자별로 받아들이는 claunch-az237.27) 두 경로가 함께 좁아진다 —
  `woken.signal`의 기록도 같다: `from`을 선언한 대기에서 `types`로 매치된 낯선
  발신자의 신호는 전달에서도 진입 조회에서도 신호로 적히지 않는다(양쪽 모두
  `_wake_signal_accepted`를 쓴다). `tests/test_cflow2_wait_wake.py`의
  `test_the_entry_lookup_accepts_what_a_delivery_accepts`가 그 경계를 세 갈래
  (낯선 신호·소유자 신호·발신자 밖 types 매치)로 잰다.
  결과는 전달 때와 같다: 저널 `wait_woken`에 `why: entry`가 붙고,
  probe를 한 번 더 잰 뒤 `ok` 또는 `woken`으로 끝난다. 창이 요청 시각이 아니라
  마지막 변경 시각이라, 에이전트가 일하는 동안 엔진이 무엇이든 커밋하면(마감·트리거
  기록 등) 그 전에 도착한 메시지는 창 밖으로 밀린다 — 이 변경이 닫는 것은 그
  간격이고, 그보다 넓은 간격은 닫지 않는다.
- 진입 조회에도 두 개의 한계가 있다. **창의 상한은 1시간이다**
  (`runtime.WAKE_ENTRY_MAX_AGE`, 3600 s): 런의 마지막 변경이 그보다 오래면 조회는 그
  값을 쓰지 않고 지금 시각에서 시작한다. 사고의 간격은 23초(도착 08:16:48, 진입
  08:17:11)이고
  요청에서 진입까지는 보통 분 단위이므로 정상 경로를 자르지 않으면서, 하루 이상 idle
  한 런이 어제의 통지를 다시 깨우는 것과 조회량을 함께 묶는다. **영수증으로 삼킨
  ack은 조회 대상이 아니다**: 전달에서 타이핑하지 않은 ack은 턴을 시작한 적이 없으므로
  대기를 끝내서도 안 된다. 그런데 영수증 행(`delivery_strategy.record_receipt`)은
  메시지 id를 남기지 않아 어느 ack이 삼켜졌는지 기록으로 복원할 수 없다. 그래서
  `MeshManager._would_be_a_receipt`는 **메시지 단위 근사**로 판정한다 — 그 타입이
  `RECEIPT_TYPES`이고 `resolve_mesh`가 그 타입 하나를 `receipt`로 처리하면 조회에서
  뺀다. 근사는 **덜 깨우는 쪽**으로 틀린다: ack이 섞인 블록은 통째로 타이핑되므로
  전달은 그 ack으로도 깨우는데, 진입 조회는 뺀다. 반대 방향(타이핑되지 않은 것으로
  깨우기)은 이 규칙으로 나오지 않는다.
- probe 대기의 `seconds`도 `{seconds, strategy: fibonacci, max}`를 받는다. 대기가
  `timeout`으로 연달아 끝난 횟수가 n-1이면 n번째 창은 `seconds` × fib(n)이다
  (600·600·1200·1800). 다른 결과로 끝나면 0으로 돌아간다(상태 `wait_seconds_steps`).
  `flow_status`의 대기 항목은 `wake`와, 표시된 뒤에는 `woken`을 싣는다.
- `on:` 핸들러가 있으면 대기는 그 핸들러 안에서 `cancelled`로 떠난다. 그래서 timeout
  에만 거는 trigger는 대기의 `leave`가 아니라 핸들러의 `enter`에 건다(위 예).
- improv-worker-v2의 쓰임(claunch-az237.20): 요청이 나간 뒤 `landing-watch-loop`가
  이 대기를 돈다. **상한이 없다** — 창이 닫히면 `timeout: {continue: …}`가 같은
  대기를 다시 열 뿐이고(`max`는 실제로 닿지 않는 10000), 리더에게 재촉을 다시
  보내지 않는다. 첫 줄 신호가 갈래(landed·rebase·remeasure·decline)를 열고, 신호가
  없는 자유 문장은 `await-landing` 선택이 읽는다. 사람에게 가는 알림은 데몬이
  낸다: `cflow2_clock.landing_wait_notices`가 요청 뒤 30분에 한 번, 그 뒤 2시간마다
  세션을 보고 있는 사람에게 카드를 올린다(런은 멈추지 않는다).

#### wait checks

`checks`는 probe 여러 개를 한 대기에서 함께 판정한다. v1 스텝의 `checklist:`를
대신한다.

```yaml
- wait:
    poll: 30
    seconds: 600
    checks:
      - {id: deployed, describe: 라이브 데몬이 이번 머지 이후에 재기동됐다,
         probe: 'uv run --no-sync python tools/deploy_check.py --branch master'}
      - {id: clean, probe: 'git diff --quiet'}
  on: {timeout: reflect-retry, undecidable: reflect-retry}
```

- 항목: `id`(이름, 대기 안에서 유일), `describe`(선택), `probe`(명령 문자열이나
  argv). `probe`·`until`과 함께 쓸 수 없다. `poll`, `seconds`, `undecided_max`는
  `probe`와 같은 의미다.
- 판정: poll마다 모든 항목을 실행한다. 모든 항목이 0이면 결과 `ok`(값
  `{checks: [...]}`, 저널 `checks_passed`). 판정 불가(0, 1이 아닌 코드)인 항목이
  하나라도 있으면 그 poll은 판정 불가로 세고, 그 밖에는 「아직」이다.
- `seconds`가 지나면 결과 `timeout`(값에 마지막 항목 상태, 저널 `checks_expired`).
- 항목마다 마지막 판정(`verdict`, `exit`, 출력 끝, `measured_at`)이
  `flow_status`의 대기 항목 `checks`에 실린다.

v1 `checklist:`의 대응:

| v1 checklist | v2 |
|---|---|
| `items[].check`(종료 코드 0이 참, 그 밖은 거짓, 실행 실패·시간 초과는 unknown) | `checks[].probe`. 1은 「아직」, 그 밖은 판정 불가로 센다 |
| `then`(모두 참이면 가는 곳) | 대기 뒤의 다음 항목(`seq`) |
| `otherwise: {after, then}` | `seconds`와 `on: {timeout: …}`(또는 감싸는 `try`의 `catch`) |
| report가 제출돼야 열림 | 대기 앞에 작업을 둔다(`seq: [작업, wait]`). 작업의 report가 끝나야 대기가 시작된다 |
| `next:` 거절(에이전트 이탈 없음) | 대기는 에이전트가 보고할 수 없는 노드다. 사람의 우회는 `abort` 뒤 재시작 |
| `checklist_passed` / `checklist_expired` 저널 | `checks_passed` / `checks_expired` |
| 같은 방문 안에서 재기동은 한 번 | 작업의 `restart`(2.2)는 인스턴스마다 한 번. 다시 시도하려면 반복으로 작업에 다시 들어간다 |
| `by:`로 사람이 표시하는 항목(`editable`) | 대응 없음. 사람이 정할 조건은 `chooser: user` 선택이나 `ask`로 쓴다 |

#### choose fields·quiet

옵션의 `fields:`는 그 옵션을 고르는 쪽이 함께 넘겨야 하는 값이다(claunch-cb3kh,
gds-job-v2의 give-up). 선택 하나에 구조화된 사유를 싣는다.

- 형식: `fields: {이름: 타입}`. 타입은 `returns`와 같다(`str`·`int`·`float`·`bool`·
  `list`·`dict`·`any`·`commit`, 끝의 `?`는 선택 필드. 선택지 필드의 `commit`은 `str`로만
  검사하고 해시로 풀지 않는다). 문자열 목록(`[a, b, c]`)은 그 값 가운데
  하나여야 하는 필드다. 빈 `fields`, 모르는 타입, `interval`과 함께 쓰는 것은 컴파일
  오류다.
- 고르기: `flow_select`의 `value`(객체)로 넘긴다. 엔진이 필수 필드·타입·목록 값과
  선언에 없는 필드를 검사하고, 틀리면 선택을 거절한다(런은 그대로). `fields`가 없는
  옵션에 `value`를 주어도 거절한다. 대시보드·CLI의 사람 선택은 `value`를 싣지 않으므로
  `fields`가 있는 옵션은 고를 수 없다.
- 읽기: 옵션의 `then` 안에서 `$picked`(넘긴 값)로 읽는다. 예:
  `then: {return: given_up, value: {reason: $picked.reason}}`. `then`이 없으면 선택의
  결과 value가 그 값이다. `flow_status`의 `choices[].options[].fields`가 선언을 싣는다.

`choose`의 `quiet: true`(`chooser: agent`에서만)는 드라이버가 스스로 고를 수 있지만
드라이버를 그리로 보내지 않는 선택이다. `ir.is_driver_node`가 드라이버 일로 세지 않으므로
그것만 있는 차트는 passive로 남고(오프닝에 flow_status 안내 없음, 사람의 선택 뒤 nudge
없음), 데몬 clock은 그 선택 때문에 「waiting on you」를 타이핑하지 않는다
(`cflow2_clock._driver_choice`). `flow_status`의 선택에 `quiet: true`가 실린다.

작업의 `standby: true`(claunch-trh9f.5)는 상시 수신 대기 작업이다 — 「사건이 없으면
턴을 끝내고 입력을 기다린다」(improv-coordinator-v2 `coordinate`). 드라이버가 보고하는
작업이므로 드라이버 일로 세지만(`ir.is_driver_node` 그대로), 그 작업만 남은 대기는
드라이버를 기다리는 대기로 보지 않는 자리가 셋이다: 데몬 clock의 재 nudge
(`cflow2_clock._renudge`, 대기 하나당 한 번 보내는 `cflow2: the run moved`), 데몬
재기동 때 idle 세션의 resume 예외(`resume.gate(require_run=True)`), 세션 reminder
(`cflow_clock._waits_on_driver`, claunch-trh9f.5.1). 표시된 작업은 coordinate와
milestone-host-v2 `woke`, milestone-scheduler-v2 `woke`·`land-woke`,
milestone-request-v2 `answered`, milestone-verify-v2 `await-check`다 — host·scheduler·request의
넷은 대기를 타이머가 끝내고 다시 돌고, `await-check`는 스케줄러의 메시만 끝낸다.
choose에는 이 키가 없다: 드라이버에게 아무것도 치지 않는 choose는 `quiet`다. 런이 실제로 움직인
알림(tick, 위임 종료)과 재기동 직전 바쁘던 세션의 resume은 그대로 간다. 값은 true/false
이고 그 밖은 컴파일 오류다. `flow_status`의 작업 행에 `standby: true`가 실린다.

재 nudge가 드라이버에게 보내는 알림이라면, 드라이버의 **부모 세션**에게는 두 알림이
간다(claunch-tb1ux). `child-stalled`: 데몬 clock이 드라이버가 같은 대기에서 idle로
`cflow2_child_stall_after`(기본 1200초, `cflow2_child_stall: false`로 끔)를 넘긴 것을
보면 대기 하나당 한 번 보낸다(`cflow2_clock._child_stall`). 시간은 그 대기에서 idle이
시작된 때부터 재고 busy 한 번이면 다시 잰다. 시작 시각은 재 nudge 기록과 같은 파일에
남아 재기동 뒤에도 이어 잰다. 열린 call을 기다리는 작업은 대기에서 빠지므로 판정은
callee 슬롯(`<scope>~c<n>`)에서 하고, standby 작업, 부모 없는 드라이버, 런의 이슈(호출
params 또는 시작 입력 `issue`)에 `decision-wait`·`hold` 라벨이 있는 경우는 보내지
않는다. `child-restarted`: 런을 가진 세션이 데몬 재기동·지연 복원·host relaunch로
돌아오면 `why: daemon_restart`, 사람의 respawn·resume이면 `why: respawn`으로 부모에게
보낸다(`daemon/child_restart.py`). hold에서 깨어난 세션은 재시작이 아니므로 보내지 않는다.

#### choose interval

옵션의 `interval: SECONDS`는 에이전트가 그 옵션을 고를 수 있는 간격이다(v1
`waiting_window`). 「모인 것을 N분마다 통합한다」를 에이전트 안의 타이머 없이 쓴다.

- `chooser: agent`인 선택에서만 쓴다(그 밖은 컴파일 오류). 값은 0보다 큰 수.
- 기록: 옵션을 실제로 택한 시각을 `state.json`의 `windows`
  (`<노드 id>:<옵션>` → 시각)에 남긴다. 슬롯의 기록이라 같은 정의의 다음 런(다음
  회차 포함)으로 넘어간다. 첫 선택은 비교할 기록이 없으므로 바로 지나간다.
- 보류: 에이전트가 마지막 선택 뒤 `interval`이 지나기 전에 그 옵션을 고르면 거절하지
  않고 보류한다. 선택 인스턴스의 `held`(`option`, `reason`, `opens_at`)를 남기고
  `select_held`를 쓴다. 응답과 `flow_status`의 `waiting_window`가 창이 열리는
  시각을 싣는다. 런의 `status`는 그대로다(사람을 기다리지 않는다).
- 보류 중: 같은 옵션을 다시 고르면 `reason`만 바꾼다(`select_held`, `updated`).
  다른 옵션을 고르면 보류를 취소하고(`hold_cancelled`) 그 옵션을 처리한다.
- 확정: `opens_at`이 지나면 시간 틱(데몬 clock, 또는 런을 바꾸는 다음 호출)이 마지막
  `reason`으로 그 옵션을 택한다(`selected`의 `by: window`). 그때 옵션의 `when`이
  거짓이면 택하지 않고 보류만 지운다(`hold_cancelled`, 사유). 데몬 clock이 옮겼으면
  드라이버를 깨운다(6.5 「wake-up」).
- 사람의 선택(`claunch cflow2 select`, 웹)은 간격을 따르지 않는다. 창 안에서 택하면
  `selected`에 `override: true`가 붙는다. 사람의 선택도 기록을 갱신한다.
- 고를 수 있는 옵션 목록의 항목에 `interval`과, 창이 닫혀 있으면
  `window_opens_at`이 실린다.
- `batch: {collection, status, size[, expire]}`(claunch-1o6az): `interval`을 가진 옵션에 붙이면
  창의 기준이 「마지막 선택」에서 「모이는 배치」로 바뀐다. `collection`에서 `status`인
  항목이 `size`건이면 창이 바로 열리고, 그보다 적으면 그중 가장 이른 항목이 그 `status`가 된
  시각(`since`; 큐 항목은 push와 `status` 변경 때 엔진이 적고, 옛 항목은 `at`) + `interval`에
  열린다. 그래서 deferred였다가 requested로 돌아온 항목은 돌아온 시각부터 잰다.
  `expire`(초, 선택)를 주면 그 `status`에 그보다 오래 머문 항목은 세지 않는다(창은 이미
  오래전에 열렸으니 이번 배치의 후보가 아니다, claunch-1o6az.1). 항목이 0건이면 기다릴 것이 없으므로 닫히지 않는다.
  보류 중에 항목이 `size`건에 닿으면 `opens_at`을 기다리지 않고 다음 시간 틱에 확정된다
  (`opens_at`은 틱마다 컬렉션에서 다시 계산한다). `batch`가 없는 옵션은 위 규칙 그대로다.
  옵션 항목에 `batch: {count, size, first_at, opens_at, opens_epoch}`가 실리고, 세션
  상단 타이머 줄(`#term-timers`)이 `batch n/size`로 보여 준다. improv-leader-v2의
  `integrate`가 쓴다(`size: 5`, `interval: 300`, `expire: 1800`) — 후속 스윕 배치(`delayed_sweep_batch_*`,
  기본 5건·300초)와 같은 규칙이다. 두 값은 워크플로 정본과 데몬 설정 기본값에 각각
  적혀 있고 `tests/test_cflow2_improv_leader.py`가 둘이 같은지 잰다.
  운전자가 아직 고르지 않은 choose에서도 batch 창이 열리면(항목이 `size`건이거나 가장 이른
  항목 + `interval`이 지났으면) 데몬 시계가 운전자에게 「the run moved」 알림을 창마다 한 번
  보낸다(`Cflow2Clock._batch_open`, claunch-1brxe). 항목이 들어와도 그 choose는 같은 대기라
  재알림(대기마다 한 번)이 이미 끝났으면 알릴 경로가 없었고, idle hold된 리더는 알림을 받아야만
  깨어난다. 같은 이유로 그 옵션에 대기 항목이 있는 choose는 `runtime.quiescent`가 아니다.

#### 명령 안의 값 참조

엔진이 실행하는 명령(작업의 `verify`, wait의 `probe`, 모니터의 `probe`)은
템플릿이 아니다. 이 문자열 안의 `${...}`는 컴파일 오류다. 명령이 런의 값을 읽어야
하면 환경 변수로 읽는다: param과 시작 입력은 `CFLOW_IN_<NAME>`(같은 이름이면 param이 우선, claunch-b847d), 최상위 `data`의 스칼라 값은
`CFLOW_DATA_<NAME>`(이름은 대문자, 영숫자 외 문자는 `_`). 작업의 `verify`와 wait·
모니터의 `probe`는 스칼라가 아닌 최상위 `data`도 JSON 텍스트로 받는다(64KB 이하,
`runtime.verify_env`·`runtime._value_env`). verify가 스칼라만 받던 때는 `bind`로 묶인
결과를 verify가 읽을 길이 없었다(claunch-6xg).
wait·모니터의 `probe`는 데몬의 시계가 실행하므로, 엔진이 `CLAUNCH_SESSION`을 런의
driver로 덮어 싣는다(driver가 없으면 scope, 관리되지 않는 런이면 빈 값). 데몬
프로세스의 `CLAUNCH_SESSION`은 데몬을 띄운 터미널의 세션 하나였고(claunch-2yiij
이후로는 비어 있다), 그 이름을 물려받은 `landed_check`는 남의 체크아웃이나 master 위의 런 cwd를 재서 착지한 tip에
판정 불가(exit 2)를 냈다(claunch-4zc51.1.4, v1은 claunch-04ru). 판정 불가가 되면
저널 `probe_undecided`에 프로브 출력의 끝부분이 함께 남는다.
같은 자리에서 probe는 그 세션의 스크래치 디렉터리도 `CLAUNCH_SCRATCH`로 받는다
(`runtime._session_scratch`; 디렉터리가 디스크에 없으면 빈 값으로 준다 — 키는 항상
있으므로 데몬 프로세스에 남은 값이 상속되지 않는다, claunch-6i9b3.1).
데몬에는 세션별 스크래치가 없어서, `$CLAUNCH_SCRATCH`를 부르는 프로브
(improv-worker-v2의 tests-wait)가 빈 값으로 전개되고 게이트가 아무 설명 없이
판정 불가(2)를 내던 자리다 — 세 번(90초)이면 회차가 `tests-cannot-tell`로 갔다
(claunch-6i9b3). 세션 환경을 통째로 넘기지 않고 이 한 변수만 준다: 프로브가
약속되지 않은 값에 기대면 다음 세션에서 다른 자리가 깨진다.
예: improv-worker-v2의 착지 대기는 값 없는 `--landing`으로 `landed_check`가
`CFLOW_DATA_LANDING`을 직접 읽게 한다. 셸이 하는 `$VAR` 전개는
엔진이 값을 끼워 넣는 것이 아니므로 허용된다. 단 문자열 명령은 Windows에서
cmd.exe가 실행하므로 `$VAR`가 전개되지 않는다 — 이식성이 필요하면 명령이 환경을
직접 읽거나 argv 형태를 쓴다. argv 명령(작업의 `verify`, wait·모니터의 `probe`,
컬렉션 `watch.probe`)은 셸 없이 실행되므로 엔진이 각 항목 안의 `$CFLOW_<NAME>`을
그 명령의 환경 값으로 바꾼다(없으면 빈 문자열, `runtime.expand_argv`). 값은 그
항목 하나 안에 머물고 명령으로 해석되지 않는다. `CFLOW_`로 시작하지 않는 이름
(`$HOME` 등)은 그대로 둔다(claunch-yq80p.14). 이름은 `$` 뒤의 영숫자와 `_`가
이어지는 데까지다(`$CFLOW_A.b`의 이름은 `CFLOW_A`). `${CFLOW_A}` 형태는 바꾸지 않는다
— 컴파일러가 명령 안의 `${...}`를 거절한다. 값이 `-`로 시작하면 받는 프로그램이
옵션으로 읽을 수 있다. 값의 형식이 정해져 있지 않으면 프로그램이 받는 경우 `--`
뒤에 두거나, 그 필드의 형식(커밋 sha 등)을 쓰는 쪽에서 보장한다. 근거: 렌더한 값을 셸 문자열에
붙이면 값(`x || true` 등)이 명령이 되어 verify를 우회할 수 있다(리뷰 E1).

### 2.4 식(expression)

`cond.if`, `loop.while`, `choose.options.*.when`, `foreach.in`, `with` 값에 쓰는
식이다. 실행은 엔진 안의 해석기가 하고, 파이썬 `eval`을 쓰지 않는다.

- 값: 문자열, 정수, 실수, `true`/`false`/`null`, 목록 `[…]`
- 참조: `$params.x`, `$data.x.y`, `$prev`, `$item`, `$result.<node>`,
  `$visits.<node>`, `$caps.<capability>`. 시작 입력은 `$data.inputs.<name>`
  (프롬프트에서는 `${data.inputs.<name>}`)
- 연산: `== != < <= > >=`, `in`, `not in`, `and`, `or`, `not`, 괄호
- 함수: `len(x)`, `empty(x)`, `guide(name)`(질문 형식의 작성 지침, 2.10),
  `now()`(현재 UTC 시각)

### 2.5 fragments, rules, include

```yaml
include: [improv-common]             # v2/improv-common.yaml 의 fragments·rules·procedures
fragments:
  beads-common: |
    ── beads(br) 규칙 — 공통 ──
    …
rules:
  no-master-merge:
    text: 워커는 master를 직접 머지하지 않는다.
    why: 2026-09-20 claunch-97knp …
    deliver: [branch-setup, commit, integration-request]   # 또는 all
    effect: {deny: git.merge, target: master}
```

- fragment 안에서 다른 fragment를 참조할 수 있다. 순환은 컴파일 오류다.
- 규칙의 `text`는 `deliver`에 적힌 작업의 프롬프트 끝에 붙는다. `why`는 기본
  페이로드에 싣지 않고 `rule` 조회로 읽는다.
- 규칙의 `effect`는 정적 명세 검사에 들어간다(8절).
- 규칙에 `when: <식>`을 주면 조건부 규칙이다(claunch-cetzf.1). 식은 컴파일 때
  문법을 검사한다. 조건부 규칙의 `text`는 컴파일 때 프롬프트에 붙이지 않고,
  노드의 `rules` 목록에만 남는다. 런타임이 프롬프트를 읽을 때마다(`flow_status`의
  작업, 위임 brief, ask의 `task_prompt`, 리마인더) 그 런의 환경으로 식을
  평가해 참이면 규칙 머리글 아래에 덧붙인다. 그래서 사람이 시작 입력을 바꾸면
  다음 읽기부터 바뀐 규칙이 보인다. 식을 평가할 수 없으면 규칙을 붙인다.
  `flow_status`의 작업 `rules` 항목에는 조건부 규칙마다 `when`과 `active`가
  실린다. 위임 brief의 `rules`에는 지금 참인 규칙만 실린다.
  조건부 규칙의 `effect`가 어떤 작업의 선언된 효과와 겹치면 검사는 오류 대신
  경고 `never-effect-when`을 낸다(조건이 거짓인 런에서는 허용되는 효과다).

  ```yaml
  rules:
    branch-on-main:
      when: "$data.inputs.allow_work_on_main == true"
      text: 새 브랜치를 만들지 않고 master에서 작업한다.
      deliver: [branch-setup]
    no-master-commit:
      when: "$result['branch-setup'].value.mode != 'main'"
      text: master 체크아웃에서 커밋하지 않는다.
      deliver: [commit]
  ```
- `include`는 정의 이름만 받는다(1절).
- `include`는 포함한 파일의 `collections`와 `sides`도 가져온다. 그 파일의
  프로시저가 자기 컬렉션에 쓰거나 side 런을 읽기 때문이다(예: `improv-worker-v2`의
  `land`가 `signals`에 쓴다). 포함하는 파일이 같은 이름을 선언하면 그 선언이
  쓰인다. 같은 이름을 여러 포함 파일이 선언하면 먼저 포함된 것이 쓰인다(2.7
  「include로 따라오는 컬렉션」과 같은 규칙).

#### 2.5.1 프롬프트 팩 절 참조 `${pack:<팩>#<절>}` (claunch-5flfc)

정책 문구는 프롬프트 팩(`src/claude_launcher/prompt_packs/*.md`)의 절에 한 번 쓰고,
그 정책이 필요한 스텝은 절을 id로 참조한다. 컴파일러가 그 절의 문구를 스텝 문구에
복사해 넣는다. 스텝에는 명령과 게이트 조건만 남기고 정책 문구는 팩 절에 둔다.

절 id는 팩의 제목 줄 끝에 `{#id}`로 선언한다(pandoc·markdown-it-attrs의 제목 속성
표기). id 문자는 팩 id와 같다(소문자, 숫자, `-`).

```markdown
### 브라우저 하네스는 착지 게이트를 정하지 않는다 {#browser-post-landing}

착지 경로는 하네스를 기다리지 않는다. …
```

```yaml
nodes:
  targeted-test:
    prompt: |
      표적 테스트를 돌린다.
      ${pack:test-policy#browser-post-landing}
    verify: "uv run --no-sync python tools/changed_tests.py"
```

- 참조는 `${frag:}`를 쓸 수 있는 자리 어디에나 쓴다: 작업의 `prompt`, `choose`의
  `prompt`, fragment 본문(포함한 파일의 fragment 포함).
- 인라인되는 문구는 제목 줄부터 같은 수준이나 더 높은 수준의 다음 제목 직전까지다.
  제목 줄이 포함되고, 그 안의 하위 절(더 낮은 수준의 제목)도 포함된다. 복사된 문구의
  제목 줄에서는 `{#id}`가 지워진다. 끝의 빈 줄은 지운다. 코드 펜스(```` ``` ````,
  `~~~`) 안의 `#` 줄은 제목으로 세지 않는다. 제목 줄을 포함하는 이유: 이 저장소의
  팩 제목은 규칙 자체를 문장으로 적는 경우가 많다(예: 위 예시).
- 팩을 찾는 순서는 프롬프트 팩 로더(`prompt_packs.pack_copy`)와 같다: 워크스페이스의
  `.claunch/prompts/<팩>.md`, 없으면 claunch가 배포하는 팩. 워크스페이스는 v2 프로젝트
  레이어와 같은 cwd다(`layers.pack_dirs`).
- 팩 절은 그대로 복사되는 텍스트다. 절 안의 `${frag:}`·`${pack:}`는 컴파일 오류다.
  그 밖의 `${...}`는 다른 프롬프트 문구와 같이 렌더 시점에 값 참조로 읽힌다(평가가
  실패하면 적힌 그대로 남는다).
- 컴파일 오류(워크플로 파일과 참조가 든 키의 줄을 적는다):
  - `#<절>`이 없는 참조: `t.yaml:4: ${pack:test-policy} names no section: …`.
    팩 전체 인라인은 지원하지 않는다.
  - 없는 팩: `unknown prompt pack 'x' in ${pack:x#y} …`
  - 없는 절: `prompt pack 'x' has no section 'y' (section ids: …)`
  - 팩 안에서 같은 id가 두 번 선언되었거나 id 문자가 잘못된 경우:
    `${pack:x#y}: x.md:<줄>: section id 'y' is already declared at line <줄>`
  - 절 안의 참조: `… contains ${pack:…}; a pack section is literal text`
- 컴파일된 차트의 `meta.packs`에 참조마다 `{"source": "workspace"|"package",
  "text_id": …}`가 남는다. `text_id`는 복사된 문구의 digest이고 오프닝의 팩 머리글
  `text id:`와 같은 함수(`prompt_packs.text_id`)로 계산한다. 작업의 `text_id`도
  인라인 뒤의 문구로 계산하므로 팩 절을 고치면 함께 바뀐다.
- 컴파일 캐시(`layers._COMPILED`)의 키인 `layer_stamp`가 두 팩 디렉터리의 `*.md`
  stat을 포함한다(`layers.pack_stamp`). 그래서 팩을 고치면 다음 로드가 다시
  컴파일한다. 정의 목록 캐시(`cflow2_web._stamp`)도 같은 값을 포함한다.
- 데몬이 기동 때 고정하는 패키지 레이어(`layers.pin_package`)는 워크플로 yaml과
  함께 claunch가 배포하는 팩(`prompt_packs/*.md`)을 고정 사본의 `prompt_packs/`에
  복사한다. 고정 뒤의 `${pack:}`는 배포 팩을 그 사본에서 읽는다
  (`layers.shipped_pack_dir`). 그래서 디스크의 팩 절을 고치거나 절 id를 지워도 데몬
  재기동 전까지 고정된 정의의 문구는 바뀌지 않는다. 워크스페이스의
  `.claunch/prompts` 사본은 고정하지 않는다(프로젝트 레이어 yaml과 같다).
  `layers.package_drift`·`drift_of`는 디스크의 배포 팩이 고정 뒤 바뀐 것을
  `prompt_packs/<팩>.md`로 보고하고, 정의마다 자기가 인라인한 팩만 보고한다.
- 같은 팩이 세션 오프닝에도 실리면 인라인된 절은 두 번 전달된다. 엔진은 이 중복을
  지우지 않는다. 처리 규칙:
  - 스텝에 복사된 절이 그 스텝에서 적용되는 문구다. 고정 사본에서 왔으므로 세션이
    시작할 때 읽은 오프닝의 팩과 판이 다를 수 있고, 다르면 스텝의 문구를 따른다.
    팩 본문의 머리말이 이 규칙을 적는다(`test-policy`의 「스텝에 복사되는 절」).
  - 스텝 문구는 자기가 인라인한 절을 팩에서 다시 읽으라고 하지 않는다. 팩을
    `prompt_pack`으로 읽으라는 안내는 인라인하지 않은 절이 필요할 때만 쓰고, 그
    절의 이름을 적는다. 세션이 그 안내로 팩 전체를 읽으면 인라인된 절도 함께 받는다.
    그 중복은 이 규칙이 막지 않는다.
  - 팩 본문의 제목 줄 끝 `{#id}`는 오프닝과 `prompt_pack` 도구의 본문에 그대로
    보인다. 스텝 문구가 절을 id로 가리키면 독자는 이 표식으로 팩의 해당 절을 찾는다.
- 워크플로 문구에 정책 수치를 직접 적지 않는다. `tests/test_cflow2_policy_numbers.py`가
  배포 v2 워크플로에서 `test-policy`의 수치(표적 실행 예산과 그 안의 예약 시간, 표본
  비율, 하네스 대기 예산)를 그 이름과 함께 적은 줄을 찾으면 실패하고, 대신 인라인할
  절 id를 알려 준다.

### 2.6 시작 입력(inputs)

정의는 런을 시작하는 사람이 채울 입력을 형식과 함께 선언할 수 있다. 새 세션 폼과
spawn 모달은 이 선언으로 입력 칸을 그리고, 데몬은 같은 선언으로 값을 검사한다.
구현은 `src/claude_launcher/cflow2/inputs.py`다.

```yaml
inputs:
  goal:       {type: text, label: 목표, required: true, help: …, placeholder: …}
  issue:      {type: string, default: ""}
  rounds:     {type: int, default: 3}
  dry_run:    {type: bool}
  mode:       {type: enum, choices: [full, quick], default: full}
  scope:      {type: list}
  invariants: {type: invariants}
  acceptance: {type: acceptance}
```

| type | 값 | 폼의 칸 |
|---|---|---|
| `string` | 한 줄 문자열 | 한 줄 입력 |
| `text` | 여러 줄 문자열 | textarea |
| `int` | 정수 | 숫자 입력 |
| `bool` | `true`/`false` | 체크박스 |
| `enum` | `choices` 중 하나 | 선택 목록 |
| `list` | 문자열 목록 | 행 추가·삭제 |
| `invariants` | `[{text, probe?}]` | 행마다 문장과 probe 명령 |
| `acceptance` | `[{text, probe?}]` | 행마다 문장과 probe 명령 |

- 선언 키: `type`(기본 `string`), `label`, `help`, `required`(기본 false),
  `default`, `choices`(`enum`만), `placeholder`, `precheck`, `set_by`(아래
  「시작 뒤에 채우는 입력」), `options`(`string`만, 아래 「목록에서 고르는 입력」),
  `group`, `wide`(아래 「폼의 묶음」), `round_reset`, `lock`(아래 「회차 리셋과
  잠금」). 이름은 식별자 규칙을 따른다.
  모르는 type, type과 맞지 않는 `default`, `enum`이 아닌 입력의 `choices`는
  컴파일 오류다.

#### 폼의 묶음(`group`·`wide`)

두 키는 폼을 그리는 방식만 정한다. 값 검사와 런의 동작에는 닿지 않는다.

- `group`: 같은 값을 가진 입력들이 그 값을 제목으로 하는 한 블록에 모인다.
  블록은 폼 전체의 두 열 격자와 별개인 자기 격자를 쓰므로, 한 블록의 행들은
  서로 같은 줄에 서고 다른 블록의 행과 짝지어지지 않는다. 그룹의 입력은 그
  그룹이 처음 선언된 자리에 함께 놓인다. 값은 비어 있지 않은 문자열이어야
  하고, 아니면 컴파일 오류다.
- `wide: true`: 그 행이 블록의 두 열을 다 쓴다. `text`·`list`·`invariants`·
  `acceptance`는 선언과 무관하게 이미 그렇다. 그룹의 스위치처럼 블록의 다른
  칸 전체에 걸리는 입력에 쓴다.

improv-worker-v2는 `코딩 승인`(require_coding_approval), `착지 승인`
(require_merge_approval — 착지 요청 직전 사용자 승인 게이트, claunch-boxug),
`리뷰어`(reviewer_route), `라우팅`(session_routing·delegate_route), `PR`(force_pr·force_no_pr·auto_merge) 다섯 블록을 두고, `session_routing`이
`wide`다. 블록의 입력이 하나여도 그 입력은 자기 블록을 갖는다 — 종전에는
무그룹이던 `require_coding_approval`이 회차 상한(`max_rounds`)과 한 블록에
짝지어 섰다(claunch-kzun2).

- 값 검사(`inputs.normalize`): 폼·CLI에서 온 문자열을 type으로 바꾼다(`int`,
  `bool`의 `true/false/yes/no/1/0`, `list`는 줄바꿈 또는 쉼표로 나눔,
  `invariants`·`acceptance`는 JSON 목록 또는 한 줄에 문장 하나). 비었거나 없는
  값은 `default`를, 없으면 형식의 빈 값(`null`, `[]`, `false`)을 쓴다. 필수 입력은
  `null`, 빈 문자열, 빈 목록으로 채워지지 않는다. 선언에 없는 이름은 거절한다.
  오류는 입력 이름별로 모아 돌려준다.
- 런에 싣기(`inputs.apply`): 런타임이 시작할 때 차트에 적용하고 그 결과를
  `chart.json`으로 저장하므로 스냅샷이 시작 입력을 기록한다.
  - 모든 값이 `data.inputs`에 실린다. 프롬프트는 `${data.inputs.goal}`로 읽는다.
  - `invariants`의 항목마다 규칙 `input-invariant-<n>`이 생긴다(`why`: user-declared
    invariant, 모든 작업에 전달). `probe`가 있는 항목은 같은 이름의 `always`
    모니터도 된다: probe의 종료 코드 0이 지켜짐이고, 어기면 런이 멈춘다
    (`on_violation: halt`, 300초마다).
  - `acceptance` 항목은 `spec.acceptance`(`[{id, input, text, probe}]`)에 실린다.
    런타임은 런이 `ok`로 끝나기 직전에 probe가 있는 항목을 실행해 종료 코드 0을
    충족으로 본다. 모든 항목은 규칙 `input-acceptance` 하나로 모든 작업에
    전달되므로, probe가 없는 항목은 마지막 작업의 프롬프트에서 에이전트가 스스로
    대조한다.
  - probe는 사람이 입력한 셸 명령이며 적힌 그대로 실행한다. 런의 값을 끼워 넣지
    않는다(2.3 「명령 안의 값 참조」).
- 전달 경로:
  - `GET /api/cflow/workflows`의 v2 항목과 `GET /api/cflow2/definition`이
    `inputs`(선언 목록)를 싣는다.
  - 새 세션(`POST /api/sessions`), spawn(`POST /api/sessions/<부모>/children`),
    대시보드 시작(`POST /api/cflow/start`)은 본문 `cflow_inputs`(객체)를 받는다.
    검사에 실패하면 400과 함께 `errors: {이름: 이유}`를 돌려준다. v2가 아닌
    워크플로에 `cflow_inputs`를 보내면 거절한다.
  - MCP `spawn` 도구(`mesh_mcp.py`)의 `cflow_inputs`, CLI `claunch new-session`·
    `claunch spawn`의 `--input NAME=VALUE`(반복 가능, 같은 이름을 두 번 쓰면 목록)와
    `--inputs-file PATH.json`, `--wizard`는 선언된 입력을 한 줄씩 묻는다.

#### 시작 뒤에 쓰는 입력(set_by)

시작 입력은 런이 만들어질 때 한 번 기록된다. 선언의 `set_by`가 시작 뒤에 그
입력을 쓸 수 있는 쪽을 정한다. 값은 둘이고 함께 둘 수 있다.

- `agent`: 런의 드라이버가 비어 있는 입력을 한 번 채운다(claunch-7d4nt). 시작 때
  비워 둔 값을 나중에 사용자나 부모가 정해 주었을 때를 위한 것이다.
  improv-worker-v2의 `inputs.issue`가 그 예다: 이슈를 비워 두고 시작한 런에 뒤늦게
  시작 이슈가 지정되면 에이전트가 그 id를 채운다. 런이 진행 중에 스스로 정한
  값(예: 회차가 확정한 이슈)은 시작 입력이 아니며, 워크플로가 `bind`로 다른
  `$data` 이름에 기록한다. 그 값을 `inputs`로 옮겨 적는 경로는 두지 않는다.
- `user`: 사람이 런 도중에 값을 바꾼다(claunch-umq1f). 현재 값이 있어도 덮어쓴다.
  improv-worker-v2의 `require_coding_approval`과 `max_rounds`가 그 예다: 일감마다
  `coding-approval-check`가, 회차마다 회차 루프의 `while`이 그 값을 다시 읽으므로,
  사람이 런 도중에 승인 게이트를 켜면 다음 일감부터 승인을 기다린다.
  `reviewer_route`도 같다(10b). required 입력은 빈 값으로
  비울 수 없다 — `' , '`처럼 빈 항목만 준 list도 비우는 값으로 본다.

```yaml
inputs:
  issue: {type: string, default: "", set_by: [agent]}
  require_coding_approval: {type: bool, default: false, set_by: [user]}
```

- `set_by`가 없는 입력은 시작 뒤에 바꿀 수 없다. `agent`를 둘 수 있는 type은
  `string`, `text`, `int`, `enum`, `list`다. `bool`은 빈 값이 없으므로(채우지 않은
  값이 `false`다) 「비어 있을 때 한 번」 규칙이 성립하지 않는다. `user`는 그 다섯에
  `bool`을 더한다. `invariants`·`acceptance`는 시작할 때 규칙과 모니터로 접히므로
  시작 뒤 쓰기가 그것을 다시 만들지 못하고, 어느 쪽도 둘 수 없다. 허용되지 않는
  type에 `set_by`를 쓰면 컴파일 오류다.
- 쓰기 도구와 호출자:
  - `agent`: MCP `flow_input`(`name`, `value`, `scope`/`cwd`/`side`는 다른 `flow_*`
    도구와 같다)과 CLI `claunch cflow2 input <이름> <값> [--json-value] [-t 슬롯]`.
    호출자는 런의 드라이버여야 한다(`runtime.may_drive`, 다른 `flow_*` 도구와 같은
    판정). 멈춘(halt) 런과 끝난 런은 거절한다.
  - `user`: CLI `claunch cflow2 input <이름> <값> --user`, 웹 런 페이지의 inputs
    블록(`set_by`에 `user`가 있는 입력마다 편집기가 붙는다: `bool`은 체크박스,
    `enum`은 목록, 그 밖은 입력란), 데몬 `POST /api/cflow2/input`(본문 `cwd`,
    `scope`, `name`, `value`). CLI는 다른 사람용 명령처럼 그 런을 운전하는 세션의
    셸에서 실행하면 거절한다. 멈춘 런에도 쓸 수 있고(아무것도 진행시키지 않는다),
    끝난 런은 거절한다. 쓰고 나면 드라이버 세션에 새 값을 알리는 한 줄이 타이핑된다.
    MCP에는 이 경로가 없다 — 에이전트가 사람이 켠 승인 게이트를 끌 수 없게 한다.
  - `set_by: [user]`만 선언한 입력(`inputs.user_only`)은 관리 세션이 `user` 경로로
    바꾸지 못한다(claunch-yunqs). 판정 근거는 요청이 스스로 밝힌 세션이다:
    `POST /api/cflow2/input`은 헤더 `X-Claunch-Actor`의 `agent:<세션>`(관리 세션
    셸의 `daemon_client`가 보낸다) 또는 헤더 `X-Claunch-Session`의 세션(MCP를 잃은
    에이전트의 직접 HTTP 호출이 보낸다)이고, 두 헤더가 함께 와서 다르면
    `X-Claunch-Actor`를 따른다(`actors.for_request`, claunch-lgpaw). 바디는 판정에
    쓰지 않는다. CLI `--user`는 셸의 `CLAUNCH_SESSION`이다. 그
    세션이 런 드라이버의 부모(`runtime.gate_authority`가 `parent`)면 허용한다.
    `set_by`에 `agent`도 있는 입력은 지금처럼 어느 호출자에게나 `user` 경로가
    열려 있다. 이 검사는 선언을 읽을 뿐 증명하지 않는다: 두 헤더 없이 보낸 요청과
    `CLAUNCH_SESSION`을 지운 셸은 사람으로 판정된다(데몬 재기동 게이트와 같은
    한계, AGENTS.md).
  - 셋 모두 엔진 함수 `runtime.set_input` 하나를 부른다(`caller` agent/user, 관리
    세션이 밝힌 이름은 `agent`).
- `agent`의 덮어쓰기 금지: 현재 값이 비어 있을 때(`null`, 빈 문자열, 빈 목록)만
  쓴다. 값이 있으면 거절하고 오류에 현재 값을 싣는다. 시작할 때 데몬이 넣은 Board
  이슈도 이 규칙으로 보호된다. `default`가 비어 있지 않은 입력은 시작 때 그 값을
  가지므로 `agent`가 쓸 수 없다(검사 경고 `set-by-default`). `required: true`인
  입력도 시작 때 반드시 채워지므로 같다(검사 경고 `set-by-required`). 두 경고는
  `user`에는 해당하지 않는다.
- `user`의 빈 값: 빈 값은 그 입력을 비운다(type의 빈 값 — `null`, 빈 목록; `bool`의
  빈 표기는 `false`). `required: true`인 입력은 비울 수 없다.
- 둘을 함께 두는 입력도 있다. improv-worker-v2의 `relation`(claunch-7l7z7)이 그
  예다: `set_by: [user, agent]`에 `default`가 없어 런은 빈 값으로 시작하고, 목표
  수립이 작업 성격을 보고 한 번 쓴다(기본 independent, 부모 브랜치 위의 후속
  수정만 stacked). 사람은 run panel에서 언제든 덮어쓴다. 생성자(조율자·부모)가
  `cflow_inputs`로 값을 실어 주면 시작 때 이미 차 있으므로 에이전트의 쓰기는
  일어나지 않는다 — 에이전트가 그 거절(`already holds …; it is written only while
  empty`)을 오류로 다루지 않는 것이 이 형태의 계약이다. 값이 빈 채 그 값을 읽는
  자리에 닿으면 정의가 정한 뜻으로 읽고(여기서는 independent) 그 사실을
  저널·보고에 남긴다.
  런 밖에서 같은 값을 읽는 자리도 있다: spawn의 체크아웃 base 파생
  (`spawn.stack_base`, claunch-7l7z7)은 `relation: stacked`가 실려 있을 때만
  부모 브랜치를 base로 삼는다. 빈 relation으로 세운 자식은 트렁크에서 잘리고
  트리 기록에 base가 없다 — 그 런이 목표 수립에서 stacked를 쓰면 체크아웃은
  트렁크 컷인데 착지 기준은 부모 브랜치가 된다. 스택이 필요하면 부르는 쪽이
  `cflow_inputs: {relation: stacked}`를 실어야 한다.
- 변경의 영향(claunch-cetzf.1): `inputs.dependencies(chart)`가 입력마다 그 값을
  읽는 규칙(`text`·`when`)과 노드(프롬프트·`done_when`·식 등 노드의 모든 문자열
  속성에서 `data.inputs.<이름>`·`$inputs.<이름>`을 찾는다)를 모은다.
  `claunch cflow2 validate`가 이 표를 출력하고, `set_by`를 선언했는데 아무 노드·
  규칙도 읽지 않는 입력에는 검사 경고 `set-by-unread`를 낸다. `set_input`은 쓰기
  전후의 데이터로 조건부 규칙(2.5 `when`)을 평가해 켜지거나 꺼진 규칙과, 그 입력을
  읽는 열린 작업을 `input_impact`로 저널에 남기고 반환 페이로드에 싣는다. 사람의
  변경 뒤 드라이버에 타이핑되는 한 줄에는 이 영향이 「입력 변경의 영향」 블록으로
  붙는다(`inputs.format_impact`; 켜진 규칙은 본문까지). 이후의 `flow_status`·위임
  brief·리마인더는 새 값으로 프롬프트와 조건부 규칙을 다시 렌더한다.
- 값 검사는 시작 입력과 같다(`inputs.settle`이 `inputs.normalize`와 같은 형식
  변환과 `enum` 검사를 쓴다). `agent`는 빈 값을 쓰지 않는다. 그 입력을 읽는
  `input_constraints`는 새 값을 넣은 전체 입력으로 다시 평가해 어기면 거절한다.
- 쓰는 자리는 `data.inputs.<선언된 이름>` 하나다. 도구는 그 밖의 `$data` 경로를
  쓰지 않는다. 반대로 노드는 `data.inputs`를 쓰지 않는다: `bind: inputs`와 최상위
  `data:`의 `inputs` 키는 컴파일 오류다.
- 저널: `input_set {name, value, by, was}`(`by`는 쓴 세션, 사람이 쓰면 `user`;
  `was`는 이전 값).
- 쓴 값은 `data.inputs.<이름>`에 들어간다. 그 뒤에 렌더링되는 프롬프트의
  `${data.inputs.<이름>}`, 그 뒤에 평가되는 가드, `flow_status`·`claunch cflow2
  status`·웹의 `inputs`가 새 값을 보인다. 이미 지난 가드는 다시 평가되지 않는다.
  `chart.json` 스냅샷은 시작 때 값 그대로다. 다음 회차(2.1 recur)는 런 상태의
  `data.inputs`를 이어받는다.

#### 프롬프트 안의 선언 참조(`{{...}}`, claunch-az237.34)

같은 사실을 선언과 프롬프트 문장이 각자 적으면, 선언이 바뀌는 날 문장이 낡는다
(`improv-child-spawn-v2`의 「relation 생략 시 기본값은 stacked」는 `default:
stacked`를 복사한 것이었고, 그 기본값을 없앤 claunch-7l7z7이 문장을 손으로 고쳐야
했다). 그래서 선언값이 필요한 자리는 문장에 직접 쓰지 않고 참조로 쓴다.

```
{{inputs.<이름>.<필드>}}     워크플로의 시작 입력
{{params.<이름>.<필드>}}     그 작업이 있는 scope의 프로시저 파라미터
```

- 필드: `inputs`는 `type`, `default`, `required`, `choices`, `set_by`, `label`,
  `help`, `placeholder`, `group`, `wide`; `params`는 `type`, `default`,
  `required`, `description`. 값은 그대로의 글로 렌더한다 — 문자열은 적힌 대로,
  `bool`은 `true`/`false`, 숫자는 숫자, 목록은 쉼표로 이어 붙이고, 선언되지 않은
  값(`default` 없음)은 `없음`이다.
- 치환은 컴파일 시점(`frontend.compile_text`)에 한다. 대상은 태스크의 `prompt`·
  `done_when`, `ask`·`choose`의 `prompt`, 규칙의 `text`다. 치환 뒤 `text_id`는
  새 문장으로 다시 계산한다.
- 런타임 값(`${data.inputs.x}`, `${result[...]}`)과 섞이지 않는다. 참조가 읽는
  것은 **컴파일 시점에 아는 선언값**뿐이다.
- 선언되지 않은 이름·필드, 그리고 치환되고 남은 `{{...}}`는 컴파일 오류다.
  컴파일을 지나지 않은 차트에서는 검사가 같은 자리를 `unresolved-decl-ref`로 낸다.
- 참조로 바꾸지 않은 산문은 검사 `input-prose-drift`가 같은 줄에서 본다: 한 줄이
  선언 이름 하나를 부르고 `기본값은 X`·`생략하면 X`·`set_by ...`로 선언과 다른
  ASCII 값을 적으면 오류다. 이 검사가 잡지 못하는 것은 한국어 서술로 적은 값,
  줄이 바뀐 문장, 참조로 바꾸지 않고 남긴 산문이다 — 초록은 「드리프트가 없다」가
  아니라 「같은 줄의 ASCII 값이 어긋나지 않았다」로 읽어야 한다.

#### 정의별 시작 입력 선언 (yaml에서 생성)

정의 파일의 `inputs:` 선언을 yaml에서 그대로 옮긴 표다(claunch-az237.34). 고칠 때는
yaml을 고치고 `uv run --no-sync python tools/sync_input_docs.py`를 돌린다 — 표를
손으로 고치면 `tools/sync_input_docs.py --check`가 드리프트로 잡는다(`tools/
sync_project_layer.py`가 쓰는 방식과 같다). 생성기는 이 표 블록만 다시 쓰며 문서의
다른 절은 건드리지 않는다.

<!-- begin: generated input declarations (tools/sync_input_docs.py) -->

| 정의 | 입력 | type | required | default | set_by |
|---|---|---|---|---|---|
| gds-job-v2 | idle_seconds | int |  | 600 | - |
| gds-job-v2 | deadline_seconds | int |  | 8100 | - |
| gds-job-v2 | finish_idle_seconds | int |  | 60 | - |
| gds-operator-v2 | operator | string | true | - | - |
| gds-operator-v2 | gds6_url | string |  | `http://localhost:8888` | - |
| improv-coordinator-picker-v2 | goal | text |  | "" | - |
| improv-coordinator-picker-v2 | issue | string |  | "" | agent |
| improv-coordinator-picker-v2 | board | string |  | "" | agent |
| improv-coordinator-picker-v2 | scope | list |  | - | - |
| improv-coordinator-picker-v2 | invariants | invariants |  | - | - |
| improv-coordinator-picker-v2 | acceptance | acceptance |  | - | - |
| improv-coordinator-v2 | goal | text |  | "" | - |
| improv-coordinator-v2 | issue | string |  | "" | agent |
| improv-coordinator-v2 | scope | list |  | - | - |
| improv-coordinator-v2 | invariants | invariants |  | - | - |
| improv-coordinator-v2 | acceptance | acceptance |  | - | - |
| improv-leader-v2 | restart_live | bool |  | true | - |
| improv-leader-v2 | remote_sync | enum: False, pr, all |  | `pr` | user |
| improv-leader-v2 | emergency_merge | bool |  | false | user |
| improv-leader-v2 | use_preview_test | bool |  | true | user |
| improv-retrospection-v2 | since | string |  | `7d` | - |
| improv-retrospection-v2 | until | string |  | "" | - |
| improv-retrospection-v2 | workflow | string |  | `improv-worker-v2` | - |
| improv-retrospection-v2 | workspace | string |  | "" | - |
| improv-retrospection-v2 | max_round_minutes | int |  | 480 | - |
| improv-worker-v2 | goal | text |  | "" | - |
| improv-worker-v2 | issue | string |  | "" | agent |
| improv-worker-v2 | start_at | enum: full, landing |  | `full` | - |
| improv-worker-v2 | round_mode | enum: auto, coding, design, investigation |  | `auto` | user |
| improv-worker-v2 | scope | list |  | - | - |
| improv-worker-v2 | invariants | invariants |  | - | - |
| improv-worker-v2 | acceptance | acceptance |  | - | - |
| improv-worker-v2 | max_rounds | int |  | - | user |
| improv-worker-v2 | require_coding_approval | bool |  | false | user |
| improv-worker-v2 | require_merge_approval | bool |  | false | user |
| improv-worker-v2 | allow_work_on_main | bool |  | false | user |
| improv-worker-v2 | require_plan_closure | bool |  | false | user |
| improv-worker-v2 | force_pr | bool |  | - | - |
| improv-worker-v2 | force_no_pr | bool |  | - | - |
| improv-worker-v2 | auto_merge | bool |  | true | user |
| improv-worker-v2 | relation | enum: stacked, independent |  | - | user, agent |
| improv-worker-v2 | reviewer_route | string |  | "" | user |
| improv-worker-v2 | initial_reviewer | bool |  | false | user |
| improv-worker-v2 | session_routing | bool |  | false | user |
| improv-worker-v2 | parallel_fork | bool |  | false | user |
| improv-worker-v2 | delegate_route | string |  | "" | user |
| improv-worker-v2 | simulation | enum: off, advisory, required |  | `off` | user |
| improv-worker-v2 | knowledge_recall | bool |  | false | user |
| improv-worker-v2 | knowledge_record | bool |  | true | user |
| improv-worker-v2 | glossary_draft | bool |  | true | user |
| improv-worker-v2 | retrospection_auto_record | bool |  | true | user |
| improv-worker-v2 | pending_max | int |  | 3 | user |
| local-sync-v2 | request_id | string | true | - | - |
| local-sync-v2 | epoch | string | true | - | - |
| milestone-host-v2 | scheduler | string | true | - | - |
| milestone-host-v2 | host | string | true | - | - |
| milestone-host-v2 | repo | string | true | - | - |
| milestone-host-v2 | workspace | string |  | "" | - |
| milestone-host-v2 | workers | int |  | 1 | user |
| milestone-request-v2 | spec | string | true | - | - |
| milestone-request-v2 | deadline_hours | int |  | 48 | user |
| milestone-scheduler-v2 | spec | string | true | - | - |
| milestone-scheduler-v2 | concurrency | int |  | 1 | user |
| milestone-scheduler-v2 | fail_limit | int |  | 3 | user |
| milestone-scheduler-v2 | play_fail_limit | int |  | 3 | user |
| milestone-scheduler-v2 | verify_min | int |  | 5 | user |
| milestone-scheduler-v2 | hosts | string |  | "" | - |
| milestone-scheduler-v2 | worktree | string |  | "" | - |
| milestone-verify-v2 | spec | string |  | "" | agent |
| milestone-verify-v2 | scheduler | string |  | "" | agent |
| milestone-worker-v2 | issue | string |  | "" | agent |
| milestone-worker-v2 | spec | string |  | "" | agent |
| oneshot-job-v2 | delegation | string |  | "" | - |
| oneshot-job-v2 | delegation_scope | string |  | "" | - |
| oneshot-job-v2 | delegation_cwd | string |  | "" | - |
| operator-v2 | operator | string | true | - | - |
| perf-monitor-v2 | focus | text |  | "" | - |
| perf-monitor-v2 | seconds | int |  | 60 | - |
| perf-monitor-v2 | rate | int |  | 100 | - |
| perf-monitor-v2 | warmup_seconds | int |  | 900 | - |
| perf-monitor-v2 | probe_path | string |  | `/api/sessions` | - |
| relay-demo-v2 | issue | string | true | - | - |
| relay-demo-v2 | demo_dir | string | true | - | - |
| relay-demo-v2 | tunnel_name | string |  | "" | - |
| reposync-merge-push-v2 | assignment | text | true | - | - |
| review-request-v2 | issue | string |  | "" | - |
| review-request-v2 | reviewer_route | string |  | "" | - |
| sample-v2 | reviewer_note | text |  | "" | - |
| stack-v2 | issue | string | true | - | - |
| stack-v2 | base | string | true | - | - |
| stack-v2 | remote | string |  | - | - |
| stack-v2 | repo | string |  | - | - |
<!-- end: generated input declarations -->

#### 회차 리셋과 잠금(`round_reset`·`lock`, claunch-5h24e.1)

입력 값이 런의 진행에 따라 바뀌거나 다른 입력에 묶여야 할 때 쓰는 두 키다.

```yaml
inputs:
  round_mode:
    type: enum
    choices: [auto, coding, design, investigation]
    default: auto
    set_by: [user]
    round_reset: auto        # 둘째 회차부터 회차 시작 때 auto로
  require_coding_approval:
    type: bool
    set_by: [user]
    lock: {by: round_mode, in: [design, investigation], value: false}
```

- `round_reset: <값>`: `rounds: true` 루프(2.3)가 둘째 이후 반복에 들어갈 때
  런타임(`runtime._round_reset_inputs`)이 그 값을 입력에 쓴다. 저널은
  `input_set {name, value, by: round-reset, round, was}`다. 직전 회차 도중에
  사람이 그 입력을 썼으면(`set_input` caller user, 런 상태 `input_writes`에 회차
  번호가 남는다) 그 값을 유지한다 — 다음 회차를 위해 미리 고른 값이 회차 시작 때
  지워지지 않는다. 첫 회차와 회차 루프가 없는 정의에는 아무것도 쓰지 않는다.
  값은 그 입력의 type으로 검사한다. `invariants`·`acceptance`에는 쓸 수 없다.
- `lock: {by, in, value}`: 입력 `by`가 `in`의 값 중 하나인 동안 이 입력은 읽기
  전용이고 `value`로 고정된다.
  - 시작: `inputs.normalize`가 보낸 값과 관계없이 `value`로 쓴다(폼은 그 칸을
    비활성으로 그리고 고정 값을 보인다).
  - 시작 뒤: `inputs.settle`이 그 입력의 쓰기를 거절한다(`... is read-only while
    <by> is <값>`). `by`의 쓰기나 회차 리셋이 잠금을 세우면 같은 쓰기에서 고정
    값도 쓴다(`inputs.forced`, 저널 `input_set by: lock`).
  - `by`가 `in`을 벗어나면 잠금이 풀리고 입력은 고정 값을 유지한다. 다시 바꾸는
    것은 사람이다.
  - `by`는 선언된 다른 입력이고, 그 자신이 잠금을 가질 수 없다(사슬 금지). `in`의
    값은 `by`의 type으로, `value`는 이 입력의 type으로 검사한다.
  - `inputs.view`가 `lock`을 그대로 싣고, 새 세션 폼·spawn 모달·런 페이지 편집기가
    이 값으로 칸을 비활성으로 그린다.

#### 입력 사이의 제약(input_constraints)

입력 하나의 형식으로 표현할 수 없는 규칙(두 입력이 함께 켜질 수 없음, 한 입력이
있으면 다른 입력도 필요함)은 최상위 `input_constraints:`에 식으로 쓴다
(claunch-yq80p.5).

```yaml
input_constraints:
  - assert: not ($inputs.force_pr and $inputs.force_no_pr)
    fields: [force_pr, force_no_pr]
    message: PR 강제와 PR 금지는 함께 켤 수 없다
  - "$inputs.rounds == null or $inputs.rounds > 0"   # 문자열만 쓰면 assert
```

- `assert`는 2.4의 식이고 `$inputs.<이름>`만 읽는다. 다른 루트(`$data` 등), 컬렉션
  함수, 선언되지 않은 입력 이름, 파싱되지 않는 식은 컴파일 오류다.
- `fields`는 식이 거짓일 때 폼이 표시할 입력이다. 생략하면 식이 읽는 입력이다.
  `message`를 생략하면 `constraint not met: <assert>`다.
- 컴파일 결과는 `chart.meta['input_constraints']`에 실린다. `inputs.normalize`가
  입력별 검사 뒤에 평가하므로 시작(`POST /api/sessions`·spawn·`POST
  /api/cflow/start`·CLI·MCP)은 모두 같은 값을 같은 문구로 거절한다. 식이 읽는 입력
  중 하나라도 자체 검사에 실패했으면 그 제약은 평가하지 않는다(그 입력의 오류가
  먼저다). 거짓인 제약의 문구는 `fields`의 입력마다 오류로 붙고, `fields`가 빈
  목록이면 `_constraints` 키에 붙는다.
- 폼은 입력을 바꿀 때마다 `POST /api/cflow2/inputs/check`(본문 `workflow`,
  `workflow_version`, `cwd`, `cflow_inputs`, `profile`)를 부른다. 응답은 `{ok, values,
  errors, options}`이고 시작과 같은 검사다. 정의 목록 항목과 `GET /api/cflow2/definition`은
  `input_constraints`(제약 목록)를 싣고, 폼은 입력 칸 아래에 그 문구를 보여 준다.

#### 사전 확인(precheck)

입력 선언의 `precheck: gh`는 그 입력을 켜기 전에 환경을 확인한다는 표시다. 새 세션
폼은 `GET /api/tools/gh?cwd=<세션 디렉터리>`(설정 화면의 gh 카드와 같은
`ghcli.status`, 그 디렉터리 하나로 좁힌 것)를 불러 입력 칸 아래에 gh 버전과
로그인 상태를 보여 준다. gh가 설치되어 있고 그 디렉터리가 push하는 모든 호스트에
로그인되어 있을 때만 `bool` 입력을 켤 수 있다. 아니면 체크박스를 끄고 비활성화하며
설치·로그인 명령을 함께 보여 준다. 다시 확인 버튼이 있다. 이 확인은 안내이고, 값을
쓰는 쪽(워크플로의 작업)이 실행 시점에 다시 확인한다.

`precheck: fork`는 `bool` 입력에 사용할 수 있다. New Session·Spawn Child 폼은
선택한 harness의 `conversation_fork` 지원 여부를 확인한다. 지원하지 않으면 값을
`false`로 바꾸고 편집을 비활성화한다. 다시 지원하는 harness를 선택해도 값은
`false`로 유지된다. 서버의 세션 생성 검사도 최종 harness를 기준으로 지원하지 않는
`true`를 거절한다. 현재 Claude Code와 Codex가 지원하며, 세션 생성 시점에 기존
대화가 있어야 한다는 조건은 없다. 실제 fork 요청에서는 복사할 대화를 별도로 검사한다.

#### 목록에서 고르는 입력(options)

`string` 입력의 `options`는 그 값을 실행 시점의 목록에서 고르게 한다
(claunch-iq1xc). `enum`의 `choices`는 정의에 적힌 고정 목록이고, `options`의
목록은 이 머신의 런처 설정에서 읽는다.

```yaml
review_profile:  {type: string, default: "", options: {from: profiles, empty: session}}
review_harness:  {type: string, default: "", options: {from: harnesses, of: review_profile}}
review_model:    {type: string, default: "", options: {from: models, of: review_profile}}
reviewer_route:  {type: string, default: "", options: {from: routes}}
```

| `from` | 목록 |
|---|---|
| `profiles` | profile 이름(`claunch ls`). `NAME:HARNESS` selector는 목록에 없다 |
| `harnesses` | 그 profile에서 harness 정책(`harness_policy`)이 허용하는 harness. spawn의 `PROFILE:HARNESS` selector가 통과하는 것과 같다 |
| `routes` | 전역 티어 `tier:<id>`(`model_tiers:`)와 profile 이름. 값은 목록과 대조하지 않고 `tier:<id>` 또는 `PROFILE[:HARNESS][@MODEL]`로 파싱해, 티어가 있는지 또는 그 조합을 실제로 띄울 수 있는지(`model_tiers._check_entry`) 검사한다(`daemon/routing_slots.selection_error`, claunch-cvife.1). `of`·`empty`는 쓰지 않는다 |
| `models` | 그 profile의 harness가 spawn의 `model`로 받는 값. claude는 preset 다섯(`default`, `small`, `large`, `xlarge`, `subagent`) 전부와 harness의 모델 선택지, codex는 profile의 provider가 모델을 선언한 preset과 harness의 모델 선택지다. 그 밖의 harness는 codex와 같은 규칙이다(`input_options.claude_models`/`codex_models`/`declared_models`) |

- `of`: `harnesses`·`models` 목록이 어느 profile의 것인지를 정하는 상위 입력.
  `from: profiles`인 입력만 쓸 수 있고, 아니면 컴파일 오류다.
- `empty`: `profiles` 입력이 비었을 때 무엇을 뜻하는지. 값은 `session`(기본, 런을
  돌리는 세션의 profile) 하나다. 종전의 `delegate`(데몬 설정 `delegate_profile`)는
  그 설정과 함께 없어졌다(claunch-cvife.1). `of`가 없거나 상위 입력이 비면 하위
  목록은 이 값의 profile을 쓴다.
- 검사: 목록 밖의 값은 `enum`과 같이 거절된다. 시작(`inputs.normalize`)과 시작 뒤
  변경(`inputs.settle`) 모두 같다. 시작 뒤에 상위 입력을 바꿔 하위 입력의 값이 새
  목록 밖이 되면 그 변경을 거절한다. 하위 값을 먼저 바꾸거나 비운다.
- 목록은 호출자가 넘기는 catalog(`claude_launcher.input_options.Catalog`)가
  답한다. 엔진은 런처 설정을 읽지 않으므로 catalog 없이 부르면 `options` 검사를
  하지 않는다. catalog가 답하지 못하는 목록(존재하지 않는 profile, 읽을 수 없는
  provider, 세션의 profile을 모르는 경우)도 검사하지 않는다.
- 세션의 profile은 데몬에서는 런 scope의 세션 기록, 새 세션 폼에서는 폼이 보낸
  `profile`, 세션 안의 CLI·MCP(`claunch cflow2 start|input`, `flow_start`,
  `flow_input`)에서는 `CLAUDE_CONFIG_DIR`·`CODEX_HOME`이 가리키는 profile
  디렉터리에서 얻는다. 사람의 셸에서 부르는 `claunch cflow2 input --user`는 런의
  세션 profile을 알지 못하므로 `empty: session`인 빈 상위 입력에 기대는 목록을
  검사하지 않는다.
- 폼: 새 세션 폼과 런 페이지 편집기는 combobox(`<input list>`와 `<datalist>`)를
  그린다. `POST /api/cflow2/inputs/check`의 응답 `options`(입력 이름 →
  `{from, profile, items}`, `items`가 null이면 목록 없음)로 목록을 채우고, 상위
  입력이나 Profile을 바꾸면 다시 채운다. 런 상세(`GET /api/cflow2/run`)는 같은
  모양의 `input_options`를 싣는다.

### 2.7 컬렉션(collections)

런이 여러 단계와 여러 런에 걸쳐 쌓고 고치는 기록을 형식과 함께 선언한다. v1의
`landing_queue`(착지 큐)와 `publishes`/`awaits`(런 사이 신호)는 각각 전용 기능이었다.
v2에서는 둘 다 컬렉션 하나와 그 연산으로 쓴다. 구현은
`src/claude_launcher/cflow2/collections.py`다.

```yaml
collections:
  landing:
    kind: queue
    key: issue
    item: {issue: str, branch: str, tip: str, requested_by: str, note: "str?"}
    status:
      values: [requested, waiting, deferred, landed, rejected]
      initial: requested
      settled: [landed, rejected]
    access:
      push: [child, daemon, driver]   # driver: 다른 머신 워커의 요청을 리더가 등록
      set: [driver]
      set.landed: [daemon]
      remove: [driver]
    env: {TARGET: master}
    watch:
      every: 60
      probe: [git, merge-base, --is-ancestor, "$CFLOW_ITEM_TIP", "$CFLOW_TARGET"]
      on: {0: {set: {status: landed}}}
    lifecycle:
      reset_at: [finish]
      drop: settled
      remap: {deferred: requested}
      inherit: true
  signals:
    kind: log
    item: {name: str}
    access: {push: [driver, peer]}
    lifecycle: {inherit: true}
```

**종류(`kind`)**

| kind | 구조 | 용도 |
|---|---|---|
| `queue` | `key` 필드로 구분되는 레코드의 순서 있는 목록. 같은 key로 `push`하면 그 레코드를 바꾸고 상태를 `initial`로 되돌린다 | 착지 큐, 작업 목록 |
| `log` | 추가만 하는 레코드 목록. 레코드마다 일련번호(`seq`), 시각(`at`), 쓴 주체(`by`)가 붙는다. 읽는 런은 자기 처리 위치(cursor)를 따로 가진다 | 런 사이 신호 |

**키**

| 키 | 의미 |
|---|---|
| `key` | `queue`에서 필수. `item`의 필드 이름 |
| `item` | 필드 이름 → 형식(`str`, `int`, `bool`, `list`, `map`, `any`). 끝에 `?`가 붙은 형식은 생략할 수 있다. 선언에 없는 필드는 거절한다 |
| `status` | 선택, `queue`만. 두면 레코드마다 `status` 필드가 생긴다. `initial`은 `values`의 원소, `settled`는 `values`의 부분집합이다 |
| `access` | 연산별로 쓸 수 있는 주체 목록. `set.<상태값>`은 그 상태로 바꾸는 `set`에만 적용되고 `set`보다 우선한다. 생략한 연산은 `[driver]`다. 읽기는 같은 세션 트리 안의 주체 모두에게 열려 있다 |
| `env` | `watch` probe에 `CFLOW_<NAME>`으로 전달되는 값. 값 안의 `{session}`은 런의 드라이버 세션 이름으로 바뀐다 |
| `watch` | 데몬이 정해진 간격으로 레코드마다 확인하는 명령. 아래 「watch」 |
| `lifecycle` | 비우는 시점과 다음 런으로 넘기는 규칙. 아래 「lifecycle」 |
| `type` | 포함한 파일(또는 같은 파일)의 `collection_types` 이름. 그 선언을 복사한 뒤 이 매핑의 다른 키로 덮어쓴다. `env`만은 이름별로 합치고, 타입에서 값이 `null`인 `env` 이름은 사용하는 쪽이 채워야 한다(빠지면 컴파일 오류) |

**주체(principal)**

| 주체 | 누구 |
|---|---|
| `driver` | 런의 드라이버 세션. 중첩 위임 런이면 그 위임의 담당 세션 |
| `daemon` | 데몬의 clock(watch, trigger 실행) |
| `child` | 부모가 이 런의 드라이버인 세션. trigger의 `push`로만 쓴다 |
| `peer` | 예약. 같은 세션의 다른 런(메인 런과 side 런, 2.9)은 서로의 컬렉션을 읽기만 하므로 지금 이 주체로 실행되는 연산은 없다 |
| `person` | 사람의 CLI(`claunch cflow2 collection …`)와 웹 UI(`set`, `remove`만) |

**주소**

`[대상:]컬렉션`. 대상은 `self`(생략 시), `main`, `side:<이름>`, `parent`다.
`main`과 `side:<이름>`은 같은 세션의 런을 가리킨다(2.9). 읽기(식 함수, `wait
until`)와 `consume`에만 쓰고, `push`·`set`·`remove`는 자기 런의 컬렉션에만 한다
(검사 오류 `peer-write`). `parent`는 부모 세션의 런 중 그 이름의 컬렉션을 선언한
런이며 trigger(2.8)에서만 쓴다.

**연산**

| 연산 | 형태 | 효과 |
|---|---|---|
| `push` | `{push: {to: ADDR, item: {필드: EXPR}}}` | 추가. `queue`는 key가 같으면 교체 |
| `set` | `{set: {in: ADDR, key: EXPR, fields: {필드: EXPR}}}` | 레코드의 필드나 상태 변경. `queue`만 |
| `remove` | `{remove: {in: ADDR, key: EXPR}}` | 레코드 삭제. `queue`만 |
| `consume` | `{consume: ADDR}` 또는 `{consume: {from: ADDR, name: NAME}}` | 이 런의 cursor를 그 `log`의 끝으로 옮긴다. `name`을 주면 그 이름의 레코드에 대한 cursor만 옮긴다(아래 「이름별 cursor」) |
| `run` | `{run: {cmd: [EXPR...], into: PATH, parse?: json\|line, select?: PATH \| {path, default}, allow_exit?: [INT...], timeout?: SEC}}` | 명령을 실행하고 종료 코드·표준출력·표준에러를 `data.PATH`에 결속한다(아래 「`run`: 게이트 판정을 값으로」, claunch-s6559) |

- 노드의 `do:` 목록에 쓴다. 각 항목에 `at: enter|leave`(기본 `leave`)와
  `when: EXPR`을 붙일 수 있다. `leave`에서는 식에서 `$outcome`을 읽을 수 있다.
- 필드 값은 식(2.4)이다. 문자열 상수는 따옴표로 쓴다.
- 위임된 하위 트리(실행 주체가 `inline`이 아닌 하위 트리) 안의 노드에는 `do:`를
  쓸 수 없다(검사 오류 `effect-in-delegation`). 위임 결과는 하위 트리의 루트가
  받으므로 효과는 그 루트에 둔다.

**`run`: 게이트 판정을 값으로**

「게이트가 낸 판정을 근거로 다음 단계의 값을 정한다」를 프롬프트 산문이 아니라
`data` 값으로 표현한다. `verify`와 `wait.probe`는 명령을 실행하지만 종료 코드만
보고 출력을 버린다 — 그 자리를 메우는 연산이다.

```yaml
nodes:
  landing-target:
    prompt: 착지 대상을 판정한다
    effects: [fs.read, process.run]
    do:
      - run:
          cmd: ["'claunch'", "'gate'", "'landing-target'", "'--json'"]
          into: landing                      # data.landing.{code,stdout,stderr,value,selected}
          parse: json                        # stdout → data.landing.value
          select: {path: base.branch, default: "'master'"}
                                             # data.landing.selected — 없으면 master
          allow_exit: [0, 1, 2]              # 1(대상 없음)·2(판정 불가)도 판정이다
          timeout: 120
        at: enter
```

- `cmd`는 argv 목록이고 각 원소가 식(2.4)이다. 문자열 상수는 따옴표로 쓴다
  (`"'git'"`). 셸을 거치지 않는다. 프로세스에는 `verify`·probe와 같은
  `CFLOW2_*`·`CFLOW_IN_*`·`CFLOW_DATA_*` 환경이 간다.
- `into`는 `data`의 경로(`a` 또는 `a.b`)다. `data.inputs`는 쓸 수 없다(컴파일 오류).
- `parse: json`은 stdout을 JSON으로, `parse: line`은 첫 줄을 값으로 만든다.
  `parse`하지 않으면 `value`가 없다.
- `select`는 `value`에서 경로 하나를 꺼내 `selected`로 둔다. `default`(식)는 그
  경로가 없을 때 쓰는 값이고, `default`가 없으면 부재는 노드 실패다.
- `allow_exit`는 판정으로 보는 종료 코드 목록이다(기본 `[0]`). 목록에 든 비영
  종료는 성공이고 그 코드가 `code`로 남는다.
- `timeout` 기본값은 60초다.

결속 레코드는 `data.<into>`에 남는다:
`{code, stdout, stderr, value?, selected?, truncated?}`. `stdout`·`stderr`는
각각 256 KiB 글자까지 남기고 그보다 길면 `truncated: true`다. 실행은 저널의
`do_run` 이벤트(`node`, `argv`, `code`, `seconds`, `stdout_bytes`,
`stderr_bytes`, `into`, `parse`, `selected`, `timed_out`)로도 남는다.

실패는 조용히 넘어가지 않는다 — 모두 그 노드의 실패다(`at: enter`면 노드가
`fail`로 끝나고, `at: leave`면 결과의 outcome이 `fail`로 바뀐다):

| 상황 | 결과 |
|---|---|
| `cmd`를 띄울 수 없다(프로그램 없음·권한) | 실패 — `run: cannot execute <argv0>: ...` |
| 타임아웃 | 실패 — `run: timeout after <n>s` |
| `allow_exit` 밖의 비영 종료 | 실패 — `run: exit <code>: <stderr 첫 줄>` |
| `parse: json` 실패 | 실패 — `run: parse(json): ... <stdout 앞 200자>` |
| `select` 경로 부재, `default` 없음 | 실패 — `run: select: no key <path>` |
| `when:`이 거짓 | 실행하지 않는다(레코드 없음) |

실패한 실행도 기록은 `data.<into>`에 남는다 — 실패 사유를 사후에 그 값으로
확인할 수 있다.

`run`을 쓰는 노드는 `effects:`에 `process.run`을 선언해야 한다(없으면 컴파일
오류). 이 선언은 실행 표면을 세션 권한 판정에 드러내기 위한 것이다.

**닫지 못한 것**: `process.run`은 `ir.TREE_WRITE_EFFECTS`에 넣지 않았다. 그래야
읽기 전용(`ro`) 세션의 게이트 실행이 살지만, 그 대가로 **작성자가 쓰기 명령을
`fs.write` 없이 선언해도 컴파일러가 막지 못한다** — 세션 권한 판정은 노드의
선언을 믿는다. 이 위험은 이 연산이 닫지 않는다.

**읽기(식 함수)**

| 함수 | 값 |
|---|---|
| `items(ADDR)` | 레코드 목록(`queue`는 순서대로, `log`는 전부) |
| `items(ADDR, STATUS)` | 그 상태의 레코드 목록 |
| `count(ADDR)`, `count(ADDR, STATUS)` | 개수 |
| `fresh(ADDR)` | `log`에서 이 런의 cursor 뒤에 레코드가 있으면 참 |
| `fresh(ADDR, NAME)` | 그 중 `name` 필드가 NAME인 레코드가 있으면 참. 위치는 log 전체 cursor와 NAME의 cursor 중 뒤의 것 |
| `exists(ADDR)` | 주소의 런이 살아 있고 그 컬렉션을 선언했으면 참 |
| `side(NAME)` | 이 세션의 side 런 NAME: `{name, scope, live, status, run, workflow}`. 경로로 읽는다: `side('stack').live` |
| `now()` | 현재 UTC 시각. 런 스토어가 자기 기록에 찍는 것과 같은 ISO-8601 초 정밀도 문자열(`2026-11-06T07:26:18+00:00`)이라, 여기서 남긴 값이 런의 다른 시각 기록과 함께 정렬·묶인다 |

`ADDR`은 문자열이다(`items('landing')`, `fresh('side:stack:signals', 'cut')`).
프롬프트에서는 `${col.<이름>}`이 `self`의 레코드 목록을 JSON으로 렌더한다.

**이름별 cursor.** 한 log에 여러 이름의 신호가 섞이면(`cut-wanted`, `frozen`,
`landed`) 한 이름을 처리하며 log 전체 cursor를 옮기면 아직 처리하지 않은 다른
이름이 사라진다. `{consume: {from: ADDR, name: NAME}}`은 NAME의 cursor만 옮긴다.
`fresh(ADDR, NAME)`은 두 cursor 중 뒤의 것 다음에 NAME 레코드가 있는지 본다.
`fresh(ADDR)`(이름 없음)은 전체 cursor만 본다. `wait until`의 `consume` 목록도 같은
두 형태를 받는다.

**wait until**

`wait: {until: EXPR, seconds: N, consume: [ADDR]}`는 셸 명령 없이 엔진이 판정하는
대기다. 런을 바꾸는 호출과 clock의 시간 틱마다 식을 평가하고, 참이 되면 결과
`ok`로 끝나며 `consume`에 적은 주소의 cursor를 옮긴다. 식이 거짓이고 식이 읽은
다른 런의 주소 중 하나라도 런이 없거나, 끝났거나, 그 컬렉션을 선언하지 않았으면
결과 `absent`로 끝난다(끝난 런의 log도 레코드는 남아 있으므로 식이 참이면 `ok`다).
`seconds`가 지나면 `timeout`이다. `probe`와 함께 쓸 수 없다. 같은 세션의 다른 런이
컬렉션을 바꾸면 그 런의 저장 직후 이 런의 `wait until`을 다시 평가한다(2.9).

**watch**

- 데몬 clock이 `every`초(최소 15, 기본 60)마다 `queue`의 레코드 중 `settled`가 아닌
  것마다 `probe`를 실행한다.
- 레코드의 필드는 `CFLOW_ITEM_<FIELD>`, 컬렉션 `env`는 `CFLOW_<NAME>`, 드라이버
  세션은 `CFLOW_SESSION`으로 전달한다. probe 문자열 안의 `${...}`는 컴파일
  오류다(2.3 「명령 안의 값 참조」).
- `on`은 종료 코드 → `{set: {필드: 상수}}` 또는 `{remove: true}`다. 적지 않은 종료
  코드는 아무것도 바꾸지 않는다. watch가 하는 변경의 주체는 `daemon`이다.
- 실행 위치는 런의 cwd이고 제한 시간은 30초다(넘으면 그 회차를 건너뛴다).

**lifecycle**

| 키 | 의미 |
|---|---|
| `reset_at` | 노드 id 목록과 `finish`. 그 노드를 떠날 때(`finish`는 런이 어떤 상태로든 끝날 때) 정리를 실행한다 |
| `drop` | 정리 때 버리는 레코드: `settled`(기본), `all`, `none` |
| `remap` | 정리 때 남는 레코드의 상태 변환 |
| `inherit` | 같은 slot(cwd, scope)에서 같은 이름의 정의로 새 런이 시작되면 이전 런의 컬렉션을 정리한 뒤 넘겨받는다. `log`의 레코드와 이 런의 cursor도 넘겨받는다 |

정리는 저널 `collection_reset`(버린 것, 남긴 것)으로 남는다.

**include로 따라오는 컬렉션**

`include`한 파일이 최상위 `collections:`를 선언하면 포함하는 정의도 그 컬렉션을
가진다. 포함된 파일의 프로시저가 그 컬렉션에 연산(`do:`)을 쓰기 때문이다(예:
`improv-worker-v2`의 `pr-open`이 쓰는 `prs`). 포함하는 정의가 같은 이름을 직접
선언하면 그 선언이 쓰인다. 같은 이름을 여러 포함 파일이 선언하면 먼저 포함된 것이
쓰인다.

**재사용**

`include`한 파일의 최상위 `collection_types:`(이름 → 컬렉션 선언)를 `type:`으로
가져온다. 패키지의 `improv-common`은 `landing-queue`(위 예의 `landing`, `env.TARGET`
필수)와 `signals`(위 예의 `signals`)를 제공한다.

```yaml
include: [improv-common]
collections:
  landing: {type: landing-queue, env: {TARGET: master}}
```

### 2.8 trigger

노드에 들어가거나 떠나는 순간 데몬에게 부수 작업을 요청한다. v1의 `triggers:`와 같은
형태이며 v1 구현(`daemon/cflow_clock.TriggerClock`)의 동작을 그대로 쓴다.

```yaml
nodes:
  integration-request:
    prompt: …
    triggers:
      - briefing                          # at: enter
      - {do: checks, at: leave}
      - {do: enqueue-landing, at: leave}
      - at: leave
        push:
          to: parent:landing
          each: "$facts.in_review"
          item: {issue: "$each", tip: "$facts.head", branch: "$facts.branch",
                 requested_by: "$facts.session"}
```

| 동작 | 내용 | 건너뛰는 경우(`trigger_skipped`의 사유) |
|---|---|---|
| `briefing` | 드라이버 세션의 LLM 브리핑을 다시 구성 | llm 설정 없음, 엔드포인트 실패, 드라이버 세션 없음 |
| `checks` | 드라이버 세션에 상태 점검 재보고 요청을 전달 | 켜진 상태 점검 없음, 전달 실패, 드라이버 세션 없음 |
| `push` | 다른 세션 런의 컬렉션에 레코드 추가(주체 `child`). 대상은 `parent:<이름>` 또는 `leader:<이름>` | 부모 세션 없음, 그 컬렉션을 가진 부모 런(`leader:`면 조상의 메인 런)이 없음 또는 둘 이상(`landing`은 아래 「착지 요청의 대상」), 접근 거절, `each`가 빈 목록, 형식 오류 |
| `enqueue-landing` | 아래 `push`의 축약형: `to: parent:landing`, `each: $facts.in_review`, `item: {issue: $each, tip: $facts.head, branch: $facts.branch, requested_by: $facts.session}` | `push`와 같음. in_review 이슈 없음 |
| `landing-nudge` | 드라이버 이름으로 런의 착지 요청 수신자(`landing_request.owner`)에게 재촉 두 줄을 type `nudge`로 보낸다(claunch-az237.16). 기록에 그 시점의 요청(`landing.request`)과 이 요청의 재촉 순번(`landing.nudge`, 상태 `landing_nudges`)이 실린다. 순번은 요청 기준 전체 재촉 수다 — 에이전트의 `landing-nudge` 작업이 `route: queued`로 끝날 때도 같은 카운터가 1 오르므로 첫 데몬 재촉은 2번째다(claunch-az237.16.2) | 드라이버 없음, 요청이 `NOT queued`(failure), 라우팅 전(owner 없음), 메시 없음, 전송 실패 |
| `plan-round` | 드라이버 세션의 plan을 봉인하고 이 런·회차의 plan을 연다(`plan/store.new_round(run, round)`, claunch-r3j1o.1). 회차 번호는 기록 시점의 `current_round`(런의 `round_seq`, 없으면 `state.round`)이고 기록의 `round`에 실린다. 같은 (run, round)는 아무것도 바꾸지 않으므로 두 번 실행되어도 된다 | 드라이버 세션 없음, 기록에 회차 없음, plan 저장소 오류 |

- 실행 시점: 엔진은 노드 인스턴스에 들어가거나 떠나는 변경 안에서 요청을
  `state.triggers`에 기록하고(`trigger_queued`) 바로 다음으로 진행한다. 반복으로 같은
  노드를 여러 번 지나면 지날 때마다 기록한다.
- 실행: 최소 1회. cflow2 clock이 기록을 가져갈 때 기록을 지우지 않고 `claimed_at`과
  `claim_boot`(데몬 부팅 id)를 표시한다. 실행이 끝나면 `trigger_done` 또는
  `trigger_skipped`(사유)를 남기고 기록을 지운다. 다른 부팅이 표시한 기록(완료 전에
  데몬이 재기동되거나 멈춘 경우)과 `claimed_at`이 실행 제한 시간(120초)의 2배를 넘은
  기록은 표시를 풀고 `trigger_requeued`(사유)를 남긴 뒤 다시 실행한다.
- 중복 실행 처리: `push`의 레코드마다 `_tid`(`<런 id>/<trigger id>:<each 순번>`)를 싣는다.
  넣을 자리의 레코드(`queue`는 같은 key의 레코드, `log`는 모든 레코드)가 같은 `_tid`를
  가지면 아무것도 바꾸지 않고 `trigger_done`(detail에 `replay`)으로 끝난다. 그래서 리더가
  이미 옮긴 상태가 되돌아가지 않는다. `_tid`가 다른 push는 2.7대로 `initial`로 되돌린다.
  `briefing`과 `checks`는 두 번 실행될 수 있다. `plan-round`는 같은 (run, round)에 대해 멱등이다.
- 어느 trigger든 `when`(식)을 받는다. 기록 시점에 거짓이면 기록하지 않는다
  (`trigger_not_queued`). `leave` trigger의 식은 `$outcome`을 읽는다.
- 모든 trigger 기록은 기록 시점의 회차를 `round`로 싣는다(회차가 없는 런은 `state.round`).
- trigger는 런을 멈추지 않는다. 실패는 사유를 남기고 끝난다.
- `push`는 `each`의 레코드를 모두 시도한다. 하나라도 거절되면 `trigger_skipped`(거절 수와 사유)이고,
  이미 들어간 레코드는 남는다.
- `push` 식은 `$data`도 읽는다. 엔진은 trigger를 기록할 때 식이 읽는 `$data`의
  최상위 키만 그 순간의 값으로 기록(`triggers[].data`)에 함께 남기고, 데몬은 그
  값으로 평가한다. 그래서 기록과 실행 사이에 런이 데이터를 바꿔도 push는 노드가
  바뀐 순간의 값을 쓴다(claunch-yq80p.5, improv-worker-v2의 착지 요청이 PR url을
  싣는 경로).
- `$facts`는 trigger의 `push` 식에서만 읽는다(다른 식에서 `$facts`·`$each`를 읽으면 검사 오류
  `facts-outside-trigger`, push 식에서 컬렉션 함수를 쓰면 `trigger-collection-read`). 데몬이 실행 시점에 잰다:
  `head`(드라이버 세션 checkout의 HEAD. 런의 cwd에서 잰다), `branch`, `in_review`(드라이버 세션이
  assignee인 in_review 이슈 id 목록), `in_review_why`(보드를 읽지 못했을 때 그 실패:
  `{reason, retryable}`. 읽혔으면 null), `session`. `$each`는 `each` 목록의 항목이다.
- 위임된 하위 트리 안의 노드에는 `push`와 `enqueue-landing`을 쓸 수 없다(검사 오류
  `trigger-in-delegation`). `briefing`과 `checks`는 쓸 수 있고 런의 드라이버 세션을
  대상으로 실행한다.
- `parent:<이름>`의 대상 찾기: 부모 세션이 드라이버인 v2 런(메인 slot과 side 런) 중
  그 이름의 컬렉션을 선언한 런, 그리고 이름이 `landing`이면 부모 세션의 v1 런(메인과
  하위 런) 중 `landing_queue:`를 선언한 런. 정확히 하나여야 한다. v1 런이면 v1 엔진의
  `enqueue_landing(issues, branch, tip, by=…)`로 넣는다(10절 「v1 연결」).
  이름이 `landing`이면 이 항목 대신 아래 「착지 요청의 대상」을 따른다.
- `leader:<이름>`의 대상 찾기(claunch-yq80p.9): 부모 세션부터 위로 조상을 차례로
  보며, 그 세션의 **메인 slot** v2 런(side 런과 중첩 런은 세지 않는다)이 그 이름의
  컬렉션을 선언했거나 이름이 `landing`이고 그 세션의 v1 메인 런이 `landing_queue:`를
  선언했으면 그 세션이 대상이다. 그 세션 안에서 정확히 하나여야 한다. 8단계 안에서 찾지
  못하면 `trigger_skipped`(지나간 조상 목록)다. 워커의 independent 자식이 부모 워커의
  stack 런을 건너뛰고 리더의 `landing`에 착지를 요청하는 경로다. `parent:`와 같이
  trigger에서만 쓴다(다른 자리는 검사 오류 `parent-outside-trigger`). 이름이
  `landing`이면 이 항목 대신 아래 「착지 요청의 대상」을 따른다.
- 착지 요청의 대상(`parent:landing`, `leader:landing`, `enqueue-landing`. claunch-6i0tp,
  claunch-9wwbb): 데몬의 `daemon/landing_route.py`가 v1과 함께 정한다.
  - **병합 가능**: 세션이 살아 있고, 워커가 속한 mesh에서 `merger` 역할(primary 또는
    subrole. `leader`는 가진 것으로 본다, claunch-lhgfx. 착지 큐를 가진 런을 구동하는
    세션에는 데몬이 1분 안에 `merger`를 부여하고 그 사실을 알린다. 사람이 제거하면 다시
    부여하지 않는다, claunch-nie6o)을 가지며, 워커와 같은
    저장소(`git --git-common-dir`가 같은 checkout)에서 착지 큐를 가진 런(v2 `landing` 컬렉션을 선언한 런 또는 v1
    `landing_queue:`를 선언한 런)을 구동한다. 그런 런이 여럿이면 묻지 않고 하나를
    고른다: 메인 런이 먼저이고(순서와 무관), 그다음은 디렉터리·런 이름 순서에서 처음 것이다.
  - `parent:landing`(stacked): 부모부터 직계 조상을 위로 차례로 보고 병합 가능한 가장
    가까운 세션의 런에 넣는다. leader 역할은 따지지 않는다. 그런 조상이 없으면 mesh
    leader(아래)에 넣는다.
  - `leader:landing`(independent): mesh leader에만 넣는다. 조상의 메인 런이라도 leader가
    아니면 대상이 아니다.
  - mesh leader: 워커가 속한 mesh의 `leader` 역할 멤버 중 워커의 직계 조상이거나, 워커
    또는 데몬이 아는 직계 조상의 형제(같은 부모. 둘 다 부모가 없으면 형제로 본다)인
    세션만 대상이다. 부모가 병합할 수 없는 free-role 루트면 그 옆 루트 leader(워커의
    삼촌)가 받는다(claunch-g0ttr). 사촌·형제의 자식·자식 관계인 leader는 대상이 아니다. 병합 가능한 leader가 정확히 하나가 아니면 `trigger_skipped`다.
    착지 큐가 전부 다른 저장소에 있는 leader는 그 저장소를 사유에 적고 지나간다
    (`takes landings for another repository (<저장소>), not the worker's (<저장소>)`,
    claunch-u7nu3) — 같은 저장소의 leader가 옆에 있으면 그쪽이 받는다.
  - 대상이 없으면 `trigger_skipped`(지나간 세션과 사유)를 남기고 데몬 로그에 경고를
    쓴다. 예외는 실패가 나중 패스에서 다르게 잴 수 있는 경우다 — 그런 trigger는
    `Retry` 사유를 돌려주고, 데몬 클록이 30초 간격으로 최대 6회 다시 수행하고,
    시도마다 `trigger_deferred`(attempt·limit·interval·reason)를 남긴다. 그동안
    기록은 claim된 채 남는다. 6회 뒤에도 같으면 `trigger_skipped`이고 사유에 그
    대기가 붙는다. 두 경우가 이 경로를 쓴다:
    - 수신자가 회차 사이에 있다(claunch-az237.6): 큐를 선언한 슬롯이 있고 그 런이
      `done` 등으로 살아 있지 않은 경우(`Target.deferred`).
    - 보드를 읽지 못했다(claunch-bog3f): 보드 툴이 10초 안에 답하지 않았거나,
      락·과부하로 시작하지 못했거나, 일시 상태를 말하며 거절한 경우다.
      재시도해도 같은 실패(툴 미설치, 보드 없음, 정책 거절, 출력 손상, 예상과
      다른 데이터베이스)는 곧바로 skip이고, 사유가 어느 실패였는지를 적는다 —
      `cflow/landing.py`의 `BoardUnreadable`이 사유와 `retryable`을 함께 들고
      `$facts.in_review_why`로 올라온다. v1 시계는 재시도 없이 같은 사유를 적는다.

    수신자가 회차 사이인 경우를 `claunch gate landing-target`도 10초 간격으로 최대
    80초(`--deferred-wait`) 다시 묻는다. 대체 대상으로 넣었으면 `trigger_done`의 사유가 지나간 세션과 대상
    (`fell back to '<세션>' at <cwd>`)을 적는다.
  - `parent:landing`이 mesh leader의 큐에 닿으면(부모 없음, 병합할 수 있는 조상 없음,
    병합하는 조상이 leader) 그 요청은 independent로 강등된 것이고, `trigger_done`
    사유와 `claunch gate landing-target --json`의 `demoted`가
    `stacked demoted to independent: <사유>, ...`로 그 사실을 적는다(claunch-0ka8c).
    leader가 그 저장소를 받지 못하면 강등할 곳이 없으므로 그대로 대상 없음이다.
  - 어느 쪽이든 데몬은 결과를 런의 드라이버 터미널에 `landing request routed` 블록으로
    타이핑한다(`daemon/cflow2_clock.landing_block`, claunch-g0ttr.1): `result: queued --
    <trigger_done 사유>` 또는 `result: NOT queued -- <trigger_skipped 사유>`. 라우팅은
    노드를 떠난 뒤에 일어나므로 그 노드 안에서 보낸 nudge는 대상을 알 수 없다 —
    improv-worker-v2는 요청 nudge를 이 블록을 읽은 뒤의 landing-nudge에서 보낸다.
- `when`(push trigger, claunch-yq80p.9): 엔진이 trigger를 기록하는 순간 런의 환경으로
  평가하는 식이다(at leave면 `$outcome`도 읽는다. `$facts`·`$each`는 없다). 거짓이면
  기록하지 않고 `trigger_not_queued`(사유 `when (…) is false`)를 저널에 남긴다. 평가가
  오류면 기록하지 않고 `trigger_skipped`(사유 `when (…): …`)를 남긴다. 입력에 따라 대상을 가르는 데 쓴다:

  ```yaml
  triggers:
    - at: leave
      when: "$data.inputs.relation == 'stacked'"
      push: {to: parent:landing, each: "$facts.in_review", item: {…}}
    - at: leave
      when: "$data.inputs.relation != 'stacked'"
      push: {to: leader:landing, each: "$facts.in_review", item: {…}}
  ```

  갈래를 `== 'stacked'`로 재는 이유(claunch-7l7z7): `relation`은 시작 때 비어
  있을 수 있고, `!= 'independent'`는 그 빈 값을 stacked 갈래로 보낸다.
  improv-worker-v2는 빈 값을 independent로 읽으므로(목표 수립과 branch-plan이
  값을 채우고, 못 채워도 이 비교는 leader 갈래로 간다) 두 갈래의 비교가
  서로의 여집합이 되도록 `== 'stacked'` / `!= 'stacked'`로 적는다.

#### 착지 접수 응답과 사용자 헤더

동일 데몬의 v2 착지 큐는 trigger 제출 한 번을 하나의 접수로 저장한다. 배치의 여러
이슈는 같은 `request_id`를 가지며, 재전송은 기존 응답을 유지한다. 새 제출의 tip이나
큐 레코드 seq가 이전 요청을 대체하면 이전 응답을 표시하지 않는다.

리더는 `flow_landing_ack`를 인자 없이 호출해 `owner_run`과 `landing_receipts`를 읽는다.
갱신할 때는 `owner_run`, `updates` 목록을 보내며 각 항목에 `request_id`,
`expected_revision`, `expected_tip`, `phase`, `order_key`, `message`를 지정한다.
`phase`는 `queued`, `preflight`, `preview`, `merging`, `deferred`다. 응답 쓰기는
리더 드라이버와 사람에게 허용하며, 변경 목록 전체를 검증한 뒤 한 번에 저장한다.
사람의 HTTP 경로는 인증된 `POST /api/cflow2/landing-ack`이며 `cwd`, `scope`와 같은
본문 필드를 받는다. `updates`를 생략하면 조회한다.

`expected_start: {earliest, latest}`는 처리 **시작** 시각의 추정 범위다. `queued`에서만
기록하고, 시각은 epoch 초 또는 시간대가 명시된 ISO 문자열로 준다. 모르면 null로
둔다. `review_by` 기본값은 갱신 시점부터 10분이며 최대 24시간이다. `order_key`는
0 이상의 정수, `message`는 1~240자다. `deferred` 응답은 실제 큐 상태와 일치해야 한다.

rail의 `landing_wait`를 읽어 워커 헤더에 상태·순번·예상 시작 시간·설명을 표시한다.
처리 중인 요청을 우선하며, 접수된 요청은 리더 계획 순서로 정렬한다. 미접수 요청은
별도의 등록 순 임시 순번이다. 보류·거절·완료·부분 등록은 순번에서 제외한다.
`review_by`나 예상 범위가 지나거나 담당 세션이 중지되면 예상 시간을 숨긴다.
명시적으로 큐를 승계하는 새 런은 접수 식별자를 유지하고 이전 응답을 지운다.
소유 런 변경·구형 요청·v1 큐는 확인 불가 또는 미지원 상태를 표시한다.

이 응답은 큐 상태나 git 착지 판정을 변경하지 않는다. 기존 승인·착지 확인·재촉·대기
상한은 그대로 적용한다. UI 타이머는 시간 표시만 갱신하며 추가 에이전트 턴을 만들지 않는다.

### 2.9 side 런

세션이 끝날 때까지 메인 런 옆에서 도는 런이다(v1의 하위 런, 예: `stack`). 한
세션은 메인 런 하나와 이름이 다른 side 런 여럿을 가질 수 있다. 구현은
`cflow2/runtime.py`(`start_side`, `abort_sides`, `_ColResolver`)와
`daemon/cflow2_clock.py`(세션 종료)다.

```yaml
# 메인 정의 (improv-worker-v2)
sides:
  stack: stack-v2
collections:
  signals: {type: signals}        # 메인 -> stack 신호
nodes:
  stack-cut:
    do:
      # 지난 요청에 늦게 온 컷을 버린다(아래 「요청과 응답」)
      - {consume: {from: "side:stack:signals", name: cut}, when: "side('stack').live"}
      - push: {to: signals, item: {name: "'cut-wanted'"}}
        when: "$outcome == 'ok'"
body:
  - cond:
      - if: "side('stack').live"
        then:
          - stack-cut
          - wait:
              until: "fresh('side:stack:signals', 'cut')"
              consume: [{from: "side:stack:signals", name: cut}]
              seconds: 14400
```

`improv-worker-v2`는 side 런을 하나 더 선언한다: `review: review-request-v2`. 세션
헤더의 「⚖ review」 버튼(`POST /api/cflow2/review-request`, claunch-72cmk.1)이 그것을
띄운다. 그 런은 procedure `review-request`(`review-request-common`) 하나를 부른다 —
리뷰어 확보 작업 뒤 데몬의 wait probe `claunch cflow2 pre-review --phase manual`이
`사전 리뷰 — <이슈>` 쓰레드를 열거나 재사용해 리뷰어를 초대하고 @멘션으로 계획을
보낸다. side 런이라 메인 런이 게이트·plan 대기에 서 있어도 돈다. 메인 런이 없거나
끝났으면, 또는 같은 side가 살아 있으면 시작이 거절되고 페이지가 그 사유를 알림으로
올린다. 시작 입력 `initial_reviewer`가 켜진 런은 같은 procedure를 plan-wait 직전과
코딩 승인 게이트 직전에 부른다(claunch-72cmk).

**요청과 응답.** 신호에는 요청과 응답을 잇는 번호가 없다. 응답을 기다리던
`wait`가 응답 없이 끝나면(timeout 뒤 사람이 진행을 고른 경우) 그 뒤에 온 응답은
다음 요청의 `wait`를 바로 풀 수 있다. 그래서 요청하는 노드는 요청을 쓰기 전에 응답
이름을 `consume`한다(위 예의 `stack-cut`). 남는 경우는 지난 요청의 응답이 새 요청을
쓴 뒤에 도착하는 것이다. 응답하는 쪽의 `consume`(이름별)은 cursor를 log 끝으로
옮기므로 그 응답 하나가 두 요청을 함께 소비하고, 응답의 내용(컷이면 그 시점의 스택
tip)이 새 요청에 쓰인다.

**선언과 slot.**

- 메인 정의의 `sides: {<이름>: <정의 이름>}`에 적은 것만 시작할 수 있다. 이름은
  영문자나 `_`로 시작하고 영숫자·`_`·`-`로 이어진다.
- slot(scope)은 `<세션>+<이름>`이다(`.cflow2/runs/w1+stack/`). 메인 런과 같은
  디렉터리(cwd)에 놓인다. side 런의 중첩 위임 런은 `<세션>+<이름>~<위임 id>`다.
- side 런은 일반 `start`로 시작할 수 없다(그 slot을 주면 거절). 정의는 보통의
  `kind: workflow`다.

**시작.** `runtime.start_side(name, main=<세션>)`, MCP `flow_start`의 `side`
인자(`workflow`는 생략 가능, 주면 선언과 같아야 한다).

- 메인 런이 살아 있고(`running`, `waiting_approval`) 그 이름을 선언해야 한다.
  메인 런이 없거나 끝났으면 거절한다.
- side 런의 드라이버는 메인 런의 드라이버다. `state.json`의 `side`에 `{name, main,
  main_run}`이 실린다(저널 `started`의 `side`).
- 같은 slot에 살아 있는 side 런이 있으면 거절한다(`force`는 일반 시작과 같다).
  끝난 side 런은 보관(archive)되고, 같은 정의면 `lifecycle.inherit` 컬렉션을
  넘겨받는다.

**도구.** 모든 `flow_*` 툴(`flow_start`, `flow_status`, `flow_report`,
`flow_select`, `flow_fork`, `flow_approve`, `flow_collection`, `flow_rule`)이
`side` 인자를 받는다. `side: stack`은 호출 세션의 slot `<세션>+stack`이다. `scope`와
함께 주면 거절한다. 권한은 일반 런과 같다(드라이버만).

**서로 읽기.** 같은 세션의 런은 주소 `main:<컬렉션>`과 `side:<이름>:<컬렉션>`으로
서로의 컬렉션을 읽는다(2.7 「읽기」, `wait until`). 메인 런에서 `main:`은 자기
자신이다.

- 쓰기는 자기 컬렉션에만 한다. 신호를 보내는 런이 자기 log에 쓰고, 받는 런이
  읽는다. 다른 런의 log를 `consume`하면 바뀌는 것은 읽는 런의 cursor뿐이다.
- 다른 런의 log에 대한 cursor는 그 log의 `epoch`(log를 연 런의 id)와 함께
  저장된다. 읽는 시점의 log epoch가 다르면(상대가 log를 넘겨받지 않고 새로 시작한
  런) cursor는 0으로 본다. 넘겨받은 log는 epoch가 유지되므로 cursor가 계속 맞는다.
  메인 런이 같은 정의로 새로 시작해도 다른 런의 log에 대한 cursor를 넘겨받는다.
- 가드·효과의 식(strict)에서: 상대 런이 없으면 빈 log로 읽는다. 살아 있는 상대가
  그 컬렉션을 선언하지 않았으면 식 오류다. 끝난 상대는 남은 레코드를 읽는다.
- `wait until`에서는 위 경우가 모두 `absent` 후보다(2.7).
- 즉시 반영: 컬렉션을 바꾸거나(`collection_pushed`, `collection_set`,
  `collection_removed`, `collection_reset`, `collection_watch`) 끝난(`done`,
  `aborted`) 런은 저장 뒤, 잠금을 놓은 다음에 같은 세션의 다른 런 중 `wait`가 있는
  런의 시간 틱(`wait until` 재평가)을 한 번 돌린다(`poke_peers`). 그 런이 바빠 잠금을
  0.1초(`POKE_LOCK_TIMEOUT`) 안에 얻지 못하면 기다리지 않는다 — 그 런의 다음 저장이나
  데몬 clock의 다음 틱이 한다.

**`side(NAME)`.** 식 함수. 이 세션의 side 런 NAME에 대해 `{name, scope, live,
status, run, workflow}`를 돌려준다. 런이 없으면 `live: false`, 나머지는 `null`이다.
`side('stack').live`처럼 경로로 읽는다(함수 호출 뒤의 `.필드`와 `[식]`).

**상태 표시.** 메인 런의 `flow_status`에 `sides: {<이름>: {name, scope, live,
status, run, workflow, declared, how?}}`가 실린다(아직 없으면 `how`가 시작 방법을
적는다). side 런의 `flow_status`에는 `side`가 실린다.

**세션 종료.** 세션 프로세스가 끝나면(일시정지 제외) 데몬 clock이 그 세션의 살아
있는 side 런을 `aborted`(reason `session <세션> ended`)로 끝낸다. 종료 훅
(`Cflow2Clock.session_exited`)은 기록만 하고 다음 패스 시작(`end_sides`)에서
처리한다. 그때 세션이 다시 살아 있으면(redefine, respawn) 중단하지 않는다. 데몬
재기동은 종료가 아니다. `daemon.cflow2_clock`이 꺼져 있으면 이 처리도 없다. 메인
런은 건드리지 않는다. 종료 기록은 데몬 메모리에만 있다: 세션이 끝나고 다음 패스
전에 데몬이 내려가면 그 side 런은 `running`으로 남는다(부팅 시 정리 없음). 같은 세션
이름이 다시 쓰이면 `side(NAME).live`가 참으로 읽힌다.

**데몬 통지.** side slot(`<세션>+<이름>`)과 그 아래 중첩 런의 통지(ask, monitor)와
세션 조회(session 위임의 부모)는 slot의 세션 이름(`+`·`~` 앞)으로
간다 — 그 세션이 side 런의 드라이버다.

**검사.**

| 코드 | 내용 |
|---|---|
| `unknown-side` | `sides:`를 선언한 차트에서 `side:<이름>:` 주소나 `side('<이름>')`이 선언에 없는 이름을 씀. side 런 정의 쪽의 `main:`·형제 주소는 실행 시점에 해석한다 |
| `peer-write` | `do:`의 `push`·`set`·`remove`가 `main:`·`side:` 주소를 씀 |
| `unbounded-visits` (경고) | `max_visits: 0`이고 `force_target` 노드가 있다. 모든 반복은 `max`로 묶이므로, 상한 없이 다시 들어갈 수 있는 노드는 강제 이동의 대상뿐이다(claunch-1ltj1) |
| `visit-hold-alias` (경고) | `loop.visit_hold`: `loop.limit_hold`의 이전 이름이다. 같은 뜻으로 읽힌다 |
| `set-by-default` (경고) | `set_by: [agent]`를 선언한 입력에 비어 있지 않은 `default`가 있다. 시작 때부터 그 값을 가지므로 에이전트가 시작 뒤에 쓸 수 없다(2.6). `user`에는 해당하지 않는다 |
| `set-by-unread` (경고) | `set_by`를 선언한 입력을 아무 노드·규칙도 읽지 않는다. 시작 뒤에 바꿔도 아무것도 바뀌지 않는다(2.6, claunch-cetzf.1) |
| `never-effect-when` (경고) | 조건부 규칙(2.5 `when`)의 `effect.deny`가 작업의 선언된 효과와 겹친다. 조건이 참인 런에서만 금지된다 |
| `set-by-required` (경고) | `set_by: [agent]`를 선언한 입력이 `required: true`다. 시작 검사가 빈 값을 거절하므로 에이전트가 시작 뒤에 쓸 수 없다(2.6). `user`에는 해당하지 않는다 |

**v1과의 차이.** v1 하위 런(`runs/<세션>/sub/<이름>/`)은 `publishes`/`awaits`의
게시 횟수로 만났다. v2는 log 컬렉션과 이름별 cursor로 만난다. v1 하위 런 도구의
`run: stack` 인자는 v2의 `side: stack`이다. v1 `landing_queue:`는 side 런의
`landing` 컬렉션이다(자식의 `parent:landing` push는 부모 세션의 v2 런 중 그 컬렉션을
선언한 런, 즉 side 런으로 간다. 2.8).

### 2.10 질문 형식(question_types)과 공용 프로시저 ask-user (claunch-yq80p.8)

사용자(또는 `from` 응답자)에게 결정을 묻는 질문을 정해진 구조로 쓰게 하는 기능이다.
질문의 구조는 형식(question type) 선언 하나에서 정해지고, 검증·텍스트 렌더링·웹 UI
렌더링·작성 지침이 모두 그 선언을 읽어 동작한다. 형식에 항목을 더하는 작업은 선언
한 곳만 고친다. 구현은 `src/claude_launcher/cflow2/question.py`, 공용 정의는
`src/claude_launcher/workflows/v2/ask-common.yaml`이다.

이 절이 더하는 것은 네 가지다: (a) 앞 작업이 만든 값으로 ask의 질문과 선택지를
만드는 경로(`ask.brief`), (b) 질문 구조의 선언과 검증(`question_types`), (c) CLI·메시
decide 메시지·`flow_status`·웹 UI가 같은 구조를 그리는 공용 렌더러, (d) 그 구조를
탐색해 채우는 공용 프로시저 `ask-user`.

#### 형식 선언

최상위 키 `question_types:`(이름 → 선언). 재사용 방식은 `collection_types`(2.7
「재사용」)와 같다: 이 파일과 `include`한 파일(포함의 포함까지)의 선언을 이름으로
찾고, 같은 이름이 두 파일에 있으면 컴파일 오류다.

```yaml
question_types:
  decision:
    description: 여러 선택지 중 하나를 고르는 결정
    options: options              # 답이 되는 선택지 목록 필드
    recommendation: recommendation  # 권장안 필드(선택)
    fields:
      problem:
        type: text
        required: true
        label: 문제
        help: 결정할 문제를 한두 문장으로 단순화해 쓴다. 배경 설명은 넣지 않는다
      options:
        type: list
        required: true
        min: 2
        label: 선택지
        help: 실제로 고를 수 있는 선택지를 모두 쓴다
        item:
          name:    {type: name, required: true, label: 이름, help: 답으로 쓰는 짧은 식별자}
          summary: {type: str, required: true, label: 내용, help: 이 선택지가 하는 일}
          risk:    {type: text, required: true, label: 위험, help: 이 선택으로 생길 수 있는 문제와 그 가능성}
          outcome: {type: text, required: true, label: 결과, help: 이 선택으로 얻는 상태}
          reversibility:
            type: enum
            choices: [reversible, costly, irreversible]
            required: true
            label: 가역성
            help: 되돌릴 수 있는가. costly는 되돌릴 수 있으나 비용이 드는 경우
          reverse_how: {type: text, label: 되돌리는 방법, help: reversible·costly일 때 되돌리는 절차}
      recommendation:
        type: ref
        of: options
        required: true
        label: 권장안
        help: options의 name 중 하나
      why:
        type: text
        required: true
        label: 권장 이유
        help: 권장안을 고른 근거. 다른 선택지보다 나은 점을 위험·가역성 기준으로 쓴다
```

형식 선언의 키:

| 키 | 의미 |
|---|---|
| `description` | 형식 설명. 작성 지침의 첫 줄이 된다 |
| `fields` | 필드 이름 → 필드 선언. 순서가 렌더링 순서다 |
| `options` | 필수. `fields` 안의 `list` 필드 이름. 그 항목 목록이 답의 선택지가 된다. 그 필드의 `item`에는 `type: name`인 `name` 필드가 있어야 한다 |
| `recommendation` | 선택. `fields` 안의 `ref` 필드 이름. 렌더러가 그 선택지를 권장안으로 표시한다 |

필드 선언의 키: `type`(필수), `required`(기본 false), `label`, `help`, `choices`
(`enum`만), `item`(`list`만, 항목의 필드 선언 매핑), `min`·`max`(`list`의 항목 수),
`of`(`ref`만, 같은 형식의 `list` 필드 이름).

| type | 값 |
|---|---|
| `str` | 한 줄 문자열 |
| `text` | 여러 줄 문자열 |
| `name` | 옵션 이름 규칙(ask 옵션과 같은 정규식, `abstain`·`approve`·`decline` 금지)을 따르는 문자열. 같은 목록 안에서 대소문자를 무시하고 중복 금지 |
| `int`, `bool` | 정수, 참/거짓 |
| `enum` | `choices` 중 하나 |
| `list` | `item` 선언을 따르는 매핑의 목록. 항목 안에 다시 `list`를 둘 수 없다(한 단계) |
| `ref` | `of`가 가리키는 목록의 항목 `name` 중 하나(대소문자 무시 비교, 정의된 철자로 정규화) |

컴파일 오류: 모르는 type, `enum`에 `choices` 없음, `list`에 `item` 없음,
`ref`의 `of`가 같은 형식의 `list` 필드가 아님, `options`·`recommendation`이 가리키는
필드가 없거나 type이 맞지 않음, `options` 필드의 `item`에 `name` 필드 없음, 형식
이름이 returns 기본 형식 이름(`str`, `int`, …)과 같음.

항목을 더하는 방법: `fields`(또는 `options` 필드의 `item`)에 필드 선언 한 줄을
더한다. 검증, 렌더러, 웹 UI, `ask-user`의 작성 지침이 모두 따라간다. 선언에 없는
필드가 들어온 brief는 거절한다(오타가 조용히 버려지는 것을 막는다).

#### 검증과 정규화(`question.validate`)

`validate(brief, qtype) -> (normalized, errors)`. `errors`는 `["options[1].risk:
required", …]` 형태로 필드 경로를 단다. 정규화는 `ref`·`name` 철자 맞춤과 문자열
앞뒤 공백 제거다. 검증은 두 곳에서 같은 함수를 쓴다:

- returns 형식 `question:<형식>`(아래)으로 보고된 값 — `flow_report` 시점.
- `ask.brief`의 값 — ask가 열릴 때.

렌더러는 열린 ask 레코드에 저장된 정규화된 값을 그리며 다시 검증하지 않는다.

#### returns 형식 `question:<형식>`

작업의 `returns` 필드 형식으로 `question:NAME`을 쓸 수 있다. NAME은 형식 이름이거나
`$params.<p>`다. 보고된 값의 그 필드는 해당 형식으로 검증되고, 실패하면 보고가
거절된다(다른 형식 오류와 같은 경로, 드라이버가 고쳐서 다시 보고한다).
`$params.<p>`는 보고 시점에 작업이 속한 프로시저의 params(2.2 「프로시저 params
기본값」)로 해석한다. 리터럴 이름은 컴파일 시점에 존재를 검사하고, params 참조는
호출 지점의 `with` 값이나 기본값이 리터럴이면 컴파일 시점에, 그렇지 않으면 보고
시점에 검사한다. 끝에 `?`를 붙이면 생략할 수 있다.

#### ask.brief와 ask.format

```yaml
ask:
  brief: "${result['ask-frame'].value.brief}"   # 앞 작업 결과의 참조. 한 개의 ${...}만
  format: decision                # 형식 이름 또는 ${params.format}
  # prompt: 생략 가능. 쓰면 brief 앞에 붙는 머리말이 된다
  # choices: [proceed, hold]      # 선택. 선택지 이름 집합을 고정한다(아래)
  # require_reason: true          # 선택. 모든 답에 이유를 요구한다
  from: [...]
  otherwise: human
  timeout: 900
```

- `brief`는 문자열 하나이며 전체가 `${...}` 값 참조 하나여야 한다(문자열 렌더가
  아니라 값을 그대로 읽는다). 안은 식(2.4)이고 `$`는 생략할 수 있다. 작업 결과는
  `result['<작업>'].value.<필드>`로, `waterfall` 안에서 바로 앞 작업의 값은
  `prev.<필드>`로 읽는다.
- `format`이 있으면 `brief`가 있어야 하고, 반대도 같다.
- `brief`를 쓰면 `prompt`는 선택이다. `options`·`on_decline`은 함께 쓸 수 없다
  (컴파일 오류 — 선택지는 brief에서 온다).
- `choices`(선택): 선택지 이름 목록. 두면 brief의 선택지 이름 집합이 이 목록과
  같아야 한다(대소문자 무시). 정의가 답에 따라 분기해야 하는 지점에서 쓴다 — 선택지
  이름이 정의에 고정되어야 `cond`가 그 이름으로 갈라질 수 있다. 없으면 brief가
  선택지 이름을 정한다.
- `require_reason`(선택, 기본 false): 참이면 선택지 답에도 reason이 필요하다(없으면
  답을 거절한다). `choose`의 `require_reason`과 같은 역할이다. brief가 없는 ask에는
  쓸 수 없다(컴파일 오류). 이 요구는 에이전트와 응답자(`flow_answer`)의 답에만
  적용된다. 사람의 채널(`claunch cflow2 approve`·`select`, 웹 UI, `caller=user`)로 들어온
  답은 reason을 생략할 수 있다. `choose`의 `require_reason`과 `reframe`도 같다.
- `format`·`choices`·`require_reason`·`from`은 리터럴 대신 `${params.<p>}` 참조
  하나를 받을 수 있고, 런타임이 ask를 열 때 프로시저 params로 해석한다(아래
  `ask-user`).
- `otherwise: self:<option>`은 `choices`가 있을 때만 쓸 수 있고 `<option>`은 그 안에
  있어야 한다.
- ask가 열릴 때(`_open_ask`): 참조를 평가하고 형식으로 검증한다. 참조가 null이거나
  검증에 실패하면 ask를 열지 않고 작업이 `fail`로 끝난다(value `{reason, errors}`,
  저널 `ask_brief_invalid`). 다만 `choices`가 고정된 ask에서 실패 사유가 선택지 목록
  불일치뿐이면 엔진이 질문을 구성한 앞 작업(같은 seq의 바로 앞 자식)을 한 번 다시
  열고, 그 프롬프트 끝에 엔진 오류문(`the brief's options (...) must be exactly the
  fixed choices (...)`)을 덧붙인다(저널 `ask_reframe`). 그 보고도 어긋나면 그때는
  위와 같이 `fail`로 끝난다. 상한은 seq 인스턴스마다 1회이고, 상한과 오류문은
  워크플로가 선언하는 키가 아니라 엔진 내부 상태다. 성공하면 레코드에 `format`, `brief`(정규화된 값),
  `options`(brief의 선택지에서 만든 `[{name, outcome: ok, description: summary}]`)를
  저장한다. 레코드의 `kind`는 `decision`이다.
- 답: 선택지 이름. 작업은 결과 `ok`로 끝나고(옵션별 결과로 갈라지지 않는다 — 이름이
  정의에 고정되지 않으므로) value는 `{decision, reason, by, ask, brief}`다. 분기는
  다음 노드가 `$result.<작업>.value.decision`으로 한다.
- 답 `reframe`: brief가 있는 ask는 선택지 외에 `reframe`을 하나 더 받는다(사람과
  `from` 응답자 모두). 「제시된 선택지가 문제에 맞지 않는다」는 답이며 reason이
  필수다. 작업은 결과 `reframe`(value `{reason, by, ask, brief}`)으로 끝난다.
  `ask-user`는 이 결과를 받아 탐색을 다시 한다(아래). 그래서 형식의 선택지 이름으로
  `reframe`은 쓸 수 없다(`name` 형식의 금지 목록에 포함).

#### 공용 렌더러(`cflow2/question.py`)

| 함수 | 쓰는 곳 | 내용 |
|---|---|---|
| `render_text(brief, qtype, *, width=None)` | `asks.question_text`(메시 decide 메시지), `claunch cflow2 status`·`approve`의 질문 출력, `flow_status`의 `asks[].question_text` | 아래 순서의 평문 |
| `to_json(brief, qtype)` | `GET /api/cflow2/run`의 `asks[].question`, 웹 UI | `{format, sections: [...], options: [...], recommended}` |
| `guide(qtype)` | 식 함수(2.4), `ask-user`의 탐색 프롬프트 | 형식 선언에서 만든 작성 지침 |

렌더링 순서는 선언 순서를 따르고, 필드의 역할로 표현이 정해진다:

1. `options` 필드보다 앞의 필드: `label` 머리말과 값.
2. `options` 필드: 선택지마다 한 행. 열은 `item`의 필드 순서(`name` 제외). 텍스트
   렌더는 선택지마다 블록(`- <name>: <summary>` 뒤에 `  <label>: <값>` 줄들)이고,
   JSON은 `{kind: "table", columns: [{field, label}], rows: [...]}`다.
3. `recommendation` 필드: 권장안. 텍스트는 `권장: <name>`, JSON은
   `recommended: <name>`이고 해당 선택지 행에 `recommended: true`.
4. 나머지 필드: 1과 같은 머리말과 값.

`to_json`의 `sections` 항목은 `{field, label, kind: "text" | "table" | "choice",
value}`다. 웹 UI는 이 목록을 순서대로 그리고, 답 버튼은 `options` 순서로 놓으며
권장안 버튼에 표시(`recommended` 클래스와 「권장」 라벨)를 단다. `reframe` 버튼은 맨
끝에 두고 reason 입력을 요구한다. 웹 UI는 형식 이름별 코드를 두지 않는다.

`guide(qtype)`의 출력: `description` 한 줄, 그 아래 필드마다
`- <label>(<field>, <type>, 필수|선택): <help>`, `list`는 항목 필드를 들여 쓰고
`min`·`max`·`choices`를 덧붙인다. 마지막 줄은 보고 형식(`{<field>: …}` JSON 뼈대)이다.

#### 식 함수 `guide`

`guide(NAME)`은 형식의 작성 지침 문자열이다(2.4의 함수 목록에 추가). 프롬프트에서
`${guide($params.format)}`처럼 쓴다. 프롬프트의 값 참조 렌더는 `${...}` 안이 함수
호출로 시작하면 `$`를 앞에 붙이지 않는다. 형식 선언은 차트에 실려 있으므로(IR
`meta.question_types`) 런타임이 형식 이름으로 찾는다. 모르는 이름이면 렌더하지 않고
참조를 그대로 둔다(2.2 렌더 규칙).

#### `kind: library`

정의 종류에 `library`를 더한다. `fragments`, `rules`, `procedures`,
`collection_types`, `question_types`만 가질 수 있고 `body`·`nodes`가 없다. 시작할 수
없고 `call`의 대상이 될 수 없으며, `include`의 대상으로만 쓴다. 목록 API와 새 세션
폼의 워크플로 목록에 나오지 않는다.

#### `ask-common.yaml`

`kind: library`. `question_types.decision`(위 선언)과 프로시저 `ask-user`를 둔다.
`improv-common`이 `include: [ask-common]`으로 가져오므로 `improv-common`을 포함하는
정의는 따로 포함하지 않아도 된다.

```yaml
procedures:
  ask-user:
    params:
      topic:   {type: str, required: true}   # 무엇을 결정하는가
      context: {type: str, default: ""}      # 탐색에 쓸 근거·위치
      format:  {type: str, default: decision}
      choices: {type: list, default: null}   # 선택지 이름을 고정할 때
      from:    {type: list, default: null}   # ask.from과 같은 후보 목록. null이면 사람만
      require_reason: {type: bool, default: false}
      nudge:   {type: str, default: ""}      # ask-pose 프롬프트에 실을 지시 문구. 빈 값이면 없음
    returns:
      ok:      {decision: str, reason: "str?", by: str, brief: dict}
      reframe: {reason: str, brief: dict}    # 세 번째 답도 reframe인 경우
    nodes:
      ask-frame:   {prompt: …${guide($params.format)}…, returns: {ok: {brief: "question:$params.format"}}}
      ask-reframe: {prompt: …앞 답의 이유와 앞 질문…, returns: {ok: {brief: "question:$params.format"}}}
      ask-pose:   # prompt: 사용자의 답을 기다린다. … ${params.nudge}
        ask: {brief: "${prev.brief}", format: "${params.format}", choices: "${params.choices}",
              from: "${params.from}", otherwise: human}
    body:
      - try: {waterfall: [ask-frame, ask-pose]}
        catch:
          reframe:
            try: {waterfall: [ask-reframe, ask-pose]}
            catch:
              reframe:
                try: {waterfall: [ask-reframe, ask-pose]}
                catch: {reframe: {return: reframe, value: …}}
      - {return: ok, value: …}   # ask-pose의 decision, reason, by, brief
```

- `ask-frame`은 드라이버가 실행한다(inline). 반환한 brief는 returns 형식
  `question:$params.format`으로 검증되므로, 형식에 맞지 않는 brief는 보고 시점에
  거절되고 드라이버가 고친다.
- `body`는 `ask-frame` → `ask-pose`를 최대 3회(첫 탐색과 reframe 2회) 반복한다.
  반복 조합자(`loop`) 대신 `try`/`catch`를 세 단으로 쓴 이유: `loop`가 상한에 닿으면
  `loop_limit`으로 사람을 기다리는데, 여기서는 세 번째 reframe이 결과 `reframe`으로
  끝나야 한다.
  `ask-pose`가 `ok`로 끝나면 프로시저가 `ok`(value는 `ask-pose`의 value에서
  `decision, reason, by, brief`)로 끝난다. `reframe`으로 끝나면 그 reason을 다음
  회차의 `ask-frame` 프롬프트에 넣고 다시 탐색한다. 3번째 `reframe`이면 프로시저가
  결과 `reframe`으로 끝나고, 처리는 부르는 쪽의 `on`·`catch`가 한다(없으면 비-ok
  결과의 일반 규칙). 프롬프트 문구의 정본은 `ask-common.yaml`이다.
- `ask-pose`는 `format`·`choices`·`from`·`require_reason`을 params 참조로 받는다.
  `from`은 ask를 열 때 v1 파서로 검증한다. 리터럴이면 컴파일 시점에 검증한다.
- `ask-frame`·`ask-reframe`은 `effects: [fs.read]`, `ask-pose`는 `effects: []`(답을
  기다리기만 한다)를 선언한다.

부르는 쪽 — 답으로 갈라질 때는 `cases`를 쓴다(claunch-yq80p.11):

```yaml
- call: ask-user
  with:
    topic: 이 회차의 범위를 어디까지로 할지
    context: "$result['intake'].value.summary"
  bind: scope_decision           # 선택: ask-user의 ok 값(decision, reason, by, brief)
  cases:
    narrow: work-narrow
    full: [work-full, report]
    skip: []                     # 아무것도 하지 않는 선택지도 명시한다
  on: {reframe: …}               # on은 결과 처리기로만 쓴다
```

#### `cases`: 선택지별 분기

`call: P` 옆의 `cases: {<선택지>: <트리>}`는 선택지 이름과 그 분기를 한 자리에
쓴다. 손으로 쓴 `cond`(`$data.x.decision == '…'`)와 달리 선택지 이름의 오타가
컴파일을 통과하지 못한다 — 이름이 정의되는 곳이 `cases`의 키 하나뿐이다.

- 펼침: `seq[call P(with.choices = cases의 키), cond(P의 decision마다 그 트리)]`.
  IR에서 묶음 `seq`가 `cases: [키…]`를 싣는다. 노드의 `id`·`on`은 묶음에 붙고,
  `bind`는 안쪽 `call`에 붙는다(P의 ok 값이 묶인다).
- `cases`의 키가 `choices`의 유일한 출처다. 같은 `call`에 `with.choices`가 있으면
  컴파일 오류다.
- 표기: 답은 정의의 표기로 돌아온다. brief의 선택지 이름은 고정된 `choices`와 대소문자를
  무시하고 맞춰 보고, ask가 열릴 때 정의의 표기(`local`)로 바꿔 저장한다(권장안도).
  그래서 brief가 `Local`이라 써도 결정은 `local`이고 `cases`의 가드(정확 비교)가 맞는다.
- 예약 이름: `fail`과 P의 `returns`가 선언한 ok 외 결과 이름(`ask-user`의 `reframe`)은
  선택지로 쓸 수 없다(컴파일 오류, 대소문자 무시). 그 결과는 `on`·`catch`로 다룬다.
- `else`가 없다: P가 `cases` 밖의 `decision`으로 끝나면 런은 `no cond branch matched`로
  실패한다. 실제 ask는 답이 `choices`로 제한되어 이 경우가 없고, 선언 모양만 맞춘
  다른 프로시저에서 생길 수 있다.
- `cases` 호출에 `id`를 붙이면 `$result.<id>.value`는 고른 분기의 값이다(묶음 `seq`의
  값). `decision`은 `bind`(안쪽 `call`의 값)로 읽는다. `on: {ok: …}`은 분기 뒤에 돈다.
- 모든 선택지에 트리가 있어야 한다. 아무것도 하지 않는 선택지는 `[]`로 쓴다
  (`null`은 오류). 이름 규칙은 결과 이름과 같고 대소문자를 무시한 중복은 오류다.
- 대상: `choices` param과 `decision` 필드를 담은 `ok` 반환을 선언한 프로시저만
  (`ask-user`가 그렇다). 선언 기반이며 일반 디스패치는 이 범위 밖이다.
- 트리는 호출 지점의 텍스트이므로 호출 지점의 범위에서 컴파일한다(작업 이름,
  `continue`·`break` 대상, `return`). 2.2 「블록 인자와 splice」와 같은 규칙이다.
- `on`은 그대로 결과 처리기다: P가 `ok`가 아닌 결과(`reframe`, `fail`)로 끝나면
  `cases`가 아니라 `on`·`catch`로 간다.

#### 검사(`check.py`)

| 코드 | 수준 | 조건 |
|---|---|---|
| `unknown-question-type` | 오류 | `ask.format` 또는 returns `question:NAME`의 리터럴 이름(또는 컴파일 시점에 리터럴로 해석된 params 값)이 차트의 `question_types`에 없음 |
| `ask-format-without-brief` | 오류 | `format`만 있거나 `brief`만 있음 |
| `ask-brief-with-options` | 오류 | `brief`와 `options`(또는 `on_decline`)를 함께 씀 |
| `ask-brief-ref` | 오류 | `brief`가 `${...}` 참조 하나가 아님 |
| `ask-choices-mismatch` | 오류 | `otherwise: self:<option>`의 옵션이 `choices`에 없음, 또는 `choices` 없이 `self:<option>` |
| `delegated-ask` | 오류(기존) | 위임 단위 아래의 ask. `ask-user` 호출도 ask를 포함하므로 같은 규칙에 걸린다 |

오류 중 컴파일 단계에서 판정하는 것(형식 선언 자체의 오류, `brief`/`options` 동시
사용)은 `FrontendError`이고, 차트 전체를 봐야 하는 것(형식 이름 해석)은 `check`의
Finding이다.

#### 저장과 전달

- IR: `meta.question_types`에 컴파일러가 해석한 형식 선언 전체를 싣는다(포함한
  파일의 것 포함). 작업의 `ask`에 `brief`, `format`, `choices`가 실린다.
- ask 레코드(`state.json`의 `asks`): `format`, `brief`, `options`. `kind`는
  `decision`.
- `flow_status`의 ask 항목(`GET /api/cflow2/run`의 `run.asks`도 같다): `format`,
  `brief`, `question_text`(`render_text`), `question`(`to_json`), `intro`(ask의
  `prompt`, 없으면 빈 문자열), `require_reason`. 레코드의 `prompt`는 `intro`와
  `question_text`를 이은 것이라 `question`을 모르는 화면도 질문 전체를 보인다.
- CLI `claunch cflow2 status`는 `question_text` 전체와 답 목록을 출력한다.
- 메시 decide 메시지(`asks.question_text`): brief가 있으면 질문 본문 자리에
  `render_text`를 넣고 답 목록에 선택지와 `reframe`을 싣는다. 본문을 싣는 것은
  아래 「응답자에게 보내는 본문」의 폴백일 때뿐이다 — 그 밖에는 본문(레코드의
  `prompt`, `render_text` 포함)을 `flow_asks`에서 읽으라는 줄이 그 자리에 선다.
- `flow_answer`·`flow_approve`·`POST /api/cflow2/approve`·`claunch cflow2 approve
  --option`이 선택지 이름과 `reframe`을 받는다. `reframe`에 reason이 없으면 거절한다.

#### 적용 범위

`improv-worker-v2`의 `chooser: user` 선택 여섯 개(`issue-decision`,
`cut-unreachable-choice`, `landed-unclear-choice`, `rework-decision`, `settle-stall`,
`end-decision`)는 같은 id의 `call: ask-user`(`choices`로 원래 옵션 이름을 고정,
`require_reason: true`, `from` 없음)와 `$data.<bind>.decision`으로 갈라지는 `cond`로
바뀌었다. 원래 옵션의 설명은 `topic`에 「선택지:」 줄로 옮겼다.
그 뒤 `settle-stall`은 사람의 질문에서 빠졌다(claunch-2wneb): 지금은 `chooser: agent`
choose(`proceed` | `act`, `require_reason`)이고, 남은 항목의 처분은 그 다음의
`end-decision`이 사람에게 묻는다. 그 뒤 `settle-stall`은 없어졌다(claunch-qau1c):
정산 판정은 데몬이 60초마다 도는 probe `claunch gate settle-ready`(`settle-probe`
wait, 30분 상한)가 하고, 남은 항목·주체·명령은 `data.settle_probe`로
`end-decision`의 brief에 실린다.
`test-continue-gate`(claunch-uucld, 착지 트리 측정의 keep-continue 선택 문)는 claunch-az237.8.4에서 없어졌다: preview_land 측정도 헤더바의 Defer로 결과 대기를 한다. 허용 목록은 `tests/test_cflow2_improv_worker.py`의 `USER_CHOOSE_ALLOWED`다.

루프의 몸통은 합류형이다(claunch-fnu6g.8, 사용자 결정 th-468227): `tests-launch`가 측정 실행을 띄우고(구현 `improv-work-v2`의 implement가 이미 띄웠으면 같은 실행에 붙는다 — 런치 소유자는 한 곳이고, 실행의 done 파일은 실행마다 다른 이름 `$CLAUNCH_SCRATCH/<measure>-launch-<stamp>.exit`이며 tests-wait과 targeted-test는 포인터 `<measure>-launch.current`가 가리키는 그 경로를 읽는다 — claunch-asfp8, 지난 회차의 done 파일이 이번 회차의 결과로 읽히지 않는다; implement는 구현 앞에서 measure를 재고 preview 회차에는 띄우지 않는다 — claunch-dkoie), `tests-join`(concurrent `settle: all`)이 `tests-wait`와 `review`를 함께 기다린 뒤 `targeted-test`가 그 실행의 결과를 걷는다. 회차의 측정 종류는 진입의 `tests-measure`가 한 번 정하고, 루프의 `tests-route`가 `tests-preview`(착지 트리, `preview-launch.current`)와 `tests-direct`(자기 트리, `targeted-launch.current`) 두 프로시저로 라우팅한다 — 아래 「테스트 측정 종류」 절. `tests-wait`의 프로브는 `claunch gate targeted-done --current <포인터>`이고, 포인터가 없거나 이 회차의 시작보다 오래됐으면 2(판정 불가)를 낸다(게이트는 프롬프트와 달리 템플릿을 풀지 않으므로 `--since`를 주지 않으면 run data `$CFLOW_DATA_ROUND_START`의 `since`를 쓴다). done 파일 없이 pid가 사라진 실행(exit 3)이나 판정 불가(exit 2)가 `undecided_max` 세 번 이어지면 wait가 `undecidable`로 끝나 `on`이 `cannot-tell`을 올린다 — `tests-gate`의 catch가 `tests-cannot-tell`로 보내 이슈에 `TESTS CANNOT TELL @ <해시>`를 남기고, 회차는 수치 없이 커밋으로 간다. 통과로 접지 않는다. 창의 세션당 targeted 폭 1 때문에 리뷰가 preview_land 측정도 필요로 하는 회차는 두 측정이 동시에 창을 들지 못한다(둘째가 큐에 선다) — 합류형이 줄이는 것은 회차 지연이고 머신 처리량이 아니다.

사람의 창 판정 가운데 skip은 통과도 실패도 아니다(claunch-fnu6g.9). 영수증의 `ran`이 false이고 `human_verdict.verdict`가 `skip`이면 `targeted-test`는 수치를 비운 채 `skipped: true`·`skip_reason`·`skipped_by`·`receipt`·`done`으로 보고하고(합계를 0으로 적지 않는다 — 그것이 초록으로 접히는 길이다), 루프의 `until`이 그 값으로 먼저 끝난다(재측정하지 않는다). 합류 뒤의 `cond`가 그 보고를 `test-skipped-user`로 보내고, 그 노드가 커밋 전 HEAD 기준으로 이슈에 `TESTS SKIPPED @ <HEAD>: user — <사유> — receipt: <경로> — files: <바뀐 파일>` 마커를 남긴 뒤 회차는 커밋과 정상 착지 경로로 간다(claunch-az237.33). 착지 결정의 확인 2가 사유가 `user — `로 시작하는 생략 마커를 이미 유효한 근거로 받으므로(claunch-az237.8.1) 그 회차는 착지 요청을 세운다 — 결과 대기(`pending_tests`)에 올려 draft PR로 멈추지 않는다(실측: gds6 PR #240). 그래서 표적 실행 중의 skip은 `pending_tests` 항목을 만들지 않는다. `pending_tests`의 `skipped` 상태는 결과 대기에 올렸던 실행(헤더바 defer)을 나중에 사람이 skip한 경우에 남는다 — 회차 경계 `pending-collect`가 영수증을 읽어 status `skipped`로 옮긴다. `skipped`는 정식 상태이고 settled다 — 60초 watch가 프로브하는 대상(unsettled)에서 빠지므로 finished로 되돌아가지 않고, `count()` 식이 세는 running·lost·finished·green 어디에도 들지 않아 회차 종료를 막지 않는다. green이 아니므로 land-only 회차의 착지 대상이 되지 않고, red처럼 착지를 막지도 않는다. 집계는 `pending_tests`가 `lifecycle.reset_at`을 선언하지 않아 회차 경계에 초기화되지 않는다는 사실에 기대고, 그 자리에 reset_at을 더하면 settled 항목이 사라져 이 증거가 없어진다 — 선언 옆 주석이 그 조건을 적는다. 같은 규칙이 재측정(`integration-validation`)에도 적용되어, skip된 재측정은 마커(`TESTS SKIPPED @`)만 남기고 초록으로 세지 않는다. 판정 전문은 `test-policy` 팩의 「사람의 창 skip은 red도 초록도 아니다」 절이다.

회차 경계의 수집에서 초록 경로를 엔진으로 내리는 어휘는 아직 서지 않았다
(claunch-vrlus). 판정 명령 `tools/pending_verdict.py`는 그 준비다 — 셸에서 단독으로 돈다:

    uv run --no-sync python tools/pending_verdict.py \
        --branch <항목 key> --done <done 경로> --receipt <영수증 경로> --tip <항목 tip> \
        [--measure preview|targeted --target-tip <항목 target_tip>]

한 줄 JSON(`branch`·`verdict`·`code`·`tree`·`tip_tree`·`tip_match`·`receipt`·`done`·
`new_failed`·`passed`·`failed`·`ran`·`human_verdict`·`measure`·`why`)을 내고
**언제나 exit 0**이다 — 판정 실패가 회차를 죽이면 폴백 갈래가 설 기회가 없다.
verdict는 다섯이다: 영수증의 트리가 항목의 tip 트리와 같고 새 실패가 0이면
`green`(종료 코드는 판정이 아니다 — 기존 실패만 있는 실행은 exit 1이고 green이다),
새 실패가 있으면 `red`, `ran`이 false이거나 사람이 skip했으면 `skip`, 영수증이 다른
트리를 쟀으면 `stale`, 영수증·tip을 읽을 수 없으면 `unknown`.

`--measure preview`면 tip-tree 비교 대신 영수증의 `base`를 `--target-tip`과
대조한다(착지 트리는 merge 결과라 tip tree와 같을 수 없다). `--receipt`가 비면
실행의 증거에서 영수증을 찾는다: preview는 로그의 마지막 `landing tree:` 줄이
가리키는 트리, targeted는 항목 tip의 트리로 `changed_tests.py`의 영수증 디렉터리를
읽는다. `measure`가 없는 옛 항목은 종전대로 tip-tree로 판정한다.

그 판정을 정의에 잇는 일은 열려 있다: `do: run`은 태스크 노드에만 설 수 있고
(`process.run` effect를 그 노드가 선언해야 한다 — claunch-s6559), 태스크는
에이전트 보고로 끝난다. 그러므로 run+set을 한 노드에 두어도 그 노드의 턴은 남고,
바꾸려던 「에이전트 턴 없는 초록 회차」가 서지 않는다(실측: run이 실행된 뒤에도
노드가 `tasks`에 남는다). 남은 자리는 엔진이 실행하는 스텝(에이전트 보고를 받지
않는 run/set)의 어휘다 — `tests/test_cflow2_improv_worker.py`의
`test_a_task_node_with_do_run_still_waits_for_the_agent`가 그 사실을 고정한다.

### 테스트 측정 종류 (measure)

워커 런이 지금 도는 측정이 무엇인지를 값으로 관리한다(claunch-dkoie, 사용자 결정
th-c35a1d). 진입의 `tests-measure`가 `measure: preview | targeted`와 함께
`target_ref`·`target_tip`·`ahead`·`code`·`why`를 `data.tests_measure`에 남기고,
그 한 값이 네 자리를 함께 정한다:

| 자리 | 읽는 값 | 하는 일 |
|---|---|---|
| `tests-route` | `data.tests_measure.measure` | `preview`면 `tests-preview`, 그 밖이면 `tests-direct`를 부른다 |
| `tests-launch`·`targeted-test` | 같은 값 | 띄울 명령과 걷을 영수증(착지 트리/자기 트리)을 고른다 |
| `test-continued` | 같은 값 | `pending-measure`가 대기열에 올리기 직전에 `data.pending_measure`로 옮겨 두면 `pending_tests` 항목에 그대로 실린다(표적 실행 중의 skip은 대기열에 오르지 않는다 — `test-skipped-user`가 착지 요청으로 보낸다, claunch-az237.33) |
| `pending-collect`·`pending_verdict.py` | 항목의 `measure` | `preview`는 영수증의 `base`를 항목의 `target_tip`과, `targeted`는 영수증의 `tree`를 tip tree와 대조한다 |

계산은 셸 없이 `do: run`의 argv로만 한다: upstream(`git rev-parse --abbrev-ref
--symbolic-full-name @{upstream}`)이 있으면 그 ref, 없으면 branch-setup의 `base`를
대상으로 `git rev-list --count <ref> --not HEAD`(parse: json)를 잰다. 식 언어에
연결 연산자가 없으므로 `HEAD..<ref>`를 조립하지 않는다. 판정 불가(count가 JSON으로
파싱되지 않는다, 대상 ref를 읽을 수 없다)는 **preview**로 접는다 — 뒤처진 브랜치를
자기 트리에서만 잰 초록은 통합을 보증하지 않는다.

대상 신선도: `remote-setup`이 이미 origin을 fetch하고 upstream을 `origin/<base>`로
세웠으므로 진입에서 다시 fetch하지 않는다. 그 추적 ref가 회차 중 낡을 수 있고,
`ahead=0`으로 direct가 되면 `preview_land --expect-base`가 잡을 기회도 없다는 것이
이 가정의 한계다(값의 `why`에 계산 시점을 남긴다).

`preview` 회차는 `preview_land`가 표적 모듈을 그대로 돌리므로 자기 트리에서 같은
모듈을 한 번 더 돌리지 않는다. 그 중복은 구현 쪽에서도 없앴다(claunch-dkoie):
`improv-work-v2`의 body가 `implement` 앞에서 같은 진입 계산을 해(`tests-measure`,
실패하면 `tests-measure-fallback`) `data.work_measure`에 세우고, `work-launch`가 그
값을 `data.work_launch.launch`로 옮긴다. `implement`는 그 값이 false(preview)면
표적 실행을 띄우지 않고, true(targeted)면 지금처럼 구현 끝에 띄운다
(claunch-fnu6g.8의 이득). 두 계산의 입력은 같다 — work 노드의 `flow_call`이
`branch-setup`의 `mode`·`base`를 `with`로 넘기고 `work-measure`가 그것을
`tests-measure`에 그대로 준다. 그래서 남는 갈래는 하나뿐이다: 구현 뒤에 대상이
움직여 targeted→preview로 뒤집히면 구현의 표적 실행과 preview_land가 함께 서고,
그 실행의 영수증은 쓰이지 않는다. 이 한 갈래만 문면이 「한 번 더 돌지 않는다」의
예외다. done 경로도 실행마다 다르고(`<measure>-launch-<stamp>.exit`), 포인터는
`preview-launch.current` / `targeted-launch.current`로 갈라 두 프로시저가 같은
파일을 재지 않는다. pending_tests 레코드는 push 시점에 자기 done 경로를 들고
있으므로 앞 회차의 미정산 항목도 자기 파일을 계속 폴링한다(claunch-asfp8).

대기열에 결과만 남았을 때 회차 루프가 서는 `pending-wait`의 `until`은 세 사건을
기다린다: `finished`·`lost`가 생겼거나, 도는 실행이 더 없는데 마지막 항목이
`skipped`·`dropped`로 정착했거나, 도는 실행도 수집할 결과도 없이 착지할
`green`만 남았을 때다(claunch-jsnxt). 셋째는 `running == 0`을 함께 걸어
실행이 남아 있는 동안 참이 되지 않는다 — 스핀 방지 규칙은 그대로다. green으로
깨어나면 회차 경계 수집(`pending-wait-collect`·`pending-collect`)은 걷을 것이
없고, `queue-recheck`가 `land-round`를 골라 착지 회차를 연다. 그 회차의
`wrapup`이 `branch-setup`의 `covers` 목록으로 초록 항목을 `landed`로
정산하며, 정산을 빠뜨리면 `done` 가드(`green == 0`)가 서지 않아 같은 회차가
기다림 없이 반복된다.

착지 트리 측정(`tools/preview_land.py`, `measure: preview`)도 `tools/changed_tests.py`로 재는 회차와 같이 결과 대기를 헤더바의 Defer로 한다(claunch-az237.8.4가 `test-continue-gate`의 keep-continue를 없앴다). `tools/changed_tests.py`의 defer는 기본 on이라(사용자 결정 d1=A, claunch-tp3ih.1) `targeted-test`가 `--defer-aware`를 붙이지 않아도 되고(붙여도 받아서 무시한다), mode=main 회차는 표적 명령을 띄우는 쪽(`tests-launch`와 improv-work-v2의 implement 런치)이 내부 인자 `--no-defer`를 붙인다(사용자 결정 d-mode-main: 그 회차는 착지 절차를 건너뛰어 defer가 아끼는 대기가 없고, defer로 오른 항목이 settle-check를 막는다). preview_land는 측정이 끝난 뒤 할 일(`refs/claunch/preview/<브랜치>` 쓰기, 임시 워크트리 삭제)을 게이트의 숨은 인자 `--then-json`(`preview_land.py --finish-preview <spec>` 한 가지만 받는다)에 실어 보낸다. 그 단계는 측정한 프로세스에서 돈다: defer가 아니면 루트가, defer면 러너가 돌고, 기다리기만 한 루트와 exit 75로 끝난 루트는 돌리지 않는다. 그 단계가 ref를 쓰는 조건은 측정이 초록이고 후보 tip과 base가 측정 시작 때와 같은 것이다(다르면 ref 없이 종료 코드 5). red나 대기 timeout·cancel이면 ref 없이 워크트리만 지우고 done 파일에 종료 코드를 싣는다. 러너가 시작되기 전에 루트가 죽어 남은 워크트리는 다음 preview_land 실행이 리스(`<워크트리>.lease`)가 6시간 지난 것을 지운다. 번들·트레인은 측정 뒤 트리를 지우므로 기존대로 `--no-defer`를 쓴다. 사람이 Defer를 누르면 실행 중이든 창을 기다리는 중이든 루트는 러너에 창이나 대기 자리를 넘기고 exit 75로 끝난다. `targeted-test`는 그때 `deferred {done, pid, reason, by}`(러너의 done 파일·pid, 빈 사유는 `(none)`)로 끝나고, `tests-gate`의 catch `deferred`가 `test-continued`로 보낸다. pending_tests·pending_max·착지 요청의 계약은 그대로다. 대기 중 실행의 Defer는 요청이 `defer_queued`를 보낸 실행에만 열리고(`daemon/window.py` `judge`·`handoff`, `test_window.defer_waiting`), 이 변경 전의 데몬에서는 거절된다.
실행 중인 표적 테스트나 통합 요청 직전 재측정을 사람이 생략하는 런의 선택(`test-skip-gate`, claunch-dsr4o; `integration-test-skip-gate`, claunch-h1xil)은 claunch-az237.8.1에서 없어졌다. 그 생략은 세션 헤더바·Window 페이지의 window 판정(skip/reject)이고, 판정된 실행의 exit 코드와 영수증 `human_verdict`를 `targeted-test`(재측정이면 `integration-validation`)가 읽는다.
`workspace-gate`는 작업 위치의 불합치나 판정 불가에 대해 `current`,
`new-worktree`, `new-worktree-copy`, `override`, `take-over`, `retry`, `stop`
가운데 하나를 선택한다(claunch-fnu6g E). 선택지는 가산만 했다 — 이미 열린
질문은 종전 이름(`current`·`new-worktree`·`retry`·`stop`)과 의미 그대로
답한다. 질문은 먼저 그 워크트리의 기록된 소유자에게 간다(`from: [{owner:
true}]`, `timeout: 300`). 소유자가 없거나, 소유자가 이 런의 드라이버이거나,
소유자가 live가 아니면(held·exited) 기한을 쓰지 않고 곧바로 사람에게 간다.
`take-over`는 `by: user`라 사람만 고를 수 있고, 에이전트가 고르면 엔진이
거절하며 그 시도가 journal(`ask_person_only_refused`)에 남는다. `override`는
이 세션에 트리의 공동 기록자(co-writer) 권한을 주고, `take-over`는 트리
소유권을 이 세션으로 옮긴다 — 두 기록은 답이 확정될 때 엔진이 남긴다.
`new-worktree`의 사유에는 대상 저장소의 절대 경로(또는 `~/...`)를 적는다. 비우면
현재 저장소 —
런 저장 위치가 속한 저장소의 주 체크아웃(`git worktree list --porcelain`의 첫
항목, `claunch workspace current-repository`, `work_checkout.current_repository`)
— 에 만든다(claunch-wulwa, `input: optional`). 지금 트리의 미커밋 변경은 새
워크트리로 복사하지 않고 스크래치에 패치로 보관하며, 그 경로와
`git status --porcelain -uall` 목록을 이슈에 남긴다(D2). `new-worktree-copy`는
같은 준비에서 그 패치를 새 워크트리에 적용해 가져온다. 선택한 워크트리는 세션의
작업 위치로 기록하고, 런 저장 위치와 이슈 보드는 유지한다. 게이트가 고른
워크트리로의 세션 이동(`manager.migrate`)은 게이트 판정을 다시 읽는
`work_checkout.approved_move`가 트리를 낼 때만 일어난다(`POST
/api/sessions/<name>/activate-work-location`); 판정이 없으면 아무것도 옮기지
않고, 옮길 수 없는 harness는 그 자리에 남아 기록된 위치로 일한다. `stop`은 사람이
`resume`을 선택할 때까지 기다린다. 저장된 위치가 Git 저장소나 브랜치와
일치하지 않으면 검사와 착지 판정이 중단된다.
터미널 빠른 선택과 알림 카드는 `new-worktree`를 누르면 경로 입력창을 열고, 빈
칸으로 보내면 현재 저장소다. `input: required`로 컴파일된 옛 차트에서는 지금처럼
경로가 있어야 전송한다.
같은 형태의 승인이 뒤에 더해졌다(claunch-101wi). 에이전트의 자체 판정
(`chooser: agent`, `require_reason`)이 부정일 때만 서고, 거절(`decline`)은
`on_decline` 결과로 끝나 감싸는 `try`가 받는다:
`feasibility-gate`(worker-round의 `feasibility-check`가 `unjustified` — 일감과 코딩
승인 앞; 거절은 `infeasible` → `feasibility-hold`가 `HOLD:`를 남기고 batch를 빠져
wrapup으로)다. land의 `landing-channel`(`integration-request`·`await-landing` 바로
앞)이 `no-channel`이면 별도 게이트 없이 착지 대상 없음 질문 `landing-target-gate`를
`cause: no-channel`로 부른다(claunch-0poel — 예전의 사람 전용 `landing-channel-gate`를
대체했다). 답이 retry·merge-by-agent면 submit을 처음부터 다시 돌아 채널 점검이
다시 서거나 자기 착지로 가고, 나머지 답은 그 질문의 결과로 land를 끝낸다.
수신자가 워커가 들지 않은 메시(Router가 찾은 `found_in`)에만 있으면 `join-mesh`다
(gds6-l9uv): 사람만 답하는 `landing-channel-join-gate`가 300초 `timeout` 안에 서고
무응답은 승인과 같다. 승인하면 `landing-channel-join-open`이 그 메시에 가입해
수신자와만 잇고, 거절·가입 실패(`no-join`)는 no-channel과 같은 질문으로 간다.
채널 판정은 엔진의 프로브가 먼저 한다(claunch-1uvx5.5): `landing-channel-probe`가
`claunch gate landing-target --channel`을 한 번 실행하고, 그 종료 코드(0 connected,
1 수신자 없음, 3 `channel.join` 있음, 4 채널 없음)가 `landing-channel-decide`에서
`data.landing_channel.state`를 정한다. 그 밖의 코드(2 판정 불가, 프로브 시간 초과,
`--channel`을 모르는 낡은 게이트 사본)에서만 에이전트 선택 `landing-channel`이 서고,
그 선택도 같은 값을 쓴다. 갈래의 실행은 `landing-channel-apply` 하나가 한다.

착지 채널은 두 시점에 데몬이 연결한다(claunch-4ec0k). (1) 생성: v2 워커 자식은
`relation`이 `stacked`든 `independent`든 `onboard._join`이 `landing_route.Router`로
착지 수신자를 계산해 자식과 그 수신자 사이에 메시 링크를 만든다 — stacked는
`Router.stacked`(병합하는 조상, 없으면 leader로 강등), independent는
`Router.independent`(leader)다. 수신자가 병합하는 부모면 부모 링크가 이미 있으므로
새 링크는 생기지 않는다. 수신자가 자식의 메시에 없으면 링크를 만들지 않고 spawn
응답의 `why`에 그 사유를 적는다. (2) 착지: `landing-channel`은 먼저
`claunch gate landing-target --connect --json`(`POST /api/cflow2/landing-target/connect`)을
실행하고, 데몬은 라우팅 판정과 함께 런의 메시에서 워커와 수신자를 연결해
`channel`(`connected`, `opened`, `mesh`, `why`)로 답한다. 수신자가 런의 메시에 없으면
둘이 함께 든 다른 메시(`found_in` 먼저)에서 잇고(`channel.run_mesh`가 런의 메시),
그런 메시도 없으면 `channel.join`에 `found_in`을 실어 가입을 제안한다. 가입은
`--join`(`?join=1`)일 때만 하고, 워커로 들어가 수신자 외의 간선은 닫는다.
판정 종료 코드는 연결 결과와 무관하게 라우팅 판정이다. 같은 저장소의 착지를 받는
리더가 여럿이면(메시마다 리더) 모호함으로 거절하지 않고 세션 `created_at`이 가장
이른 리더(같으면 이름순)에게 보낸다(`Router.first_activated`). improv-coordinator-v2의 `assign`은 spawn 뒤
`claunch mesh members`로 `<자식> <-> <수신자>` 쌍을 확인한다.
`landing-review`·`peer-review`의 ask는 사용자가 아니라 다른 세션에 묻는 것이라
대상이 아니다. `improv-leader-v2`(claunch-yq80p.6)의 교대 종료 승인도 같은 방식으로
바꿨다(`wind-down-decision`: `call: ask-user`, choices `[end-shift, keep]`).

`rework-decision`은 이 여섯 중 유일하게 **조건부**다(사용자 지시 2026-10-26). 착지
거절 뒤의 되감기는 `rework-budget`(cond)이 `$visits['rework-gate']`로 가른다: 3회까지는
`rework-auto`를 지나 사람 없이 되감고, 3회를 다 쓴 뒤부터 `rework-decision`이 선다.
그 승인 하나가 다음 재작업 하나를 연다 — 승인도 같은 `rework-gate`를 지나므로
예산은 그대로 소진된 채로 남는다. `rework-gate`는 예산을 세는 자리이지 답을
기다리는 자리가 아니다(그래서 제목이 「재작업 예산 계수」다).

근거는 s1895의 실측이다: 이 게이트 하나가 회차를 20:28Z~03:29Z(약 7시간) 세웠다.
원래 사람 게이트로 둔 이유(`claunch-693w`)는 「자동으로 되감으면 거절 → 재작업 →
같은 거절이 사람 눈에 안 띈 채 돈다」였고, 예산 3회는 그 우려를 유한하게 만든다.

#### `self-improve-common.yaml` (claunch-c4e6f.1)

`kind: library`. 프로시저 `self-improve` 하나를 둔다: 세션이 스스로를 리뷰해
개선사항을 두 갈래(general·cflow)로 보고하고(`self-improve-review`), 사용자와
논의한 뒤(`self-improve-discuss`) 사람만 답하는 합의 게이트(`self-improve-align`,
`call: ask-user`, choices `[register, revise, drop]`)에서 register를 받은 항목만
label `self-improve`, assignee 없이 등록한다(`self-improve-register`). revise는
논의로 돌아가고, register·drop은 프로시저를 끝낸다. 자기는 `include: [ask-common]`을
한다.

```yaml
include: [self-improve-common]
...
- id: improve
  call: self-improve
  with:
    issue: "$data.claim.issue"   # 리뷰 전문(SELF-IMPROVE @)과 REGISTERED 마커가 붙는 이슈 — 선택, null이면 빈 문자열
    workflow: <정의 이름과 정본 경로, include한 파일>
    basis: <리뷰의 출발점이 될 기존 기록 — 선택, 비면 기록을 직접 읽는다>
# 결과: ok {issues?} — register면 등록(또는 덧붙인) 이슈 id, drop이면 없음
```

세션을 끝내지 않으므로 다음은 부르는 쪽이 정한다. `improv-worker-v2`는
`end-decision`의 답 `self-improve`에서 이 프로시저를 부르고(basis는 회고의
`RETRO @ <런 id>` 코멘트), 돌아오면 종료 결정을 다시 묻는다. 그 정의의
settle-check 예외와 end-new-task 배정은 이 프로시저의 고정된 등록 규칙(label,
assignee 없음, `SELF-IMPROVE REGISTERED @ <런 id>: <id,...>` 코멘트)을 읽는다.

### 2.11 사람의 강제 조작: force_target, 강제 이동, 강제 결과 보고 (claunch-huwmp)

v1의 run 페이지에는 그래프에서 스텝을 골라 그 스텝으로 런을 옮기는 Force 버튼이
있었다(`cflow goto`). v1의 위치는 스텝 id 하나지만, v2의 위치는 살아 있는 인스턴스의
트리다(예: `try(body) > loop(iter 1) > seq(idx 0) > scope > seq(idx 0) > cond(branch 1)
> seq(idx 1) > task`). 그래서 v2는 임의의 노드로 이동하는 기능을 두지 않고, 다음
두 조작을 사람에게 준다.

1. **강제 결과 보고**: 활성 작업 하나를 사람이 선언된 결과로 끝낸다. 결과는 작업의
   `returns`로 검사되고(`fail`은 항상 받는다), verify가 있으면 verify를 거치며,
   드라이버의 보고와 같은 경로(`on`, `catch`, 상위 조합자)로 라우팅된다. 저널의
   `reported`(와 `verify_started`)에 `by: user`가 남는다.
2. **강제 이동**: 정의가 허용한 노드로 런을 옮긴다. 허용은 노드 옵션
   `force_target: true`로 표시한다. 작업 정의(`nodes:`의 항목)와 조합자 매핑(`seq`,
   `cond`, `loop` 등의 매핑) 모두에 쓸 수 있고, 값은 불리언이다. 작업 정의에 쓰면
   그 작업을 쓰는 모든 자리가 표시된다.

```yaml
nodes:
  intake: {title: 목표 수립, prompt: …, force_target: true}
body:
  seq:
    - intake
    - {id: review-loop, loop: {while: "true", max: 3, do: review}, force_target: true}
```

강제 이동이 다시 세울 수 있는 경로(`ir.force_path`, `ir.force_slot`):

| 부모 조합자 | 자식의 자리 | 이동 시 부모의 상태 |
|---|---|---|
| `seq` | k번째 자식 | `idx = k`. `waterfall`이면 자식의 `prev`는 비어 있다 |
| `cond` | i번째 가지 | `branch = i`. 가지의 조건식은 평가하지 않는다 |
| `choose` | 옵션의 `then` | `option`이 그 옵션 이름이 된다. 조건식(`when`)은 평가하지 않는다 |
| `loop`(while·until·retry) | `do` | 살아 있으면 현재 회차를 유지하고, 새로 세우면 1회차다. retry면 `attempt`가 회차 번호다 |
| `try` | 본문 | `phase = body` |
| `timeout` | `do` | `phase = body`. 살아 있으면 기존 기한을 유지하고, 새로 세우면 지금부터 `seconds`다(시작 입력 참조면 그 자리에서 읽고, 쓸 수 없는 값이면 이동을 거절한다) |
| 프로시저 호출(`scope`) | 본문 | `params`를 호출 지점의 `with`로 다시 계산한다 |

거절하는 자리: `concurrent` 가지, `group`의 `do`·멤버(형제·멤버의 상태를 만들 수 없음),
`foreach`의 본문(항목이 없음), `loop`의 `between`, `try`의 `catch`·`finally`,
`timeout`의 `else`, `on` 핸들러(그 자리에 이른 결과가 없음), 위임 하위 트리
(`executor`가 `inline`이 아닌 조상 아래, 하위 트리는 실행 주체가 통째로 실행함),
루트.

- 조합자 매핑에 쓴 표시는 자리 하나를 가리키므로, 그 자리가 위의 거절 대상이면
  컴파일이 실패한다(`frontend._narrow_task_marks`).
- 작업 정의에 쓴 표시는 그 작업을 쓰는 자리 중 다시 세울 수 있는 자리에만 남는다.
  거절 대상인 자리(예: 같은 작업을 `catch`에서도 쓰는 경우)에서는 표시를 떼고 차트
  경고(`warnings`)를 남긴다.
- 런타임은 스냅숏을 읽을 때 `ir.validate`로 표시를 다시 검사한다.

그래서 컴파일된 차트에 남은 표시는 언제나 이동할 수 있다.

이동의 실행(`runtime.force_move`):

- 루트에서 대상까지의 노드 사슬에서, 살아 있는 인스턴스가 있는 가장 깊은 노드를
  기준점으로 삼는다. 기준점 아래의 모든 인스턴스를 취소한다(저널 `left`의
  `why: forced`). 열린 작업, 위임(중첩 런 포함), ask(응답자에게 철회 통지),
  보류(`loop_limit`, `visit_limit`)가 함께 정리된다.
- 기준점부터 대상까지 사슬의 조합자를 위 표대로 자리에 앉히고, 그 사이의 노드는
  새 인스턴스로 들어간다(방문 수 증가, `do`(enter)와 trigger(enter) 실행). 대상은
  보통의 진입(`_enter`)으로 들어간다. 대상이 이미 살아 있으면 새로 들어간다.
- 이동이 건너뛴 노드는 실행되지 않는다. 그 노드의 `bind`, `do`, trigger는 이전
  진행이 남긴 값 그대로다. 앞으로 건너뛰면 대상의 프롬프트가 읽는 `$data.*`가 비어
  있을 수 있다. 이 위험은 정의 작성자가 표시할 노드를 고를 때 판단한다.
- 저널 이벤트 `forced`: `node`(대상), `label`, `by`(`user`), `reason`, `at`(기준점
  노드), `left`(이동 직전에 기다리던 노드 목록).
- halt 모니터에 걸린 런과 끝난 런은 거절한다(`_require_progress`).

경로와 권한:

| 조작 | CLI | 웹 API | MCP |
|---|---|---|---|
| 강제 이동 | `claunch cflow2 move <노드> [--reason R]` | `POST /api/cflow2/move {cwd, scope, node, reason}` | 없음 |
| 이동·보고 요청에 답함 | `claunch cflow2 move --approve\|--deny [--reason R]` | `POST /api/cflow2/move/resolve {cwd, scope, decision, reason}` | `flow_move`(자식 런의 부모 세션만) |
| 강제 결과 보고 | `claunch cflow2 report <작업> <결과> [--value JSON] [--reason R]` | `POST /api/cflow2/report {cwd, scope, node, outcome, value, reason}` | 없음(요청은 `flow_request_move`의 `outcome`) |
| 중단 | `claunch cflow2 abort --reason R` | `POST /api/cflow2/abort {cwd, scope, reason}` | 없음 |
| 보관 | `claunch cflow2 archive` | `POST /api/cflow2/archive {cwd, scope}` | 없음 |
| 재촉 | 없음 | `POST /api/cflow2/nudge {cwd, scope}` | 없음 |
| 시작 입력 변경(`set_by: [user]`, 2.6) | `claunch cflow2 input <이름> <값> --user` | `POST /api/cflow2/input {cwd, scope, name, value}` | 없음(`flow_input`은 `set_by: [agent]`만) |

- CLI의 `move`·`report`는 런을 드라이브하는 세션의 셸에서 실행하면 거절한다
  (`_refuse_own_session`, `select`·`approve`와 같다).
- 웹 API는 다른 사람용 엔드포인트(`/api/cflow2/select`, `/api/cflow2/approve`)와 같이
  데몬 토큰을 사람의 채널로 취급하고 호출자를 구분하지 않는다. 관리 세션은 그 토큰에
  접근할 수 있으므로, 세션이 이 엔드포인트를 직접 호출해 자기 런을 옮기는 경로가
  기술적으로 열려 있다. 이 경로는 에이전트에게 금지다. 같은 구조의 문제가
  reposync 승인 카드에 있으며 사용자 결정을 기다린다(claunch-sne7a). 그 결정이
  호출자 구분으로 나면 이 엔드포인트들에도 같이 적용한다.
- 이동·결과 보고·중단 뒤에는 런의 세션에 안내 한 줄이 타이핑된다(api.py의
  `NUDGE_CFLOW2_FORCED`, `NUDGE_CFLOW2_REPORTED`, `NUDGE_CFLOW2_ABORTED`). 재촉 버튼은
  `NUDGE_CFLOW2_CONTINUE`를 보낸다.
- 보관은 끝난 런만 받는다. 살아 있는 런은 먼저 중단한다. 보관 뒤 슬롯은 비고 run
  페이지는 시작 화면을 그린다.

#### 드라이버의 이동 요청 (claunch-kgfr5)

v1의 `request_goto`에 해당한다. 드라이버는 런을 직접 옮길 수 없고, 사람에게
`force_target` 노드로의 이동을 요청할 수 있다. 예: 워커 런이 종료 결정(ask)을
기다리는 동안 사용자가 새 작업을 주면, 드라이버는 런 밖에서 그 작업을 하지 않고
`round`(목표 수립부터 새 회차)로의 이동을 요청한다.

- 요청: MCP `flow_request_move {node, reason}`(`runtime.request_move`). 아무것도
  옮기지 않는다. `reason`은 필수이고 대상은 강제 이동과 같은 규칙으로 검사한다
  (`force_target` 표시, `ir.force_path`). 런 상태 `move_request`에 한 건이 실리고
  (`id`, `node`, `label`, `title`, `reason`, `by`, `from`(그 순간 기다리던 노드),
  `at`), 저널에 `move_requested`가 남는다. 다시 요청하면 앞 요청을 바꾼다
  (`replaces`).
- 대기: 요청이 열려 있는 동안 드라이버의 `flow_report`·`flow_select`·`flow_fork`·
  `flow_approve`는 거절된다(`_require_no_move_request`). 사람의 조작(강제 결과 보고,
  선택, ask 답)은 막지 않는다. `flow_status`는 `move_request`와 `next`의 첫 안내로
  이 사실을 알린다.
- 철회: `flow_request_move {cancel: true}` → 저널 `move_withdrawn`.
- 부모가 내는 요청(claunch-pubfq): 부모 plan이 바뀌어 자식 plan을 다시 써야 할 때
  부모 세션은 MCP `flow_request_child_move {child, node(기본 item), reason}`
  (`runtime.request_child_move`)으로 자식 런에 이동 요청을 올린다. 요청에는
  `filed_by: parent`가 실린다. 이 요청은 사람만 승인한다 — 부모의 `flow_move`는
  거절되고(`resolve_move`), 기한 뒤 자동 승인도 없다. 자식(드라이버)은 이 요청을
  철회하거나 자기 요청으로 바꿀 수 없고, 요청이 열린 동안 자식의 진행 도구는 위의
  대기 규칙대로 거절된다. 철회는 요청한 부모만 한다
  (`flow_request_child_move {child, cancel: true}`, `runtime.cancel_child_move`).
  자식이 이미 자기 요청을 올려 둔 동안에는 부모의 요청을 받지 않는다.
- v1 도구의 안내: v2 런만 드라이브하는 세션이 v1 MCP 도구(`request_goto`, `select`,
  `report`, `next`, `status` 등)를 호출하면, v1 런이 없다는 오류 대신 대응하는 v2
  도구를 알리는 오류를 받는다(`cflow/mcp.py`의 `call_tool`). `request_goto`의 대응은
  `flow_request_move`다. 이 안내가 없을 때 v2 세션은 "no active cflow run"을 받고
  사용자에게 `claunch cflow2 move`를 입력하라고 안내했으며, 그 명령은 세션 셸에서
  거절되었다(2026-10-11, s991).
- 승인: run 페이지의 Move 버튼, 터미널 띠(strip)의 Move 버튼, 또는
  `claunch cflow2 move --approve`(`runtime.resolve_move`). 저널에 `move_approved`가
  남고, 강제 이동과 같은 경로(`_move_run`)로 옮긴다. 그 `forced` 이벤트에
  `granted`(요청 id)와 `asked_by`가 붙는다.
- 거절: Refuse 버튼 또는 `--deny`. 런은 그대로이고 `move_request`에
  `decision: denied`, `decided_by`, `decided_reason`이 남아 드라이버가
  `flow_status`로 읽는다. 다음 요청이나 이동이 이 기록을 지운다. 저널
  `move_denied`.
- 대체: 요청이 열린 동안 사람이 `move <노드>`로 런을 옮기면 요청은 답을 받은
  것으로 보고 지운다(저널 `move_superseded`).
- 승인·거절 뒤에는 런의 세션에 안내 한 줄이 타이핑된다(api.py의
  `NUDGE_CFLOW2_MOVE_APPROVED`, `NUDGE_CFLOW2_MOVE_DENIED`).
- 세션 레일은 열린 요청을 사람이 처리할 항목(`owed`의 `move: <노드>`)으로 세고,
  `answers`의 `kind: move` 행이 Move·Refuse 버튼을 싣는다.

#### 드라이버의 결과 보고 요청 (claunch-vwmoj)

강제 결과 보고도 드라이버가 요청할 수 있다. 이 경로가 없을 때 드라이버는 사용자에게
`claunch cflow2 report <작업> ok --reason …`을 입력하라고 문장으로 부탁했다(2026-10-12,
s214: `local-landing-policy`의 verify가 `/usr/bin/python3`에서 `claude_launcher`를
찾지 못해 실패). 그 명령은 verify를 CLI 프로세스의 스레드에서 시작했고, CLI가 끝나면서
verify가 사라져 작업이 `verifying`으로 남았다.

- 요청: `flow_request_move {node, reason, outcome, value?}`. `outcome`이
  있으면 이동 요청 대신 결과 보고 요청이다(`runtime.request_move` → `_request_report`).
  `node`는 활성 작업의 인스턴스 id나 라벨이다. 결과는 요청할 때 작업의 `returns`로
  검사한다. `move_request`에 `kind: report`, `instance`, `outcome`, `value`,
  직전 verify 실패(`last_verify`)가 실린다. 이동 요청은 `kind: move`다.
  두 종류는 같은 자리 하나를 쓰므로 새 요청은 앞 요청을 바꾼다.
- 승인한 보고도 verify를 거친다. verify 면제는 이 요청의 범위에서 제외한다(보드
  claunch-vwmoj의 DECISION, 2026-10-12).
- 대기·철회·거절은 이동 요청과 같다. 거절된 뒤 드라이버는 그 작업을 다시 보고할 수
  있다.
- 승인: run 페이지의 Report 버튼, 터미널 띠의 Report 버튼, 또는
  `claunch cflow2 move --approve`. 저널에 `move_approved`가 남고, 사람의 강제 결과
  보고와 같은 경로(`_report_task`, `by: user`)로 보고한다. `reported`의 `text`에
  요청 id와 요청자가 남는다. 그 사이 작업이 더 이상 보고를 기다리지 않으면 승인은
  거절되고 요청은 `--deny`로 정리한다.
- 대체: 요청이 열린 동안 사람이 같은 작업을 직접 보고하면 요청을 지운다(저널
  `move_superseded`의 `reported`).
- 안내: 승인 뒤 런의 세션에 `NUDGE_CFLOW2_REPORT_APPROVED`가 타이핑된다. 레일의
  `owed`에는 `report: <작업>`으로 실리고, `answers`의 `kind: move` 행에
  `report: true`, `outcome`이 붙는다.
- CLI의 `report`와 `move --approve`는 자기가 시작한 verify가 끝날 때까지 기다린 뒤
  종료한다(`cli_cflow2._after_verify`). verify는 그 명령을 실행한 프로세스의
  스레드에서 돌기 때문이다.

#### 부모 세션으로의 위임 (claunch-vjp4y)

사람의 gate(`chooser: user` 선택, 드라이버의 이동·보고 요청)는 원래 사람만 답한다.
부모-자식 위계에서는 그 gate가 대개 부모가 이미 판단하는 일이고, 사람이 자식 런의
상태를 대신 보지 않으면 매 회차 멈춘다. 그래서 부모 세션도 답할 수 있다.

| 주체 | 누구 | 경로 |
|---|---|---|
| `user` | 세션 셸 밖의 CLI, 대시보드 | 지금과 같다 |
| `parent` | 드라이버 세션의 부모(`SessionDef.parent`) | MCP `flow_gates`·`flow_select`·`flow_move`, 부모 셸의 `claunch cflow2 select`·`move --approve` |

- 드라이버 자신은 언제나 제외한다(자기가 자기 요청을 승인하는 grant는 grant가
  아니다). 형제·무관한 세션도 제외한다. 부모 권한은 사람의 권한을 빼앗지 않는다 —
  사람은 언제나 답할 수 있고, 부모가 답하지 않은 gate는 지금처럼 대시보드에 남는다.
- 위계의 출처는 데몬 세션 레지스트리 하나다. 런은 그 값을 `driver_parent`로 복사해
  두고(상태 키, `runtime.driver_parent_of`), 판정은 그 값으로 한다.
  - `flow_start`가 시작할 때 데몬에 물어 기록한다. 데몬에 닿지 못하면 빈 값이고 그
    런은 위임 없이 사람만 답한다(안전한 실패).
  - 데몬의 v2 스캔(`RunEventClock._scan_v2_gates`, 20초 주기)이 매 패스 갱신한다.
    reparent·orphan이 여기서 반영되므로 낡은 값은 최대 한 패스만 산다.
  - 다른 호스트의 부모(claunch-oyrb6.2)는 `driver_parent`에 들어가지 않는다(빈 값).
    같은 스캔이 상태 키 `driver_parent_remote`(`{session, machine, mesh}`)에 따로
    쓰고, `runtime.driver_parent_ref`가 둘을 함께 읽는다. 식의 `$session.parent`는
    원격 부모 이름을, `$session.parent_host`는 그 머신 식별자를 낸다. 권한
    (`gate_authority`)은 로컬 부모에게만 있다. 규칙 전문은
    `docs/session-hierarchy-management.md` 10절이다.
- 위임되는 것은 답뿐이다. `flow_report`·`flow_fork`·`flow_input`·
  `flow_request_move`는 부모에게도 거절한다.
- 답은 손을 구분해 남는다: 저널 `selected`에 `by: <부모 세션>`, `delegated: true`,
  `move_approved`·`move_denied`에 `by`·`decided_by`(부모 세션). `person_picks`의
  항목에도 `by`와 `delegated`가 실린다. `flow_status`는 `driver_parent`를 싣고,
  열린 `chooser: user` 선택이 있으면 `next`에서 부모 이름도 알린다.
- 부모는 `choice`의 `require_reason`과 간격(`interval`) 창을 사람처럼 넘기지 않는다:
  그 둘은 사람에게만 면제된다(`runtime.select`의 `person`).
- 데몬의 알림: v2 런이 사람 gate에 들어서면 살아 있는 부모 세션 터미널에 한 줄이
  타이핑된다(`child-gate`, `cflow_events` 스위치). 게이트 집합이 바뀔 때만 나가고,
  런에 부모가 없으면 이벤트 자체가 서지 않으며, 부모 세션이 죽었으면 전달할 곳이 없어
  버려진다(둘 다 gate는 사람 몫으로 남는다). 첫 목격은 알리지 않고 다음 변화부터
  알린다(v1 `human-gate`와 같은 계약 — 데몬 재기동이 지난 gate를 다시 쏘지 않는다).
  부모가 답할 수 있는 ask는 「waiting on you (parent may answer): …」, 나머지는
  「waiting on a person: …」 줄로 나뉘어 실리고, 부모 몫 ask마다 그 상태에서 실제로
  받아들여지는 호출(`flow_answer(ask_id)` / `flow_approve(node, option, scope)`)이
  `your call -- ask: <label>: …` 줄로 붙는다(claunch-az237.21).
  알림도 `driver_parent` 갱신도 **세션의 자기 런**에만 적용된다. 중첩 런(`calls`·위임
  슬롯, scope `<main>~<id>`)의 상태에는 `parent`가 슬롯 링크로 들어 있고, 그 런은
  `rail_entry`도 `flow_gates`도 나열하지 않는다 — 알림을 내면 `session_of(scope)`가
  주 런 이름을 만들어 부모를 주 런의 다른 gate로 보낸다. 그래서 중첩 런의 사람 gate는
  그 슬롯을 보는 쪽(`flow_status`·대시보드)이 답하고, 부모 위임은 그 범위 밖이다.
- 데몬의 닫힘 알림(claunch-xznwr): 같은 gate가 닫히면 — 누가 답했든, 바깥 `timeout`이
  대기를 취소했든, `concurrent`의 다른 갈래가 먼저 끝나 그 gate가 취소됐든
  (`left why="concurrent settled (race)"`, claunch-p332n) — 부모 터미널에 `<자식> gate closed: <항목> -- <어떻게>` 줄이
  cflow watch 블록으로 한 번 타이핑된다. cflow watch 보드가 부모마다 살아 있거나
  hold된 자식에 닫힘 전용 구독 행(`auto: "child"`)을 부모의 `loops.json`에 두고,
  직전에 읽은 대기 집합(`rail_entry`의 `owed`)을 그 행에 저장한다. 그래서 데몬 재기동을
  사이에 둔 닫힘도 알린다. 자식이 대기 항목을 쥔 채 트리를 떠나면(종료, 다른
  부모로 이동) 행을 버리기 전에 한 번 더 읽어 닫힘을 알린다. 자식이 만들어진 지
  `FRESH_CHILD_SECONDS`(300초) 안에 처음 보이면 행은 저널 처음부터 읽고, 첫 틱
  이전에 열렸다 닫힌 사람 gate(`cflow_watch.settled_gates`)를 대기 집합에 넣어 둔다.
  그래서 첫 틱 전에 열렸다 닫힌 gate도 닫힘 줄 하나를 낸다(claunch-xznwr.1). 그보다
  늦게 처음 보인 자식(데몬 기능을 켜기 전부터 있던 자식)은 과거를 다시 알리지 않는다.
  대시보드의 watch 목록(`_watch_rows`)은 `auto`·`retire`를 싣고, 패널은 자동 행을
  「child, automatic: gate closes only」로 따로 표시한다(claunch-xznwr.2). 열림 줄은 위의
  `child-gate`가 내고, 런 종료·세션 종료는 이 행이 내지 않는다 — run event clock도
  one-shot 자식의 정상 종료는 부모에게 알리지 않으므로, 그것이 필요하면 직접
  subscribe한다. 데몬 키 `cflow_child_gate_close`(기본 켜짐,
  실행 중에 다시 읽음)로 끈다. 형식은 프롬프트 팩 `mcp-cflow-watch`가 적는다.
- 마감 시각(claunch-xznwr): 자식의 사람 gate가 바깥 `timeout` 창 안에 있으면
  `flow_gates`의 choices·asks 항목에 `closes_at`(ISO, claunch-pgsuo.1과 같은 값)이
  실리고, `child-gate` 알림에는 항목마다 `closes at: <항목> -- <시각>; past that time
  the run moves on without the answer` 줄이 붙는다. 창이 없는 gate에는 둘 다 없다.
  자식 런을 모는 세션은 같은 값을 자기 `flow_status`에서 읽는다.
- **hold된 자식도 자식이다** (claunch-7vf2z). `hold`는 세션의 프로그램을 내리는
  상태이고(`Session.hold`가 `held_at`을 세운 뒤 kill한다) 런은 끝나지 않는다 —
  `end-hold` 뒤의 `release-decision`처럼 기한 없는 질문이 그대로 열려 있다. 그래서
  이 절의 세 술어는 「살아 있음」이 아니라 **「살아 있거나 hold됨」**이다.
  - 자식 행: `/api/sessions/{name}/children`의 각 행이 `held`를 싣는다. 없으면
    부모는 hold와 사망을 구별하지 못한다.
  - 발견: `flow_gates`의 `_live_children`이 `held`인 자식을 거르지 않는다.
  - 알림: `RunEventClock._scan_v2_gates`가 hold된 세션의 런도 스캔하고,
    `child-gate`를 받을 부모가 hold면 `/deliver`가 그 부모를 깨워 전달한다.
  둘 다 데몬의 다른 경로가 이미 쓰는 술어와 같다(`cflow2_triggers.live_session`의
  `include_held`, `api._ws_parent_usable`의 `not session.exited or held_at`).
- **에이전트는 `reason`을 적극적으로 쓴다** (관례, 엔진 강제 없음 — 사용자 결정
  2026-11-06). `reason`은 선택지 이름을 다시 적는 자리가 아니라 근거를 남기는 자리다:
  무엇을 읽었고 그 안에서 무엇을 보았는지. 생략 면제는 사람에게만 해당하고, 엔진은
  사람 아닌 답에만 `reason`을 요구한다(`runtime._select_check`). 관례로 두는 이유는
  그것이 다음 단계의 입력이기 때문이다 — `end-new-task`는 새 작업을 `end-decision`의
  `reason`에서 읽고(`improv-worker-v2.yaml`), `end-hold`도 그 `reason`을 남기며, 저널
  `selected.reason`과 `person_picks`가 그 답을 다시 읽는다. 부모가 자식의 gate에
  답할 때는 그 자식의 작업 이슈 id와 근거를 함께 싣는다.
- CLI: `claunch cflow2 select`·`move --approve|--deny`를 부모 세션의 셸에서 실행하면
  그 답도 `by: <부모 세션>`으로 남는다. 드라이버 셸에서는 지금처럼 거절한다
  (`_refuse_own_session`).

#### ask에 대한 위임과 허용 목록 (claunch-vjp4y.2)

앞 절의 위임은 `chooser: user` 선택과 이동·보고 요청에만 걸려 있었다. `ask`(2.2)는
응답자를 `from`의 후보 그룹으로 정하므로 같은 위임이 다른 길로 들어간다: 후보 하나를
`{role: parent}`로 선언하면 그 그룹은 **드라이버 세션의 부모**다(사용자 결정, thread
th-ea5c7c).

```yaml
ask:
  prompt: …
  from: [{role: parent}]
  timeout: 900
  delegate: {allow: [merge-by-agent]}
  options: {merge-by-agent: {…}, merge-by-person: {…}, …}
```

- **해석**: `{role: parent}`는 메시 명부의 role이 아니다. 후보는 `driver_parent`
  (`runtime.driver_parent_of`)로 풀리고(`asks.plan_route`), 그룹에는 그 세션 하나만
  들어간다. 부모가 없는 런에서는 그 그룹이 「no parent session」 사유로 건너뛰어지고
  질문은 다음 후보로, 후보가 없으면 `otherwise`대로 사람에게 간다. 부모가 다른 호스트에
  있으면(`driver_parent_remote`) 같은 자리에서 그 부모 이름과 호스트를 적은 사유로
  건너뛴다(`parent_ref.no_parent_reason`, 에픽 claunch-oyrb6 단계 3·4 전까지). 같은 함수를 고친
  `from`의 `scope` 처리(`responders.Pool.in_scope`, `ancestor`/`sibling`/`root` 순서)는
  건드리지 않는다.
- **전달**: 부모는 메시 명부의 멤버가 아니므로 메시 `decide` 메시지를 보낼 자리가
  없다. 질문은 부모 터미널에 타이핑되고(응답자 nudge와 같은 문), 답은 다른 응답자와
  같이 `flow_answer`로 돌아온다. ask id는 응답자 색인에 실리므로 `flow_asks`에 뜬다.
- **기한**: `timeout`이 지나면 그룹은 실패한 후보로 기록되고 다음 후보로 넘어간다
  (`_expire_asks` → `_ask_escalate`). 후보가 다 떨어지면 `otherwise: human`이 서서
  사람이 답한다. 기한이 없으면 부모가 답할 때까지 선다.
- **답할 수 없는 세션은 기한을 기다리지 않는다** (`claunch-m5frn`): 기한은 「답이 늦다」를
  다루고, 종료된 세션은 답이 늦는 것이 아니다 — 영영 답하지 않는다. 그래서 두 자리에서
  생존을 먼저 본다. 라우팅 시점(`asks.plan_route`의 `parent_alive`)에 부모가 종료·보관
  상태(held 아님)면 그 그룹을 「has exited」 사유로 건너뛰고 다음 후보·사람으로 간다.
  이미 물어본 그룹은 데몬 패스(`asks.drop_gone_responders`)가 같은 판정을 한 번 더 한다 —
  질문이 전달된 뒤에 세션이 죽는 경우가 그것이고, s7443의 사고 형태다(질문 10:29:51Z,
  1800초 뒤 11:00:18Z에야 사람에게 내려갔다). 물어본 세션 **전부**가 답할 수 없을 때만
  그룹을 소진 처리하므로, 하나라도 살아 있으면 질문은 그 세션에 남는다. 명부를 읽지
  못한 경우(`None`)는 「없다」가 아니므로 아무것도 바뀌지 않는다 — 읽기 실패가 후보를
  지우면 일시적 장애가 질문을 사람에게 넘기게 된다.
- **`retry` — 사람이 질문을 후보에게 돌려보낸다** (`claunch-m5frn`): 후보가 답할 수 없어
  질문이 사람(`resolution: human`)에게 내려온 뒤, 그 세션이 돌아왔으면(`respawn` 등)
  사람은 답하는 대신 `claunch cflow2 approve <노드> --option retry`로 질문을 `from`
  그룹에 다시 넣는다(`runtime._ask_retry`). 라우팅 기록(`group`·`skipped`·`passed`)을
  전부 지우므로 이전에 건너뛴 부모가 다시 후보가 되고, 그래도 없으면 기한 없이 곧바로
  사람에게 되돌아온다. 이것은 선택지가 아니라 사람의 조작이다 — `cases`/`choices` 어휘를
  건드리지 않고 게이트 선언도 바꾸지 않는다. 부모와 드라이버에게는 열리지 않는다(그들은
  답하거나 사람에게 남긴다). 사람이 `from` 그룹이 없는 질문(예: `end-decision`)에 쓰면
  거절된다. **이름이 겹치면 선언이 이긴다**: 질문의 선택지에 이미 `retry`가 있으면
  (`improv-worker-v2`의 pr-or-local이 그렇다) 그것은 평범한 선택지로 답해지고 조작은
  열리지 않는다(`runtime._ask_names`).
- **`to-parent` — 사람이 질문을 운전 세션의 부모에게 넘긴다** (`claunch-17ytf`, 사용자
  결정 (나), th-2d00e5): 질문이 사람(`resolution: human`)에게 내려왔고 운전 세션에 spawn
  부모(`runtime.driver_parent_of`)가 있으면, 사람은 답하는 대신 `claunch cflow2 approve
  <노드> --option to-parent`(웹 카드의 `to-parent` 버튼)로 그 질문을 부모에게 넘긴다
  (`runtime._ask_to_parent`). 부모의 메시 역할은 보지 않는다. 라우팅은 `from` 그룹을
  다시 묻지 않고 부모만 직접 묻는다(`asks.plan_route`, `direct: parent`). 부모의 기한은
  질문의 `timeout`이고, 부모가 abstain하거나 기한이 지나면 질문은 다시 사람에게 온다.
  부모는 자동 응답자 후보가 아니다: `from`에 부모를 선언하지 않은 질문은 사람이 이
  조작을 쓸 때만 부모에게 간다.
  - 부모가 받는 질문에는 사람이 `to-parent`로 넘겼다는 사실과, 질문이 사람에게 내려간
    이유(후보 0명인지 시간 초과인지, 라우팅의 건너뜀 사유)가 한 줄로 실린다
    (`asks.handed_lines`).
  - 부모의 답은 일반 응답자의 답과 같이 질문을 닫고(`flow_answer`), ask 기록의
    `answer.via`가 `to-parent`다. 카드가 닫힌 뒤에도 사람이 결과를 읽을 수 있도록 상태
    payload의 `handed_answers`(최근 5건)가 누가 어떤 답을 했는지 싣고, 웹 대시보드가
    그것을 메모 줄로 보인다.
  - 부모가 없으면 runtime이 거절한다. 부모가 종료됐으면(보관 상태가 아닌 exited) 사람
    응답 경로(`asks.human_approve`)가 데몬에 물어 아무것도 쓰기 전에 거절한다. 라우팅
    시점에 부모가 종료돼 있으면 질문은 곧바로 사람에게 돌아온다.
  - 사람 전용 선택지(`by: user`)는 이렇게 넘겨받은 부모에게도 거절된다. `retry`와 같이
    사람의 조작이므로 부모와 드라이버에게는 열리지 않고, 질문의 선택지에 이미
    `to-parent`가 있으면 그 선택지가 우선한다. v1 런에는 이 조작이 없다.
- **허용 목록**: `delegate: {allow: [...]}`는 부모가 **고를 수 있는** 선택지를 정한다.
  나머지 선택지도 질문에 그대로 보인다 — 부모가 선택지 전체를 보고 그 안에서
  판단하게 하는 것이 이 목록의 목적이고, 그래서 「무엇이 내 것인지」도 함께 보인다
  (`_describe_ask`·`flow_asks`·전달 문구의 `delegate`). 목록 밖 선택을 받으면 그 답은
  적용되지 않고 저널 `ask_delegated_refused`(선택지·이유·허용 목록)로 남은 뒤 그
  응답자의 추상으로 기록되어 질문이 다음 후보나 사람에게 내려간다(사용자 결정 —
  다시 고를 기회를 주지 않는다). `abstain`과 `reframe`은 언제나 허용된다.
- **사람은 제한되지 않는다**: 허용 목록은 부모(`gate_authority`가 `parent`)에게만
  걸린다. 사람은 어느 해상도에서든 아무 선택지로 답할 수 있고, 다른 응답자 그룹의
  멤버도 마찬가지다. `delegate`를 선언하지 않은 ask의 `resolution` 계산은 지금과
  같다.
- **공용 프로시저**: `ask-common`의 `ask-user`가 `delegate`·`timeout` 파라미터를
  그대로 받는다. 파라미터로 준 허용 목록은 ask가 열릴 때 그 질문의 선택지와 대조되어
  (`_brief_ask`), 없는 이름이면 그 ask가 `fail`로 끝난다.

#### 선택지 게이트의 허용 목록과 기한 (claunch-vjp4y.2.1)

앞 두 절은 위임의 **권한**과 ask의 **허용 목록**을 정했다. 이 절은 `chooser: user`
선택과 드라이버의 이동·보고 요청에도 선택지 단위 허용 목록·후보·기한을 붙인다. 구조는
새로 만들지 않고 ask 라우팅을 그대로 쓴다 — 후보 그룹·기한·escalate·허용 목록 강제가
한 벌만 존재하고, 게이트와 ask가 같은 규칙으로 답한다.

```yaml
# 노드의 선택지 게이트: 선택지가 그 노드의 것이므로 노드 안에 선언한다
choose:
  chooser: user
  prompt: …
  from: [{role: parent}]
  timeout: 600
  delegate: {allow: [end]}
  criteria: [deferrable]      # 선택. 이 알림이 갖는 기준 키워드(2.2의 ask.criteria와 같다)
  options: {new-task: …, hold: …, end: …}
```

사람이 고르는 게이트도 알림이므로 `criteria`를 선언할 수 있다(2.2 절의 어휘 그대로 —
`deferrable`, `history-only`, `silent`). 그 말이 대시보드의 코너 카드·알림 기록·대기
목록에 어떻게 반영되는지는 2.2 절이 정한다.

```yaml
# 런 수준 gate: 선택지가 approve/deny로 고정이므로 정의에 한 번 선언한다
gates:
  move:
    from: [{role: parent}]
    timeout: 900
    delegate: {allow: [approve]}
  report:            # 없으면 move 선언을 쓴다(둘 다 resolve_move의 판정이다)
    from: [{role: parent}]
    delegate: {allow: [approve, deny]}
```

| 요소 | 선택지 게이트(`choose`) | 런 수준 gate(`gates.move`/`gates.report`) |
|---|---|---|
| 선언 자리 | 그 `choose`의 `from`·`timeout`·`delegate` | 정의 최상위 `gates:` |
| 후보 | `from`의 그룹. `{role: parent}`는 `driver_parent` | 같다 |
| 허용 목록 | 노드의 선택지 이름만 (`frontend._choose_gate`) | `approve`/`deny`만 |
| 답의 적용 | `select`와 같은 검사(`_select_check`) 후 `_take_option` | `resolve_move`와 같은 경로(`_apply_move_verdict`) |
| 선언 조건 | `chooser: user`여야 한다 | 없다 |

- **언제 열리는가**: 선택지는 `chooser: user` 선택이 `waiting_choice`에 들어설 때
  (`_en_choose` → `_gate_open_choice`), 이동·보고 요청은 `move_request`가 설 때
  (`request_move`·`_request_report` → `_gate_open_move`)다. 지금 답할 수 있는 후보가
  없으면 열지 않는다 — 부모가 없는 런의 `{role: parent}`는 그 그룹이 「no parent
  session」으로 건너뛰어져 사람 상태 그대로이므로, 게이트 레코드를 만들지 않는다
  (`_gate_routable`).
- **레코드**: 게이트는 보통의 ask 레코드(`state.asks`의 `ask2-…`)이고 `gate`
  필드가 무엇에 대한 답인지 가리킨다(`{id, target: choice|move, instance, node}`).
  선택지 게이트의 `instance`는 그 `choose` 인스턴스, 이동·보고 게이트의 `instance`는
  `move_request`의 id다. 그래서 `asks.route`·`_expire_asks`·`_ask_escalate`·
  `_delegated_refusal`·`flow_asks`·응답자 색인이 모두 그대로 동작한다. 저널에는
  열릴 때 `gate_delegated`(후보·기한·허용 목록)가 남는다.
- **답의 적용**: `flow_answer`가 부모의 답을 받으면 그 선택지를 그대로 적용한다.
  선택지는 `select`와 같은 검사(옵션 존재, `when` guard, `require_reason`, 간격 창)를
  거치고(`_select_check`를 두 경로가 함께 쓴다), 이동·보고는 `resolve_move`와 같은
  함수(`_apply_move_verdict`)를 지난다. 그래서 부모의 답도 저널에 `by`(부모 세션),
  `delegated: true`로 남고 `person_picks`에도 실린다. 간격 창이 아직 열리지 않은
  선택지에 대한 답은 적용하지 않고 거절한다 — 질문은 열린 채 남는다.
- **허용 목록 밖**: ask와 같은 규칙이다. 적용하지 않고 `ask_delegated_refused`로
  남긴 뒤 그 응답자의 추상으로 기록되어, 그룹이 비면 다음 후보로, 후보가 다하면
  사람에게 내려간다. 사람은 제한되지 않고, `abstain`은 언제나 허용된다.
- **기한**: `timeout`이 지나면 `_expire_asks`가 그룹을 실패로 기록하고 다음 후보로
  넘긴다(저널 `ask_timeout`). 후보가 다하면 게이트는 사람 몫으로 돌아간다
  (`resolution: human`) — 선택·이동 요청은 그대로 서 있고, 사람이 지금처럼 답한다.
  기한이 없으면 부모가 답할 때까지 선다.
- **닫히는 때**: 게이트가 더 이상 서 있지 않으면 게이트 ask도 닫힌다
  (`_gate_close`, 저널 `ask_closed`). 사람이 직접 답한 경우(`select`의
  `caller: user`나 `resolve_move`)→ `_take_option`/`resolve_move`가 닫고, 드라이버가
  요청을 철회하거나(`cancel_move_request`) 런이 옮겨졌거나(`_move_run`) 선택 인스턴스가
  사라진 경우는 `_tick_time`의 `_gate_sweep`이 닫는다. 부모가 답한 경우는 그 답이
  곧 닫힘이다.
- **보이는 곳**: `flow_status`의 `choices[*].gate`와 `move_request.gate`에 후보·지금
  물어본 세션·기한·허용 목록·건너뛴 그룹이 실린다. 응답자 쪽(`flow_asks`,
  `asks.pending_for`)에는 `delegate.allow`가 실려 부모가 어느 선택지가 자기 것인지
  본다.
- **선언을 지키는 곳**: `frontend._choose_gate`·`frontend._gates`가 컴파일할 때
  검사한다 — `chooser: user`, `otherwise: human`, 후보 최소 1개, 허용 목록 이름이 그
  게이트가 실제로 답하는 선택지(`move`/`report`는 `approve`/`deny`)일 것, 중복 없음.
  이 넷은 모두 컴파일 오류다.
- **변하지 않은 것**: `gate_authority`(사람 | 부모, 드라이버 제외), 부모의
  `flow_select`·`flow_move`, 데몬의 `child-gate` 알림, 중첩 런(`calls`·위임 슬롯)이
  부모 위임의 범위 밖이라는 경계가 모두 그대로다. 게이트가 선언을 갖지 않으면 지금과
  똑같이 사람만 답한다.

#### 부모의 ask 직접 답: `flow_approve`와 카드 유지 (claunch-rbn72)

앞의 세 절은 부모의 문을 세 곳에 놓았다 — `flow_select`(선택지 게이트),
`flow_move`(이동·보고 요청), `flow_answer`(`from`에 `{role: parent}`를 선언한 ask).
`call: ask-user`로 열리는 질문 중 `from`을 선언하지 않은 것 — `improv-worker-v2`의
`end-decision`·`release-decision`이 그랬다 — 은 그 셋 중 어디에도 해당하지 않아
`resolution: human`으로 곧바로 내려갔고, 부모에게는 문이 없었다. `claunch-7vf2z`가
yaml 산문에 적은 「부모가 `flow_select`로 고른다」는 ask에 `choose` 인스턴스가
없으므로 성립하지 않는 약속이었다.

`runtime.approve`가 `caller: parent`를 받는다. 그러면 사람의 ask 게이트에 놓인 세
문(`select`·`resolve_move`·`approve`)이 같은 손을 받는다.

| 주체 | 경로 | 결과 |
|---|---|---|
| 사람 | `claunch cflow2 approve <instance> --option <선택지>`, 웹 UI | 지금과 같다 |
| 부모 | MCP `flow_approve(node?, option, scope=<자식 런>)` | 저널 `ask_answered`의 `channel: parent`, `by: <부모 세션>` |
| 부모 | `flow_answer`(그 ask가 `asked`로 라우팅된 경우) | 지금과 같다(`channel: parent`) |
| 드라이버·형제 | 어느 문이든 | 거절: `may not answer this run's ask` |

- **누가 부모인가**: `gate_authority`(`runtime.py`) 하나가 정한다. `driver_parent`에
  기록된 세션만 통과하고, 드라이버와 형제는 거절한다. 부모가 없는 런에서 그 호출은
  거절되고 질문은 사람 몫으로 남는다.
- **선언이 문을 연다** (claunch-rbn72.3). 이 문은 그 ask의 `from`이
  `{role: parent}`를 지목할 때만 열린다(`runtime._parent_declared`). 처음 이 문을
  놓았을 때는 반대였다 — 문은 위계이고 선언과 무관했으며, `from`을 선언하지 않은
  ask도 부모가 답했다(사람이 방치한 질문을 부모가 회수한다는 이유, thread th-2b312a).
  사용자가 그 암묵성을 지적으로 바꿨다: 부모의 권한은 정의에 드러나야 하고, 정의가
  부모에게 묻지 않은 질문은 부모가 닫을 것이 아니다. 같은 회차에 `choose`의
  `chooser`도 목록 표기를 받게 되었다(아래 「chooser의 표기」).
- **허용 목록**: `delegate.allow`는 이 문에도 걸린다. 목록 밖 선택은 적용되지 않고
  저널 `ask_delegated_refused`(`channel: parent`)로 남은 뒤 호출자에게
  `FlowError`로 거절된다 — 질문은 그대로 사람에게 남는다(`resolution`이 바뀌지
  않는다). `flow_answer`처럼 그 답을 추상으로 기록해 질문을 다음 후보로 넘기지
  않는다: `approve`가 닿는 그룹은 사람 하나뿐이라 넘길 곳이 없기 때문이다.
  이 거절은 `_mutate`가 저장을 마친 뒤에 던진다(안에서 던지면 저널 항목이 함께
  롤백되어 거절 기록이 사라진다).
- **기한**: `approve`는 기한을 스스로 두지 않는다. 바깥 `timeout` 노드
  (`end-deadline`, 300초)가 **질문의** 창을 닫는 자리다. 창이 닫히면 `else` 갈래가
  `end-timeout`으로 「답 없음」을 값으로 묶고, 답에 따른 분기는 창 밖의 `end-route`
  호출이 그 값을 읽어 `cases`로 한다(claunch-vd7ai) — 손으로 쓴 cond는 쓰지 않는다
  (claunch-yq80p.11). `cases`는 call에만 붙으므로 그 호출은 넘겨받은 decision을
  그대로 돌려주는 프로시저를 부른다. 분기를 창 안에 두면 답이 고른 정리 작업의
  시간까지 기한에 들어가, 답이 와도 창이 그 가지를 취소하고 같은 질문이 다시 섰다
  — s7458-d의 런에서 정리가 4분 24초 걸려 `end` 답이 무효가 된 자리다. 질문이
  `otherwise: self`로 내려온 경우의 `flow_approve`는 지금과 같다.
- **사람의 카드는 유지된다**: 부모가 쥔 ask(`resolution: asked`)도
  `daemon/cflow2_web.py`의 `owed`(`_owed_by_person`)와 `answers`(`_rail_answers`)에
  실린다. 그 항목은 `held_by_parent: true`를 싣고, 부모가 답하면 사라진다. 이
  판정은 런 상태만 읽는다(`runtime.parent_asked`) — 메시 명부를 보지 않으므로
  데몬 없이도 선다.
  - 이 보완이 없으면 부모에게 라우팅된 ask는 어느 목록에도 서지 않는다: `asked`는
    `waiting_approval`을 세우지 않고(`_sync_waiting`은 `RES_HUMAN`만 올린다), 레일의
    `owed`·`answers`도 `RES_HUMAN`만 보기 때문이다. 기한이 없는 질문이면 사람은
    그 질문의 존재를 영영 모른다.
  - 사람과 부모가 동시에 답하는 경우는 `RunStore.lock`이 직렬화한다. 두 번째 답은
    `no choice is active right now`(또는 이미 닫힌 ask)로 거절되고, 적용은 한 번만
    일어난다. 어느 쪽이 이기든 저널에는 그 손이 남는다.
- **정의 쪽 선언**: `improv-worker-v2`의 `end-decision`·`release-decision`이
  `from: [{role: parent}]`와 `delegate: {allow: [end, hold, new-task]}`를 선언한다. 이
  선언이 `flow_approve`의 부모 분기를 여는 것이다(claunch-rbn72.3): 질문이 부모
  터미널에 타이핑되고 `flow_answer`·`flow_approve` 어느 쪽으로도 답할 수 있으며,
  부모가 쥐고 있는 동안 레일 카드가 그 사실을 표시한다. 선언이 없으면 질문은 곧바로
  `resolution: human`으로 서고 부모에게는 문이 없다.
- **부모가 없는 런**: `from`이 부모뿐인 ask는 열리는 순간 사람에게 내려간다
  (`_open_ask`의 `_ask_routable`). 라우팅 패스가 채울 수 없는 그룹을 기다리며
  `resolution: routing`에 서면 그 ask는 `waiting_approval`이 아니라 사람의 카드가
  서지 않으므로, 건너뛴 그룹을 `skipped`에 남기고 바로 `human`이 된다 — 선언이
  없던 때와 같은 상태다. `_gate_routable`이 라우팅된 게이트에 대해 같은 판정을 한다.
  `self-improve`·`auto-release`는 사람 몫으로 남는다 — 회고·정리는 개선 범위에
  관한 결정이다. `hold`는 처음에는 사람 몫이었으나(claunch-rbn72) 사용자 지시
  (thread th-451b16, claunch-oggj8)로 부모에게도 열었다: 부모의 hold도 end-hold를
  돌고 같은 질문을 새 ask id로 다시 올리므로, 사람은 그 질문에 계속 답할 수 있다.

#### chooser의 표기: `[user, parent]` (claunch-rbn72.3)

`choose`의 `chooser`는 이름 하나 또는 이름의 목록을 받는다. 목록 표기는 게이트의
답하는 자를 정의에 드러내려고 생겼다 — 그전에는 `chooser: user` 게이트의 부모 문이
엔진의 습관이었고 정의 어디에도 적혀 있지 않았다.

| 표기 | 답할 수 있는 자 |
|---|---|
| `agent` | 드라이버 |
| `user` | 사람 **과** 부모 (예전 그대로 — 위계의 안전판) |
| `[user, parent]` | 위와 같다. 같은 grant를 정의에 적은 것 |
| `[user]` | 사람만. **스칼라가 말할 수 없던 것** |
| `[parent]` | 부모만 (드라이버가 사람을 기다리지 않고 위로 넘기는 게이트) |

- 스칼라 `user`는 종전 의미를 유지한다(사용자 결정, thread th-2b312a A안). 그래야
  저장소 밖 정의와 전역 레이어의 옛 사본이 부모 문을 잃지 않는다. 목록은 **완전한
  진술**이다 — `[user]`가 부모를 닫으므로, 목록 표기가 처음으로 『사람만』을 말할 수
  있게 한다.
- 읽는 자리는 하나다: `ir.chooser_set(node)`가 정규화한 집합을 돌려주고
  (`ir.chooser_name`은 단일 문자열 표면용), 런타임·프런트엔드·검사기·MCP·데몬이
  전부 그것을 부른다. `node.get("chooser")`를 직접 비교하면 목록이 "user 아님"으로
  읽혀 게이트가 조용히 닫힌다. 다른 세션의 런을 구경하는 쪽
  (`cflow_watch._v2_slot`)도 같은 함수를 부른다 — 그 자리가 원시 속성을 `"user"`와
  비교하고 있어서, 이 회차가 정의 넷에 적은 `[user, parent]`가 구경꾼의 `owed`
  목록에서 빠졌다(구경꾼은 여전히 답할 수 있는데 빚진 것으로 보이지 않았다).
- `run status`의 `choices[*]`에 `chooser`(대표 이름)와 `choosers`(정확한 집합)가 함께
  실린다. 대시보드·시계·스레드 게이트는 `choosers`를 먼저 보고, 그 키가 없는 옛
  페이로드는 `chooser` 문자열로 되돌아간다.
- `agent`는 다른 이름과 함께 쓸 수 없다(드라이버가 답하는 선택은 게이트가 아니다).
  `quiet`와 `interval`은 `agent` 단독일 때만 선언할 수 있다.
- **`delegate`·`from`·`timeout`을 선언한 게이트는 사람 또는 부모를 지목해야 한다** —
  `chooser: user`의 스칼라·목록 어느 쪽이든 된다.
- **이 회차는 기존 정의의 동작을 바꾸지 않았다.** 정의 다섯 곳에 목록 표기를 적었고
  그 가운데 넷은 `user`와 같은 grant(`[user, parent]`)다. 다섯째인 reposync의
  `auto-execute`(push 승인)는 `[user]`가 부모의 문을 닫는 동작 변경이라 **스칼라
  `user`로 되돌렸다** — 승인된 A안은 「표기를 더한다, 동작은 그대로」이고, 문을 닫을지는
  사용자가 정한다(`claunch-rbn72.4`). 그러므로 지금 정의 레이어에 `[user]`를 쓰는
  곳은 없다: 표기는 있지만 아직 아무도 부모의 문을 닫지 않았다.

##### 이 회차가 함께 닫은 두 구멍 (claunch-rbn72.1, .2)

`flow_select`(부모의 선택 문)가 게이트 ask와 같은 규칙을 쓰지 않던 자리 둘이다.

| 문제 | 이전 동작 | 지금 동작 |
|---|---|---|
| 허용 목록 (`claunch-rbn72.1`) | `delegate.allow`는 `flow_answer`에만 걸렸다. 같은 게이트에서 목록 밖 선택지가 `flow_select`로는 그대로 적용됐다 | 두 문 모두 거절한다. `flow_select`의 거절은 저널 `select_delegated_refused`로 남고(선택지·허용 목록·`channel: parent`), 질문은 사람에게 그대로 남는다 |
| 기한 (`claunch-rbn72.2`) | 게이트 ask가 `timeout`으로 `resolution: human`이 된 뒤에도 `flow_select`는 계속 답했다. 같은 시점 `flow_answer`는 거절했다 | 부모의 `flow_select`도 기한 뒤에는 거절한다(저널 `select_after_deadline`). 사람은 기한에 묶이지 않는다 — 기한은 라우팅 그룹의 것이다(2.11) |

두 거절 모두 `_mutate`가 저장을 마친 뒤에 던진다: 안에서 던지면 저널 항목이 함께
롤백되어 거절 기록이 사라진다. 선언이 없는 게이트(`from`도 `delegate`도 `timeout`도
없는, 위임 이전에 쓰인 모든 게이트)는 두 검사를 그대로 통과한다.

### 2.12 동적 호출: `calls`와 `flow_call` (claunch-z17c9)

`call:`(2.2, 2.3)은 컴파일 시점에 프로시저를 호출 지점에 펼친다. 호출 여부·시점·
인자를 런 도중에 정해야 하는 프로시저(예: 시뮬레이션 실행 `sim-run`)는 동적 호출로
부른다. 이력: claunch-4avda(EXPLORATION-1, CALL-CONTRACT-1/2)의 설계 중 caller frame,
같은 작업 인스턴스로의 복귀, 기본 거절 허용 목록을 구현한다. round call(4avda.1),
별도 `procedures/v2` 저장소, `subagent`·`session` 실행기는 범위 밖이다.

```yaml
nodes:
  design:
    prompt: ...
    calls: [sim-run]        # 이 작업이 활성일 때만 부를 수 있는 프로시저
```

- `calls`는 작업 키다. 정의 이름의 목록(문자열 하나도 받는다)이고 경로는 거절한다.
  IR 작업 노드의 `props["calls"]`에 들어가며, 선언이 없으면 키도 없다. 선언하지
  않은 작업은 아무것도 부를 수 없다(기본 거절). 이름은 컴파일 때 해석하지 않고
  호출할 때 런 디렉터리의 레이어(1장)에서 찾는다.
- `flow_call {procedure, node?, with?}`(5장, `runtime.call`): 활성 작업
  (`await == task`)만 부를 수 있다. 거절 조건은 다음과 같고, 거절되면 아무것도 쓰지
  않는다.
  - 작업의 `calls`에 없는 이름
  - `kind: procedure`가 아닌 정의, 컴파일 오류, `type: block` param을 가진 프로시저
    (동적 호출에는 호출 지점이 없다)
  - 선언되지 않은 param, 기본값 없는 필수 param 누락(`flow_start`의 params 검사와 같다)
  - 재귀: 호출 사슬에 이미 있는 프로시저. 사슬은 callee 런의 `parent.chain`에 있고,
    중첩 위임 런은 위임한 런의 사슬을 이어받는다(위임을 건너도 재귀와 깊이를 센다)
  - 세션 위임의 중첩 런에서 아직 자식 세션이 배정되지 않은 경우(callee를 진행할
    세션이 없다)
  - 깊이: 사슬이 `CALL_DEPTH_MAX`(4)에 닿은 경우
  - 런이 halt 중이거나 이동 요청이 열려 있는 경우(`flow_fork`와 같다)
- 호출되면 그 시점의 정의를 컴파일해 중첩 런 `<scope>~c<n>`의 chart로 고정한다.
  부모 런의 chart는 바뀌지 않는다(체크포인트의 chart 고정 검사가 그대로 유지된다).
  callee 런은 `with`로 검사한 params와 부모의 `data` 사본으로 시작한다. 드라이버는
  부르는 런을 진행하는 세션이다(`acting_session`: 런의 드라이버, 세션 위임의 중첩
  런이면 배정된 자식 세션). 드라이버는 `flow_status`의 `calls[].scope`를 `scope`로 주고
  flow_* 툴로 callee를 진행한다.
- 부르는 동안 작업은 `calling` 대기다. `flow_status`의 `tasks`에서 빠지고 `active`에는
  남는다. 그 작업에 대한 `flow_report`는 거절된다. 작업 하나에 열린 호출은 하나다.
- callee 런이 끝나면 결과가 같은 작업 인스턴스로 돌아온다. 작업은 다시 `tasks`에
  나타나고 `call_result {call, procedure, outcome, value}`를 싣는다. 드라이버는 그 값을
  보고 평소대로 보고한다. 같은 작업이 다시 부를 수 있고, 새 호출은 이전
  `call_result`를 지운다.
  - callee의 결과는 프로시저의 `returns`로 검사한다. 맞지 않으면 `fail`과 이유로
    돌아온다. callee가 중단되면 `fail {reason}`으로 돌아온다. 작업의 결과는 엔진이
    정하지 않고 드라이버가 보고한다.
- 부르는 작업이 취소되면(런 중단, `try`·`return`의 정리, 강제 이동) 열린 호출은
  `cancelled`가 되고 callee 런은 중단된다(`_release_holds` → `nested_aborts`).
  `_abort_nested`는 중단한 런이 열어 둔 중첩 런(위임과 호출)도 이어서 중단한다.
- 기록: `state["calls"][c<n>]`(id, instance, node, procedure, with, status
  `running`/`returned`/`failed`/`cancelled`, nested, returns, outcome, value). 저널
  `call_started`, `call_returned`. 결과 전달은 중첩 위임 런과 같은 `deliver_nested`
  경로이고, 부모의 `flow_status`가 전달되지 않은 결과를 다시 전달한다
  (`_reconcile_nested`). callee 런이 사람을 기다리면 부모의 `waiting_in_nested`에
  나타난다.
- 목표 수립 단계의 시뮬레이션 금지(claunch-efnbt.9)는 이 허용 목록 위에 정적 검사로
  얹는다: `sims: deny`인 작업이 `calls`에 시뮬레이션 프로시저를 두면 컴파일 오류다.

#### 2.12.1 프로시저 팩과 역할 필터 (claunch-8t5r0.1, .5, .6)

프롬프트 팩(`prompt_packs`)이 산문 규칙을 세션에 넣는 단위라면, 프로시저 팩은
단계·반환·검증을 가진 프로시저를 묶어 배포하는 단위다. 같은 규약을 on-demand skill
문서로 읽게 할 수도 있지만, 팩의 프로시저는 단계마다 보고와 반환 검사가 있고 런
기록에 남는다.

```
<layer>/packs/<id>/pack.yaml      # 매니페스트
<layer>/packs/<id>/<proc>.yaml    # kind: procedure 정의, 이름은 파일 이름
```

```yaml
pack: 1                                   # 매니페스트 버전(필수)
title: Unreal 작업 규약
description: ...
roles: {type: whitelist, roles: [unreal]} # 생략하면 모든 역할
```

- 위치는 세 레이어다: 프로젝트 `.claunch/workflows/v2/packs`, 전역
  `~/.claude-launcher/workflows/v2/packs`, 패키지 `workflows/v2/packs`. 같은 id는 가까운
  레이어가 이긴다. 패키지 레이어는 카탈로그이고 **설치된 것이 아니다**: 프로젝트나
  전역 레이어에 있는 팩만 부를 수 있다. 설치는 카탈로그 사본을 프로젝트 레이어로
  복사하는 것이다(`procpacks.install`, 웹의 ⤷ sub 패널, `POST /api/cflow2/packs/install`).
- 레이어 목록(`layers._candidates`)은 최상위 `*.yaml`만 읽으므로 `packs/` 아래 파일은
  일반 정의 이름으로 해석되지 않는다. 팩의 프로시저는 `<pack>:<proc>`로만 부른다.
- 역할 필터는 v1과 같은 `RoleFilter`(whitelist | blacklist)이고 역할 이름은 소문자로
  정규화한다. 판정 대상은 호출하는 런의 드라이버가 메시에서 가진 역할
  (`responders.pool(...).me_roles`)이다. 역할을 읽을 수 없으면 역할 없음으로 판정한다:
  whitelist는 거절하고 blacklist는 허용한다. 프로시저 자체의 `filter_roles`와 팩의
  `roles`가 둘 다 있으면 둘 다 통과해야 한다(`runtime.role_refusal`).
- 필터 편집은 프로젝트 레이어의 사본만 고친다(`procpacks.set_roles`,
  `POST /api/cflow2/packs/roles`, body `roles: {type, roles} | null`). 카탈로그와 전역
  사본은 고치지 않는다.
- 팩 설치·제거·역할 필터 편집(`/api/cflow2/packs/install`·`remove`·`roles`)은 사람만
  한다(claunch-8t5r0.7, 사용자 결정). 요청의 actor(`actors.from_request`)가 `agent`나
  `cflow`이면 데몬이 403으로 거절한다. 역할 필터는 어느 세션이 그 팩을 부를 수 있는지
  정하므로, 세션이 고칠 수 있으면 자기 역할을 스스로 넣을 수 있기 때문이다. 목록
  조회(`GET /api/cflow2/packs`)는 거절하지 않는다.
- 허용 규칙(사용자 결정 qa-b9b833c7): 부를 수 있는 것은 작업의 `calls`에 있는 이름과,
  설치된 팩의 프로시저 중 역할 필터가 허용하는 것의 합집합이다. `calls`에
  `<pack>:<proc>`를 적을 수도 있다. 에이전트의 `flow_call`과 웹의 호출이 같은 판정을
  쓴다.
- 예시 팩: 패키지의 `packs/unreal`(whitelist `[unreal]`). `editor-handoff`(forkable)는
  에디터 전용 작업을 사람 `operator`에게 배정하는 beads 이슈로 만들고, `build-check`는
  Build.cs 의존성·UHT 매크로·권위 경계·unity 빌드 이름 충돌을 점검하고, 다른 UE 프로세스가
  없을 때 `build_command` 파라미터로 받은 프로젝트의 빌드 명령을 실행한다. 규칙의 원문은 prompt
  pack `unreal-runtime`과 `unreal-operator`다.
- 예시 팩: 패키지의 `packs/demo`(역할 필터 없음). `demo:relay-demo`는 데몬 API 데모
  절차(2.15)를 다른 런 안에서 부르는 래퍼다. 본문은 레이어의 일반 프로시저이고 팩
  프로시저는 그것을 `call:` 하나로 부른다. 팩 파일은 `layers.load_file`로 컴파일되므로
  그 `call:`의 이름은 부르는 런 디렉터리의 레이어에서 찾는다(`procpacks.load`).
  본문 이름이 팩 프로시저 이름(파일 이름)과 같으면 컴파일러가 재귀 호출로 거절하므로
  본문은 다른 이름(`relay-demo-body`)을 쓴다.

#### 2.12.2 포크 호출과 인라인 fallback (claunch-8t5r0.2)

호출하는 작업이 `fork_calls: true`를 선언하고(작업 키) callee 정의가 최상위
`forkable: true`를 선언하면(`kind: procedure`에서만 허용) 호출은 fork 모드다. 한쪽만
선언하면 inline이다. `flow_call`의 `mode: inline`은 두 선언이 있어도 inline으로 부른다
(`mode`는 `auto` | `inline`).

- fork 모드 호출은 `calls[c<n>].fork.status = queued`로 기록되고, callee 런은 드라이버
  없이 만들어진다(두 세션이 같은 callee를 진행하지 않도록).
- 데몬의 클록(`Cflow2Clock._fork_calls`)이 다음 순서로 판정한다. 드라이버가 살아 있는가,
  harness가 복사할 대화를 디스크에 가졌는가(`spawn.can_fork`), 드라이버가 quick-fork가
  아닌가, 남은 컨텍스트가 `cflow2_fork_min_context` 이상인가(6.4의 fork 위임과 같은 검사).
- 통과하면 드라이버를 quick-fork하고(`self_merge_allowed`), 사본이 callee를 진행한다
  (`runtime.call_forked`: fork `running`, callee 드라이버 = 사본). 사본은 같은 워크트리와
  브랜치에 서 있고 커밋하거나 브랜치를 바꾸지 않는다(사용자 결정 qa-d4b3e667). 돌아오는
  것은 callee의 결과 값과 사본의 `handoff` 요약이다.
- 판정이 거절이거나 quick-fork 요청이 실패하거나, 사본이 callee가 끝나기 전에 종료하면
  inline fallback이다(`runtime.call_fork_fallback`): `mode = inline`,
  `fallback {cause, at, fork_session?}`, callee 드라이버를 원래 드라이버로 되돌린다.
  사용자에게는 두 경로로 알린다.
  - 세션 헤더(`#term-subproc` 칩)와 세션 목록 카드(`.sess-subproc` 줄)가 호박색으로
    `fork→inline`과 원인을 보여 준다(2.12.3의 rail 데이터).
  - 알림: `spawn_events.report(kind="fallback", site="cflow2 sub procedure fork")`가
    경고 세션 이벤트와 토스트를 낸다.
  - 드라이버의 터미널에는 `call_fallback_block`이 들어가고, 런 저널에 `fallback`
    이벤트(`route: inline`)가 남는다.
- 판정을 통과한 호출은 이어서 세션의 fork 풀 `quick_fork:<세션>`(실행 중 fork 3개)에
  자리를 얻어야 한다. 풀이 차 있으면 기다리고, 대기 상한을 넘으면 inline fallback이다.
  규칙은 2.17.1의 「fork 풀」 항목이다(claunch-az237.11.1부터 `fork_calls`에도 적용).
- 복사본이 callee를 붙잡은 채 끝내지 못하는 것도 fallback 사유다(claunch-i4fne). 시계가
  `running`인 fork 호출을 볼 때마다 두 조건을 잰다.
  - **대기 상한**: fork가 시작된 뒤 callee를 기다린 시간이
    `daemon.cflow2_fork_callee_max`(초, 기본 1800, 0 이하는 상한 없음)를 넘으면 전환을
    시작한다. 기산점은 fork 시작 시각이므로, 정상 진행 중이거나 사람 결정을 기다리는
    callee도 전환 대상이다 — 상한이 재는 것은 「일이 없는 시간」이 아니라 「복사본을
    붙잡은 시간」이다. 그런 callee에 기본 1800초가 맞는지는 운영에서 확인한다
    (claunch-e2yov).
  - **드라이버 정체**: callee 저널의 마지막 사건이 `driver_mcp_stale`이고(시계가
    `MCP_LIVENESS_AFTER` 동안 드라이버의 `/mcp` 호출을 보지 못할 때 남긴다) 그 뒤
    `DRIVER_STALE_GRACE`(60초) 동안 새 사건이 없으면 전환을 시작한다. 표지가 이 fork보다
    오래됐거나 다른 드라이버의 것이면 무시한다.
- 전환은 **복사본을 먼저 멈추고** 그 종료를 확인한 뒤에만 드라이버를 원래 드라이버로
  옮긴다(`fork_call_stopping` → `call_fork_stop` 저널). callee에 두 작성자가 생기지 않게
  하려는 순서다. 복사본이 `CALLEE_STOP_GRACE`(300초) 안에 사라지지 않으면 fallback하지
  않고 드라이버에게 한 번 알리며 `call_fork_stop_failed`를 남긴다 — 그 복사본은 손으로
  종료해야 한다. 복사본이 사라졌어도 callee가 그사이 끝났으면 fallback하지 않는다(결과가
  돌아오는 중이다). 전환하면 `call_fork_fallback`이 대기 초(`waited_seconds`)와 종료
  확인(`copy_exited`)을 fallback 레코드와 `fallback` 저널 이벤트에 싣는다. cause는 셋으로
  갈린다: 복사본이 callee가 끝나기 전에 종료, 대기 상한 초과, 드라이버 정체.

#### 2.12.3 실행 상태 표시와 사용자 호출 (claunch-8t5r0.3, .4)

- `/api/cflow2/rail`의 행에 `subprocs`가 있다(`cflow2_web.rail_subprocs`): 열린 호출마다
  id, procedure, pack, label, mode, by(`agent` | `user`), scope, fork{status, session},
  fallback. 세션 카드의 v2 줄 아래 `⤷ sub <procedure> · <mode>` 줄과 헤더 칩이 이 값을
  그린다. 호출이 끝나면 둘 다 사라진다.
- `GET /api/cflow2/procedures?cwd=&scope=&node=`(`runtime.callable_procedures`)는
  작업의 `calls`, 설치된 팩의 프로시저, 카탈로그 팩의 프로시저를 **모두** 나열하고 각
  항목에 `available`과 `why`를 싣는다. `why`는 `call`이 거절할 때와 같은 판정이다(런
  상태, 활성 작업 없음, 이미 열린 호출, 카탈로그 전용, 역할 필터, 재귀, 깊이, 컴파일
  오류).
- 같은 응답의 `calls`는 그 런의 호출 기록 전부다(`cflow2_web.calls`: 열린 것과 끝난
  것, procedure, 부른 작업, status·outcome, mode, by, callee 런의 scope). 패널은 이
  목록을 「Calls in this run」으로 최신부터 보여 주고, 각 줄이 callee 런 페이지
  (`#/wf/<scope>|<cwd>`)로 이어진다(claunch-5h24e.2). 세션 카드·헤더 칩은 지금처럼
  열린 호출만 그린다.
- 런 페이지(`GET /api/cflow2/run`)의 `calls`는 호출마다 callee 런의 보고를 함께 싣는다
  (claunch-az237.12). 필드는 다음과 같다.
  - `journal`: `ok`, `missing`(callee 슬롯에 저널이 없다), `unreadable` 가운데 하나다.
  - `reports`: callee 저널의 `reported` 이벤트를 오래된 것부터 싣는다. 각 항목은 node,
    instance, outcome, by, ts, text, value다. text와 JSON으로 직렬화한 value는
    `CALL_REPORT_CHARS`(4000자)에서 자르고 `text_truncated`·`value_truncated`를 표시한다.
  - `calls`: callee가 다시 부른 호출이다. 형태가 같고, `CALL_REPORT_DEPTH`(3)단계까지
    싣는다. 그보다 깊은 호출은 `truncated: true`만 싣고 저널을 읽지 않는다.
  - 데몬은 callee 슬롯마다 파일(저널, checkpoint, state)의 크기와 mtime을 키로 읽은 결과를
    캐시한다. 그래서 바뀌지 않은 callee는 페이지를 다시 읽어도 파싱하지 않는다.
  - Reports 카드는 보고의 `instance`가 같은 호출을 그 카드 아래 접힌 `⤷ <procedure>` 항목으로
    보여 준다. 항목에는 callee 런 페이지 링크, callee 보고(최신부터, 카드와 같은 markdown
    렌더러), 중첩 호출이 들어간다. 저널이 없으면 「기록 없음」을 표시한다.
  - 이 값은 사람이 보는 화면에만 실린다. 원세션의 `flow_status`에 실리는 `calls`는 바뀌지
    않는다(bookkeeping 호출의 문맥 규칙).
- 웹의 ⤷ sub 패널(`subprocs.js`)은 이 목록을 그대로 보여 주고, 부를 수 없는 항목은
  비활성으로 두고 `why`를 마우스오버 툴팁과 본문에 적는다. 「available only」 체크박스가
  목록을 거른다. 호출은 `POST /api/cflow2/call {cwd, scope, procedure, node, with,
  mode}`이고 런의 활성 작업에 붙는다. 호출 기록의 `by`는 요청의 actor로 정한다:
  관리 세션의 클라이언트가 보내는 actor 헤더(`agent`·`cflow`)가 있으면 `agent`, 그
  밖(웹 쿠키, 관리 세션 밖의 셸)은 `user`다(claunch-8t5r0.7). 활성 작업이 없으면 모든
  항목이 비활성이다. 호출 뒤 데몬이 드라이버에 알림을 넣고, 알림에 호출한 쪽(세션
  이름 또는 사용자)을 적는다.
- 같은 패널에서 팩을 설치·제거하고 역할 필터를 편집한다(2.12.1).

#### 2.12.4 improv-worker-v2의 작업 단위: coding·design·investigation procedure (claunch-5h24e)

improv-worker-v2는 회차의 작업 본체를 동적 호출로 부른다. 호출되는 정의는 패키지
레이어의 `kind: procedure` 파일 세 개다.

| 정의 | 부르는 작업 | 본문 | 반환(ok) |
|---|---|---|---|
| `improv-work-v2` | item의 `work` | 그룹 found(found-issue) 안의 그룹 slices(fork-slice) 안의 `implement`, parallel_fork면 `slice-merge` | files, summary, tried, found?, delegated?, stack_open? |
| `improv-design-v2` | worker-round의 `design` | `architect`, `design-record`(이슈에 `DESIGN:` 코멘트와 후속 구현 이슈) | summary, design, evidence, alternatives, validation, tried, followups? |
| `improv-investigation-v2` | worker-round의 `investigation` | 그룹 found 안의 `investigate`, `answer-record`(이슈에 `ANSWER:` 코멘트, 변경이 필요하면 후속 이슈) | summary, answer, evidence, tried, needs_change, followups?, found? |

- 어느 쪽을 부르는지는 회차 성격 `data.round_kind.kind`다. worker-round가 회차
  시작에 coding으로 쓰고, full 회차의 `round-kind`가 시작 입력 `round_mode`
  (auto | coding | design | investigation, 2.6 「회차 리셋과 잠금」)로 덮어쓴다. auto면 에이전트의
  `round-kind-choice`가 고른다. 에이전트가 선택지 `user-delegation`을 고르면
  사용자 질문 `round-kind-ask`(ask-user, 선택지 coding·design·investigation, 대시보드 알림)가
  열리고 그 답이 회차 성격이 된다(`by: user`, `reason`은 답의 이유, claunch-5h24e.3).
  세 번 reframe으로 답하면 coding이다. investigation이면 회차 본문(`round-body`)이 batch
  (일감 루프·착지) 대신 `investigation` 하나이고, 작업 위치 게이트·브랜치·착지 매체·코딩 전
  시뮬레이션(`work-setup`)도 건너뛴다. 이슈는 wrapup이 조건부 규칙
  `investigation-round`에 따라 `answered (investigation round)` 사유로 닫는다.
- design(architect)은 요구사항·제약·구조·인터페이스·대안·검증 계획을 작성한다.
  작업 위치 게이트·브랜치·착지 매체·코딩 전 시뮬레이션과 구현 batch를 건너뛰고
  `improv-design-v2`를 호출한다. wrapup이 `DESIGN:` 기록을 확인한 뒤
  `designed (design round)` 사유로 이슈를 닫는다. 후속 구현 이슈는 별도로 관리한다.
  두 회차도 저장된 세션 작업 경로는 복원해 조사와 설계에 사용한다.
  design·investigation 입력은 코딩 승인을 false로 잠근다. auto와 다음 회차의
  auto 리셋은 유지된다. 기존 `work` 회차 입력은 새 런에서 `coding`으로 지정한다.
  이미 실행 중인 런은 시작할 때 고정된 정의를 계속 사용한다.
- 세 정의는 `include: [improv-worker-v2]`로 워커의 규칙·조각·프로시저를 가져온다.
  규칙의 `deliver`에 `implement`·`architect`·`investigate`를 적은 것(scope-discipline,
  record-tries, plan-panel, plan-stance)이 callee 작업에 붙는다. no-premature-rebase는 구현에 적용된다. 규칙은
  워커 정의에서만 고친다.
- 기존 작업(`work`, `investigation`)의 label과 returns는 그대로라서 item의
  `bind: work_report`와 그 값을 읽는 노드는 바뀌지 않는다. 위임 경로
  (`delegate-work`)는 호출을 거치지 않는다.
- 호출은 부르는 순간의 정의와 data 사본으로 고정된다. 회차 도중 `round_mode`나 정의
  파일을 바꿔도 이미 연 호출에는 소급하지 않는다.
- 실행 상태는 ⤷ sub 패널의 「Calls in this run」(2.12.3)과 런 페이지의 Calls 표에
  보인다.

#### 2.12.5 improv-worker-v2의 bookkeeping procedure (claunch-az237.1)

카테고리 배치·지식 기록 참조·지식 기록 임시본·용어집 임시본은 forkable procedure다.
워커의 네 작업은 각각 `calls: [<procedure>]`와 `fork_calls: true`만 가진 얇은
작업이고, 탐색·작성·임시본 기록은 원세션의 quick-fork에서 돈다(2.12.2). fork를 세울
수 없으면 엔진의 inline fallback이 원세션에서 같은 procedure를 돌린다. 어느 경로든
부르는 작업이 받는 것은 callee의 return 값뿐이다(`runtime._call_result`). 코딩 전
`category-tag`(phase=intake) 작업은 claunch-smufv가 없앴다 — 그 호출은 회차를
세우고 반환값을 읽는 노드가 없었고, 카테고리 배치는 이제 회차 마감 뒤 한 번만 선다.

| 정의 | 부르는 작업 | params | 반환(ok) |
|---|---|---|---|
| `improv-category-v2` | `category-refresh`(phase=wrapup) — phase=intake는 남아 있으나 워커는 부르지 않는다 | owner, issue, goal, phase | assigned, path?, created?, draft_id?, note |
| `improv-knowledge-recall-v2` | `knowledge-recall` | owner, issue, goal | records(`{id, impact}`), note, query? |
| `improv-knowledge-v2` | `knowledge-record` | owner, issue | draft_ids, note |
| `improv-glossary-v2` | `glossary-draft` | owner, issue | draft_ids, note, pending? |

- 절차 문구 중 둘 이상이 함께 쓰는 조각(카테고리 배치 `category-tag`, 앞 회차 임시본
  소급 점검 `retro-fix`)은 `kind: library` 파일 `improv-bookkeeping-common`에 있고, 세
  procedure가 include한다. 워커에 남은 조각 `bookkeeping-call`은 네 작업이 호출 뒤에
  따르는 공통 절차(fork면 기다림, inline이면 진행, call_result 옮김)다.
- `owner`는 원세션 이름이다. 카테고리 payload는 `items`에 owner 세션과 회차 이슈를
  반드시 적는다 — 생략하면 데몬이 임시본을 남긴 세션(fork)을 배치한다.
- fork가 남긴 임시본은 fork 세션 소유다(`wrapup_draft`는 부른 세션에 묶인다). 그래서
  fork의 `wrapup_list`에는 원세션·앞 fork의 임시본이 보이지 않는다. 마감의
  `category-refresh`는 트리에서 원세션의 배치를 읽어 중복을 판정하고, 소급 점검은
  보이는 것만 본다. 임시본 소유자를 원세션으로 기록하는 것은 데몬 쪽
  claunch-az237.3이다.
- 시작 입력 `knowledge_recall`·`knowledge_record`·`glossary_draft`는 그대로 각 작업을
  켜고 끈다. 옛 입력 `bookkeeping_fork`와 후보 전용 procedure `improv-category-plan-v2`는
  없어졌다(사용자 결정 d-default).

#### 2.12.6 improv-worker-v2의 회차 보고서 (claunch-1uvx5.6)

회차 보고서 HTML은 forkable procedure `improv-round-report-v2`가 쓴다. 노드가 부르는
`flow_call`이 아니라 엔진의 `invoke`(2.17)다. 쓰는 규격은 `round-report` 스킬
(`report_spec.SKILL_MD`)이 정본이다.

| 자리 | 시점 | 방식 | phase |
|---|---|---|---|
| land의 `round-report-early` | 착지 요청(integration-request)과 landing-nudge 직후 | 비동기(`async: round_report_job`). 드라이버는 착지 감시로 가고, confirm-landed 뒤 `round-report-early-wait`(await, 1800 s)가 받는다 | landing-wait |
| worker-round의 `round-report` | 마감(wrapup) 뒤, bookkeeping `concurrent` 블록(category·knowledge·glossary 세 갈래) 앞 — `round_report.path`가 빈 회차만 (claunch-smufv) | 동기 | after-wrapup |
| worker-round의 `round-report-stamp` | 그 뒤 | wait 프로브 `claunch report stamp --from-run` | — |

- 두 invoke 모두 fork가 서면 드라이버의 quick-fork가 드라이버의 대화를 가진 채로 쓴다.
  fork를 세울 수 없으면 드라이버가 inline으로 쓴다. 비동기 쪽은 그때 착지 감시 앞에서
  먼저 쓴다.
- 경로가 빈 회차: 착지 요청 없이 끝난 회차(차단, 보류, PR 제출, 결과 대기, 조사·설계
  회차)와, 비동기 호출이 블록을 떠나며 취소된 회차(rebase·remeasure·decline, 옛 형식의
  landed 선택), await 시간 초과, callee 실패(`fail: value`로 `{ok: false}`)다.
- worker-round 첫머리의 `round-report-reset`·`round-start-mark`(procedure
  `round-report-mark`)가 `round_report.path`를 비우고 회차 시작 시각 `round_start.since`를
  남긴다. 두 invoke는 이 시각을 `report path --since`로 넘긴다.
- 페이지는 착지 상태 줄을 `data-claunch-landing` 요소로 비워 둔다. `report stamp
  --from-run`은 프로브 환경의 `CFLOW_DATA_ROUND_REPORT.path`(페이지)와
  `CFLOW_DATA_ROUND_CLOSE.landing`(wrapup 보고의 landing 한 문장, worker-round가
  `{seq: [wrapup], bind: round_close}`로 남긴다)을 읽어 그 요소의 글자만 바꾼다.
  요소가 없으면 `<body>` 바로 뒤에 한 줄을 넣는다. 종료 코드 0 = 찍음, 3 = 찍을 것이
  없음, 2 = 오류이고, 0이 아니면 판정 불가 한 번으로 끝나 회차는 그대로 간다.
- 예전 노드 `round-report`는 session 실행기로 대화 없는 자식을 세웠다(routing slot
  `report`, `session_workflow: oneshot-job-v2`). 그 노드와 slot은 없어졌다.

### 2.13 사용자 조율 워크플로우 (`improv-coordinator-v2`)

`improv-coordinator-v2`는 사용자와의 지속적인 요구사항 조율, 영역별 워커 배정,
결과 검토와 후속 작업 접수를 위한 별도 정의다. 부모는 필요한 조사와 구현도 직접
수행한다. 자식의 기본 정의는 `improv-worker-v2`이며 기존 워커의 기본값과 입력은
변경하지 않는다. `ask-common`의 질문 형식을 재사용한다.

한 런의 `group jobs` 안에서 `coordinate`가 사용자 접수를 계속하고, 일감마다
`coordinate-issue` 프로시저 인스턴스가 진행된다. 새 일감을 보드에 등록한 다음:

```json
{
  "group": "jobs",
  "with": {
    "board": "/absolute/repository",
    "issue": "project-123",
    "key": "/absolute/repository#project-123"
  }
}
```

위 인자로 `flow_fork`를 호출한다. `board`는 존재하는 저장소의 절대 정규 경로다.
다른 보드에서 같은 이슈 id를 써도 key가 다르다. 동일 key의 추가 fork는 기존 멤버를
유지하고 새 멤버를 바로 종료한다. 기존 일감의 요구 변경은 해당 멤버와 이슈에
반영하고, 독립 후속 요구만 새 이슈·멤버로 만든다. 다른 보드 사이에는 각 이슈의
경로와 id를 코멘트로 연결한다.

| 상태 | 저장 위치 |
|---|---|
| 일감의 목표·범위·담당자·완료 근거 | 해당 저장소의 beads 이슈 |
| 멤버의 보드·이슈·key | 인스턴스별 `params` |
| 조율 진행 인덱스 | `jobs` 컬렉션, key별 owner·evidence·status |
| 등록 이력 | `registered` log. 중복 방지에 사용하므로 consume하지 않음 |

멤버에 공유 `bind: claim`이나 `worker-round`를 병렬 배치하지 않는다. `data`와
`result`는 런 공유 상태다. 이 정의의 결과 참조는 해당 노드가 떠나는 순간 실행되는
`do`에서만 사용하고, 후속 작업은 params와 이슈별 컬렉션·보드를 읽는다.
IR의 병렬 진행은 별도의 LLM 대화나 작업 디렉터리를 만들지 않는다. 실제 구현을
병렬 실행하려면 각각 워크트리를 가진 자식 세션에 배정한다.

부모는 조율·위임·검토만 하고 저장소 파일을 고치지 않는다(claunch-az237.2). 사용자의
즉석 수정 요청도 이슈를 만들고 `flow_fork`로 등록한 뒤 `assign`으로 워커에 맡긴다.
예전 정의의 `direct` 경로(`direct-prepare`·`direct-work`·`direct-recover`)는 없어졌다.
`coordinator-check --direct-ready|--direct-clean`은 그 경로로 시작한 런의 verify가 이유를
읽을 수 있게 「removed」 메시지와 exit 1로 끝난다.

조율 부모는 착지 큐나 스택을 직접 운영하지 않는다. 독립 워커는 해당 저장소의
리더에게 착지하고, 미착지 코드에 의존하는 작업은 그 코드의 워커가 stacked 자식을
두어 기존 `stack-v2`로 통합한다. 이 방식으로 사용자 조율의 부모 관계와 코드 통합
관계를 분리한다.

제어 지점은 다음과 같다.

- `coordinate`가 사용자 접수를 계속한다. 단순히 큐가 비었다는 이유로 런을 끝내지
  않는다. 이 정의에는 정상 종료 문이 없고, 런의 종료는 사용자의
  `claunch cflow2 abort`로 한다. 루프 상한(max 500)에 닿으면 엔진이 사람에게
  `loop_limit` 승인을 세운다.
- 사람 게이트에 기한을 두는 배치는 게이트 안이 아니라 감싸는 `timeout` 노드가 진다:
  `choose`의 `timeout`은 후보 그룹(부모·응답자)의 응답 기한이고, 사람에게 내려온
  게이트는 그 기한에 묶이지 않는다(2.11).
- 일감 보류는 사용자 질문을 거친다. 보류 이슈는 완료로 닫지 않고 재개 조건을 남긴다.
- `closed`의 verify는 지정한 보드의 실제 이슈 상태가 closed인지 조회한다.
- 멤버 실패는 해당 일감의 복구로 이어지고 다른 멤버는 계속 진행한다.

보드·체크아웃 검사는 패키지 명령 `claunch cflow2 coordinator-check`가 수행한다.
이 명령은 조회만 한다. 저장소 특화 테스트와 제품 적합성 평가는 각 일감의 담당 절차와
검토 보고가 책임진다. 보드 closed 상태만으로 코드 품질을 증명한다고 해석하지 않는다.

한 런의 멤버는 완료분을 포함해 최대 128개, 일감당 선택 반복은 최대 500회다.
상한에 가까워지면 사용자에게 알리고, 이어갈 런을 새로 시작할지는 사용자가 정한다
(그때 이 런을 abort한다). 진행 중 런을 강제 교체해 미완료 일감을 삭제하지 않는다. 실행 중인 서비스의 반영·재시작 조건은 각 일감에
명시하며, 이 정의에 서비스 재시작 동작은 없다.

정적 검사 경고 `concurrent-write-overlap`은 의도한 구성이다. 동적 멤버의 파일
경로를 검사기가 확정할 수 없어 발생한다. 실제 부모 파일 쓰기는 `direct` 슬롯으로
직렬화하고 자식은 별도 워크트리를 사용한다. `max_visits: 0`은 세션 수명의 총
노드 방문 수를 제한하지 않는다는 선언이고, 각 반복과 멤버 수에는 위의 상한이 있다.
`force_target` 노드가 없으므로 `unbounded-visits` 경고는 붙지 않는다(claunch-1ltj1).

### 2.14 레이아웃 메타데이터 (claunch-yklgu.1)

레이아웃은 워크플로 정의의 일부가 아니다. 정의는 참조만 갖고, 레이아웃 자체는
워크플로 옆 **별도 파일**에 둔다. 정의 파일이 비대해지지 않게 하려는 것이고,
정의의 의미·게이트·스키마는 이 절로 바뀌지 않는다.

```yaml
# 워크플로 (선택)
layout: df2s.review@1

nodes:
  seed:
    prompt: 씨앗을 옮긴다
    layout: df2s.seed@1      # task에만 붙는다; 그 노드가 살아 있는 동안 이 참조가 이긴다
```

`layout:`은 최상위와 task에만 붙는다(조합자 매핑에는 붙지 않는다).

참조는 `<id>@<version>`, 곧 이름이다(경로는 거절한다 — 정의와 같은 규칙). 파일은
각 레이어 디렉터리(`layers.search_dirs`) 아래 `layouts/<id>.yaml`에 둔다.

```yaml
layout: df2s.review
version: 1
api: 1
title: 검토 화면
components: [declaration_table, batch_review]   # 허용 컴포넌트 type 목록
blocks:
  - type: declaration_table
    title: 선언
  - type: batch_review
    title: 검토
```

- `components`를 생략하면 그 파일이 선언한 블록 type들이 허용 목록이 된다.
- 레지스트리는 이 파일들의 색인이다: `id` · `version` · `api` · `components`.
  `GET /api/cflow2/layouts?cwd=`가 그것을 내고, `GET /api/cflow2/layout?cwd=&scope=`가
  한 런의 view model을 낸다.
- 컴파일은 참조를 **한 번** 풀어 결과를 `chart.meta`(`layout` · `node_layouts` ·
  `layouts`)에 넣는다. 그래서 런의 `chart.json` 스냅숏이 시작 시점의 레이아웃을
  들고 있고, 나중에 파일을 고쳐도 진행 중인 런은 움직이지 않는다.
- 런을 서빙하는 것은 그 스냅숏 위의 view model이다:

  ```json
  {"layout": "df2s.review@1", "api": 1, "title": "검토 화면",
   "blocks": [{"type": "declaration_table", "title": "선언"}]}
  ```

- 레이아웃 문제는 **런을 멈추지 않는다**. 허용 목록에 없는 블록 type은
  `{"type": "unknown", "layout": ..., "unknown_type": ..., "note": ...}` 자리 표시로
  내려가고 나머지는 그대로 그려진다. 참조가 풀리지 않거나 파일이 `api` 1이 아닌
  계약을 요구하면 컴파일 경고 + 자리 표시 블록이지, 컴파일 오류가 아니다.
- 데몬 토큰은 서버에 남는다. 두 라우트는 데몬의 인증을 그대로 지나고, 응답 본문에
  자격 증명을 싣지 않는다.

### 2.15 데몬 API 데모 절차 (`relay-demo-body`, `relay-demo-v2`, `demo:relay-demo`; claunch-bqwf9, .1)

데몬 API 데모 절차는 claunch 데몬 API에만 의존하는 별도 프로세스(데모)를 워크트리에서
만들고, 데몬과 별개의 relay 터널로 사용자에게 노출한 뒤, 사용자가 thread로 보내는
요청을 짧은 회차로 처리한다. claunch-al7b9(결정 타임라인 데모, `demos/timeline/`)가
거친 절차를 옮겼다.

절차의 정본은 파일 하나이고, 부르는 정의가 둘이다(claunch-bqwf9.1, 사용자 결정
「둘 다 유지(얇은 래퍼)」):

| 파일 | 정의 | 용도 |
|---|---|---|
| `workflows/v2/relay-demo-body.yaml` | 프로시저 `relay-demo-body` | 단계·규칙·verify의 정본. 절차를 고칠 때는 이 파일만 고친다 |
| `workflows/v2/relay-demo-v2.yaml` | 워크플로 `relay-demo-v2` | 단독 실행. 시작 입력을 params로 넘기는 `call:` 하나 |
| `workflows/v2/packs/demo/relay-demo.yaml` | 팩 프로시저 `demo:relay-demo` | 다른 런의 활성 작업에서 호출. params를 그대로 넘기는 `call:` 하나 |

정적 `call:`은 팩 이름(`<pack>:<proc>`)을 받지 않는다. 팩 프로시저는 작업의 동적
호출(2.12)로만 부를 수 있고, 팩이 설치되어 있어야 한다. 그래서 단독 실행용 워크플로는
팩을 거치지 않고 본문을 직접 부른다. 팩을 설치하지 않아도 `relay-demo-v2`는 동작한다.

다른 런 안에서 부르는 방법: 사람이 이 작업 공간에 팩 `demo`를 설치한다(웹의 ⤷ sub
패널 또는 `POST /api/cflow2/packs/install`. 에이전트의 요청은 403이다, 2.12.1). 설치한
뒤에는 어느 런이든 활성 작업에서 ⤷ sub 패널이나 `flow_call`(`procedure:
demo:relay-demo`, `with: {issue, demo_dir, tunnel_name?}`)로 부른다. 팩에 역할 필터가
없으므로 역할과 무관하게 부를 수 있다. 호출된 런이 끝나면 부른 작업에
`call_result`로 `ok {demo_dir, tunnel_url, commits, deferred}`가 돌아온다.

쓰는 경우: 본체(데몬 모듈, `web/static`)를 바꾸기 전에 화면과 쓰기 범위를 사용자와
반복해서 맞춰야 하는 기능. 데모는 데몬 HTTP API만 쓰므로 데몬 재기동 없이 고치고
다시 띄울 수 있다. 본체로 옮기는 일은 런 끝에 자식 이슈로 남는다.

params(워크플로에서는 같은 이름의 시작 입력): `issue`(필수, 데모 이슈. 미룬 일이 이
이슈의 자식으로 걸린다), `demo_dir`(필수, 예 `demos/timeline`), `tunnel_name`(데몬
터널과 다른 이름, 비우면 `claunch-<데모 이름>-dev`). claunch-bqwf9에서는 `issue`와
`demo_dir`을 비워 시작할 수 있었다. 이번에 둘 다 필수가 되었다: 본문 안의 verify는 params를
환경 변수 `CFLOW_IN_<NAME>`으로 읽고, params는 호출 시점에 고정되어 런 도중
`flow_input`으로 바꿀 수 없기 때문이다. scaffold의 verify는 `demo_dir`이 비면 거절한다
(전에는 비어 있을 때 아무 `demos/*/README.md`로도 통과했다).

| 단계 | 하는 일 | 다음으로 넘어가는 조건 |
|---|---|---|
| `align` · `align-confirm` | thread로 설계 질문을 제안서 형식(문제 제기, 선택지, 기대 효과와 리스크)으로 묻고 결정 목록을 만든다 | 사람이 `go`를 고른다(`revise`면 다시 정렬) |
| `scaffold` | 데몬 클라이언트, 수집기·원장, 투영, 허용 목록 명령, 서버, 개발 루프, `README.md` | verify: `demo_dir`이 비어 있지 않고, `<demo_dir>/README.md`가 있고, 작업 트리가 깨끗하다 |
| `relay-list` | `store.relays_config()`의 id와 주소를 읽는다(토큰은 출력하지 않는다) | 개수(`count`)로 분기 |
| `relay-missing` | relay가 0개일 때 relay 없이 진행할지 묻는다 | 사람이 `local-only` 또는 `stop`을 고른다 |
| `relay-pick` | relay가 2개 이상일 때 relay id를 선택지로 사람에게 묻는다. 1개면 이 단계 없이 그 relay를 쓴다 | 사람의 답 `decision`이 relay id다 |
| `relay-connect` | `RelayUplink`로 별도 터널을 등록하고 `https://<relay>/t/<터널>/`을 playwright로 측정한 뒤 주소를 thread로 알린다 | verify: 작업 트리가 깨끗하다 |
| `iterations` · `iterate` | thread 요청 하나마다 원인 확인 → 수정 → playwright 측정 → 커밋 → `thread_reply` → 이슈 코멘트 | verify: 작업 트리가 깨끗하다. 사용자가 끝내자고 하면 결과 `ended` |
| `end-confirm` | 반복을 끝낼지 묻는다 | 사람이 `end`를 고를 때만 루프를 나간다 |
| `deferrals` | 미룬 일과 본체 통합을 이슈의 자식 이슈로 만든다 | verify: `issue`에 parent-child 자식 이슈가 있다 |
| `wrapup` | 회차별 요약, relay 정보, 자식 이슈 id를 이슈 코멘트와 thread에 남긴다. 브라우저 주소와 이 런의 커밋 목록을 보고한다 | 프로시저가 `ok {demo_dir, tunnel_url, commits, deferred}`를 반환한다 |

모든 작업에 실리는 규칙: 실제 세션에 사용자로 행동하는 명령의 성공 경로를
실행하지 않는다(거절 경로만 실측), 데몬 재기동·정지를 하지 않는다, 산출물은
`$CLAUNCH_SCRATCH`·`$CLAUNCH_TEST_DIR`에 둔다, 데몬·relay 토큰은 데모 서버 밖으로
내보내지 않는다. 검사는 `tests/test_cflow2_relay_demo.py`가 한다. 구조 검사는 세 정의
모두에 돌고, 팩은 임시 프로젝트에 설치한 뒤 실제로 호출해 본문의 첫 작업까지 확인한다.

### 2.16 실행 중인 런의 정의 갱신 (claunch-f1og0)

런의 차트는 시작할 때 고정된다(`chart.json`). 그래서 정의를 고쳐도 이미 도는 런에는
닿지 않고, 회차 경계(`recur`, 2.1)에 이르러야 적용된다. 권한 게이트·단계·capability
처럼 실행 구조에 관계되는 변경은 그 경계가 몇 시간 뒤일 수 있어 기다릴 수 없다.
사람이 그 갱신을 지금 적용한다.

**적용 조건 — 살아 있는 callstack이 자리를 지킬 때만.** 갱신은 살아 있는 인스턴스를
새 차트의 노드에 다시 붙이는 일이다. 판정은 세 축을 모두 만족해야 하고, 하나라도
어긋나면 거절한다(`runtime.match_instances`).

| 축 | 조건 | 어긋날 때 |
|---|---|---|
| 노드 id | 인스턴스의 `node`가 새 차트에 있다 | `no node with this id` |
| 타입 | 같은 id의 노드 타입이 같다 | `node type changed` |
| 부모 체인 | 새 차트의 `parent`가 살아 있는 부모 인스턴스의 노드와 같다 | `parent chain changed` |

태스크 노드 id는 `nodes:` 아래 이름이다(`frontend._compile_task`). 프롬프트·게이트를
고치거나 단계를 더해도 그 id는 그대로이므로, 가장 흔한 변경은 통과한다. 태스크 이름을
바꾸면 id가 바뀌어 거절된다 — 그때는 거절이 안전한 실패이고, 어긋난 프레임이 근거로
보고된다.

**자리 옮김(재배치).** id 매칭은 `seq`의 `frame['idx']`와 `cond`의 `frame['branch']`를
지켜 주지 않는다. 살아 있는 단계 앞에 단계를 끼우면 그 뒤 인덱스가 전부 밀려, 런이
다음에 엉뚱한 형제로 진행한다. 그래서 적용은 각 프레임의 인덱스를 살아 있는 자식의
노드 id에서 다시 계산한다(`runtime._reseat_frames`). 저널의 `definition_updated.reseated`가
그 수다.

**적용하지 않는 것.** 이미 실행 중인 태스크의 프롬프트는 다시 띄우지 않는다. 바뀌는
것은 런이 아직 들어가지 않은 구조, 그 게이트, capability다. 근거는 요청 자체다:
「프롬프트 변경까지 소급해서 전달할 필요는 없고, 권한 게이트 등이 새로 반영되는게 급해」.

동작은 인스턴스가 진입할 때 그 정의 텍스트(`prompt`와 규칙 본문)를
`inst["prompt_src"]`에 고정함으로써 선다(`runtime._prompt_src`). 이미 들어간 태스크는
그 문구를 계속 읽고, 갱신 뒤에 들어가는 태스크는 새 문구를 읽는다. 규칙은 id가 아니라
**본문**(`text`·`when`)까지 고정한다 — 조건부 규칙의 `text`는 그 태스크의 프롬프트 끝에
붙는 문구라(2.5), id만 고정하면 규칙 문구를 되쓴 갱신이 진행 중 태스크의 프롬프트를
바꾼다. **적용되는 규칙의 id 목록도 함께 고정한다**(`runtime._rule_ids`): 갱신이 그
노드에 규칙을 더하거나 빼면, 살아 있는 목록으로 프롬프트를 만들면서 규칙 행만 옛 목록을
싣거나 그 반대가 되어 한 태스크가 서로 다른 두 프롬프트를 말하게 된다. 그래서 프롬프트도
규칙 행도 `prompt_src["rules"]`를 읽는다(`src`가 없으면 노드의 목록).
`status`가 프롬프트를 싣는 자리(태스크 행 `tasks[].prompt`, 대기 중인 질문 행
`asks[].task_prompt`, 선택지 행 `choices[].prompt`)와 규칙 행(`tasks[].rules`)이 같은
출처를 읽는다 — 사람이 읽고 있는 질문의 문구도, 그 옆에 선 규칙 행도 갱신으로 바뀌지
않는다. 같은 규칙이 **위임 브리핑**(`runtime.brief`)에도 적용된다(claunch-kivuk): 브리핑은
네 번째 렌더 자리이고, 그 태스크가 위임 안에서 **이미 진입한** 인스턴스를 가지면 그
`prompt_src`로, 아직 진입하지 않았으면 지금 차트로 렌더한다 — 브리핑의 `rules` 행도
같은 출처에서 id 목록과 본문을 읽는다. 이미 시작한 일은 옛 문구를, 아직 시작하지 않은 일은 새
문구를 읽는다는 것이 이 기능의 전부이므로, 위임 트리 전체를 고정하지도 전체를 풀지도
않는다. 환경(`env`)은 고정하지
않는다: `prompt` 템플릿은 매번 렌더되고, 고정된 규칙의 `when`도 매번 `env`로 다시
평가되므로 태스크 중에 입력이 바뀌면 다음 읽기에 반영된다(2.6, claunch-cetzf.1).
`prompt_src`가 없는 인스턴스(그 키가 생기기 전에 쓰인 상태), 또는 `rule_bodies`가 없는
옛 `prompt_src`는 지금 차트의 문구로 읽는다.

**새로 선언된 입력(claunch-31aee).** `data.inputs`는 시작할 때 그 정의의 입력 선언으로
채워진다(2.6). 그래서 갱신이 입력을 새로 선언하면 런에는 그 키가 없고, 그 입력을 읽는
프롬프트의 `${data.inputs.<이름>}`은 해결되지 않은 채 렌더되며 `when`은 `null`로
평가된다. 적용은 새 정의가 선언했지만 `data.inputs`에 없는 키에만 값을 쓴다. 값은
시작 때와 같은 규칙(`inputs.initial`: `default`가 있으면 그 값, 없으면 타입의 빈 값)을
따르고, 그 결과로 성립하는 `lock`을 새 키에 적용한다. 각 키는 저널에
`input_set {by: definition-update}`로 남고, `definition_updated.inputs_added`와 적용
결과의 `inputs_added`가 그 이름 목록이다. 이미 있는 키(시작 값, 사람이 쓴 값)는 그대로
두고, 새 정의가 바꾼 기본값을 진행 중인 런에 소급하지 않으며, 새 정의가 더는 선언하지
않는 키도 지우지 않는다.

**시작 입력의 재적용(claunch-31aee.1).** 런의 스냅숏은 시작 입력을 접어 넣은 차트다
(`inputs.apply`: `input-invariant-<n>` 규칙과 그 `probe` 모니터, `spec.acceptance`와
`RULE_ACCEPTANCE` 규칙, `data.inputs`). 다시 읽은 정의는 접기 전의 차트이므로, 그대로
비교하면 입력을 가진 런은 정의를 고치지 않아도 늘 `differs`로 판정되고, 그대로 넣으면
갱신 뒤에 들어간 태스크의 프롬프트에서 사용자 불변식과 완료 기준이 빠지고 프로브
모니터도 사라진다. 그래서 두 경로 모두 다시 읽은 정의를 먼저 접는다
(`runtime._fold_inputs`). 비교(`definition_check`, `update_definition`의 「이미 같음」
판정)는 스냅숏에 접혀 있는 값으로 접는다 — 시작 뒤 사람이 `set_input`으로 바꾼 값은
정의 변경이 아니므로 `same`이다. 적용은 런이 지금 가진 `data.inputs`(새로 채운 키 포함)로
접는다. 검사 타입(`invariants`·`acceptance`)은 `set_by`를 받지 않아 시작 뒤에 바뀌지
않으므로(2.6), 실제로 접히는 검사 값은 시작 값과 같다. 이미 들어간 태스크는 위의 고정 규칙대로 옛 문구를
유지한다. 적용 결과의 `after` 다이제스트는 접은 차트의 것이다.

**차트 고정의 나머지는 그대로.** `checkpoint._commit`은 이제 `replace_chart=True`를
받은 커밋에만 다른 차트 텍스트를 통과시킨다. 그 밖의 모든 쓰기는 이전처럼
`chart changed within a run`으로 거절한다. `chart.json`은 체크포인트의 사본이므로
교체 시 함께 다시 쓴다(`store.commit`).

**판정과 표면.** `runtime.definition_check`가 read-only로 `none`·`same`·`differs`·
`mismatch`·`unreadable`을 낸다. 비교는 차트의 내용이고, `source`(컴파일한 파일 경로)와
`src`(파일:줄)는 빼고 센다 — 데몬이 패키지를 `<데몬 디렉터리>/cflow2-package`로
고정하므로 그 두 값은 정의가 그대로여도 달라진다(`runtime.chart_digest`).
컴파일러가 기본값으로 쓰는 키(`runtime.COMPILER_DEFAULT_KEYS`)도 값이 비어 있으면
(`None`·`False`·`[]`·`{}`) 빼고 센다. 컴파일러가 새 키를 배우면 그 기본값을 모든 차트에
쓰므로, 그 키가 없던 시절의 스냅숏이 정의가 그대로여도 `differs`로 읽혔다(claunch-l2jh0.5).
빼는 자리는 그 키가 놓이는 위치(노드, 노드의 `ask`, `ask.from`의 항목, `meta.inputs`의 선언)뿐이다.
그 밖의 항목은 값이 비어 있어도 비교에 든다 — 입력·param에 더한 `default: false`, 호출의
`with`에 준 `false`, `data` 맵 안의 `lock: false`는 정의의 변경이다.

데몬은 기동할 때 한 번만 검사한다(`daemon/cflow2_definition.py`). 대상은
`session_category`가 running·hold·paused이고 그 슬롯에 살아 있는 런
(`runtime.LIVE_STATUSES`)이 있는 세션뿐이다. 주기 폴링은 없다 — 정의는 드물게 바뀌고,
폴링은 거의 항상 「변화 없음」인 사실을 위해 런마다 컴파일을 되풀이한다. 판정은 프로세스
메모리에 남고, 측정하지 않은 슬롯은 `unmeasured`로 읽혀 아무것도 표시하지 않는다.
판정의 키는 런 레이어가 쓰는 scope다(`store.normalize_scope`) — 스윕·레일은 `s15@main`을,
HTTP 호출자는 `s15`를 줄 수 있으므로 원문으로 키를 잡으면 같은 슬롯이 두 항목이 되고,
적용 뒤 `forget`이 스윕의 낡은 판정을 남긴다(`daemon/cflow2_definition._key`).

판정을 버리는 자리는 셋이고, 셋 다 「그 런이 이제 무엇을 실행하는가」가 바뀌는 순간이다
(claunch-wlk4s):

1. **사람이 적용했을 때** (`POST /api/cflow2/definition-update`, `daemon/api.py`) — 적용
   직후 같은 슬롯을 다시 재어 응답에 싣는다.
2. **회차가 정의를 다시 읽었을 때** (`runtime.start_next_round`) — `recur: {auto: true}`
   슬롯의 다음 회차는 `_next_round_chart`가 디스크에서 정의를 다시 읽어 시작하므로, 그
   런은 이미 새 정의로 돈다. `reloaded`가 참일 때만 버린다: 정의를 못 읽어 스냅숏으로
   떨어진 회차(`reloaded` 거짓)는 이전 판정이 여전히 참이다.
3. **`rounds: true` 루프의 회차 반복은 버리지 않는다.** 그 루프는 차트를 바꾸지 않고
   입력만 되돌리므로(`runtime._loop_iterate`), 판정이 재는 대상이 그대로다 — 여기서
   버리면 진짜 갱신 필요가 화면에서 사라진다.

2를 빠뜨리면 기동 스윕이 `differs`로 잰 런이 다음 회차에서 자연히 새 정의로 옮겨간
뒤에도 카드가 계속 「누르세요」라고 말하고, 눌러도 `applied=false`(「already runs this
definition」)만 돌아온다.

표면은 넷이다: `GET /api/cflow2/definition-check`(판정), `POST
/api/cflow2/definition-update`(적용, 거절은 409와 어긋난 프레임), 세션 헤더바의
`⇧` 컨트롤(`web/static/cflow2def.js`), 그리고 왼쪽 세션 목록 카드의 `⇧` 마크
(`web/static/app.js`의 `applyCflow2Badges`, claunch-f1og0.1)다. 뒤의 둘은 같은
`/api/cflow2/rail` 행의 `definition_update`를 읽고, 적용할 것이 없으면 그리지
않는다. 판정 자체는 `DefinitionUpdateUi.stateOf` 한 곳에서 나오므로 두 표면이 같은
런에 대해 다른 답을 그릴 수 없다. 자리가 없는 프레임이 있으면 헤더에서 누른 색이
호박색이고, 눌러도 서버가 409로 어긋난 프레임을 돌려준다.

**색은 보조 신호이고, 형태가 1차 신호다** (claunch-wlk4s). `differs`(적용 가능)와
`mismatch`(적용 불가)는 같은 `⇧` 글리프를 쓰므로, 색만으로는 그 둘을 배운 사람에게만
구별된다. 적용 불가 쪽에 사선 한 획을 `::after`로 얹는다 — rail 마크와 헤더 칩이 같은
획을 쓰고(`style.css`), `position: absolute`라 레일 줄의 렌더 폭을 바꾸지 않는다. 획은
`currentColor`이므로 자기 색에서 벗어나지 않고, `pointer-events: none`이라 링크 클릭을
먹지 않는다.

두 표면은 **부착된 세션이 바뀔 때** 다시 그려진다. 레일 행은 목록을 다시 만들 때
`applyCflow2Badges`가 행마다 값을 읽어 맞지만, 헤더의 칩은 `app.js`의
`renderTermNote()`가 그린다 — 세 attach 경로(`freshAttach`·`restoreTerminal`·
`snapshotAttach`)와 매 폴링이 이 함수를 부르므로, rail 응답이 그대로인 채 세션만
바뀌어도 칩이 따라온다(`refreshCflow2Rail()`의 시그니처 조기반환은 이 자리를 덮지
않는다).

레일의 마크는 **버튼이 아니라 표시**다. 카드 전체가 이미 그 런의 페이지로 가는
링크이므로, 그 위에 누를 것을 얹으면 링크 클릭을 삼켜야 한다. 적용은 헤더의
컨트롤이 맡고, 레일은 「어느 런이 누름을 기다리는가」만 훑어보게 한다.

### 2.17 엔진 호출: `invoke`와 `await` (claunch-az237.11.1)

`flow_call`(2.12)은 작업을 받은 에이전트가 부르는 호출이다. `invoke`는 정의가 부르는
호출이다. 엔진이 노드에 들어가는 순간 procedure를 중첩 런으로 시작하고, 에이전트는
아무것도 하지 않는다. 설계의 근거는 s7435-j 설계 문서(claunch-az237.11) 3.1·4.1·10절이다.

```yaml
body:
  - {invoke: {procedure: improv-knowledge-v2, with: {topic: "$inputs.issue"}, bind: kn}}
  - {invoke: {procedure: probe, with: {target: a}, async: ha, bind: ra}}
  - {invoke: {procedure: probe, with: {target: b}, async: hb, bind: rb}}
  - work
  - {await: {of: [ha, hb], settle: allSettled, seconds: 1800, bind: both}}
```

#### 2.17.1 규칙

**invoke 키.**

| 키 | 값 | 기본값 |
|---|---|---|
| `procedure` | 계층(2.12)에서 찾는 procedure 이름 또는 팩 이름 `<팩>:<이름>` | 필수 |
| `with` | 매개변수. `params`의 표현식 규칙과 같다 | `{}` |
| `mode` | `auto` / `fork` / `inline` | `auto` |
| `fail` | `value` / `raise` | `value` |
| `async` | 핸들 이름. 없으면 동기 호출 | 없음 |
| `queue_max` | fork 풀 대기 상한(초) | 데몬 값 |
| `bind` | callee 결과를 담을 변수 | 없음 |

- **해석.** procedure 찾기, `kind: procedure` 확인, block 매개변수 거절, 재귀와
  깊이(`CALL_DEPTH_MAX` 4), 역할 필터, 매개변수 검사는 `flow_call`과 같다. 작업의
  `calls:` 허용 목록은 보지 않는다 — 부르는 쪽이 정의 자신이다. 해석이 실패하면
  callee 실패와 같이 `fail` 규칙을 따른다(저널 `invoke_refused`).
- **fork 여부.** `auto`와 `fork`는 callee가 `forkable: true`일 때 fork 모드다. `fork`인데
  callee가 forkable이 아니면 inline으로 돌고 `fallback`이 기록된다. `inline`은 항상
  inline이다. 호출 기록은 `calls[c<n>]`에 `by: engine`으로 남는다.
- **동기 invoke.** 노드는 `calling`으로 기다리고 callee 결과로 끝난다.
- **드라이버가 아직 없는 런.** fork를 기다리는 callee 런은 드라이버 없이 만들어진다.
  그 런의 invoke는 드라이버가 정해질 때까지 기다렸다가(저널 `waiting kind: invoke_driver`)
  다음 tick에 시작한다. fork 사본 안의 호출은 사본이 quick-fork라서 inline으로 돈다.
- **비동기 invoke.** fork가 서면(또는 풀에서 대기하게 되면) 노드가 바로 끝나고 블록이
  다음 노드로 간다. 핸들은 그 invoke가 속한 seq가 쥔다. callee가 inline으로 도는
  경우(forkable이 아님, `mode: inline`, fork 거절)에는 동기 호출과 같이 callee를 먼저
  끝낸다. 그때 짝이 되는 `await`는 이미 끝난 핸들을 읽고 지나간다.
- **결과.** `fail: value`이면 callee의 `ok`가 아닌 결과를 `ok {ok: false, reason}`으로
  넘긴다. `fail: raise`이면 callee 결과를 그대로 넘긴다. 비동기 invoke의 `bind`는
  callee 결과가 도착할 때 쓰인다.
- **실패 표시(DECISION C).** `fail: value`로 넘긴 실패는 세 곳에 남는다.
  - 호출 기록의 `masked_fail {outcome, reason, at, notified}`. 해석 단계의 거절은
    `invoke_refusals`에 같은 모양으로 남는다.
  - 세션 레일: `rail_subprocs`가 끝난 호출도 `masked_fail`과 함께 싣고, 카드 줄과
    헤더 칩이 `⤷ sub <procedure> · fail: <사유>`를 호박색으로 보여 준다.
  - 알림: 데몬 클록이 한 번 `spawn_events.report(kind="invoke_fail",
    site="cflow2 invoke")`를 낸다(경고 세션 이벤트와 토스트).

**await.**

- `of`는 같은 seq 안에서 앞서 시작한 핸들 목록이다. `settle`은 concurrent와 같다(`all`,
  `allSettled`, `race`, `any`, `quorum:K`, 기본 `allSettled`). 값은 핸들 이름 →
  `{outcome, value}`이다.
- 판정이 끝나면 아직 열린 핸들은 취소된다. `seconds`가 지나면 `timeout`
  `{seconds, pending}`으로 끝나고 열린 핸들을 취소한다.
- **취소.** 핸들을 쥔 블록을 떠나면(timeout, catch, 런 종료) 열린 호출이 취소된다:
  callee 런을 중단하고 저널에 `call_cancelled`를 남기며, 실행 중인 fork 사본에는
  `fork.stop: requested`를 적는다. 데몬 클록이 그 사본을 종료하고 `sent`로 바꾼다.

**컴파일 검사.** 다음은 컴파일 오류다.
- 앞에서 시작하지 않은 핸들의 await, 같은 핸들의 두 번 시작·두 번 await.
- await하지 않은 핸들.
- 비동기 invoke의 `bind`를 같은 블록의 다른 노드가 쓰는 경우. 동기 invoke의 bind는
  검사하지 않는다.
- seq(목록) 밖의 비동기 invoke.
- 작업의 `queue_max`가 `fork_calls` 없이 쓰인 경우, 또는 0보다 작은 경우.

패키지의 v2 정의는 모두 이 검사를 지나 컴파일된다(`tests/test_cflow2_invoke.py`의
`test_every_packaged_v2_definition_compiles`).

**fork 풀(DECISION A).**

- 풀 `quick_fork:<세션>`의 용량은 3이다. 한 드라이버 세션의 실행 중 fork 호출 수를 그
  체크아웃의 모든 런에서 센다. 판정은 클록의 `Cflow2Clock._fork_pool_admit` 한 곳에
  있고, claunch-az237.11.3이 이 판정을 자원 표로 옮긴다.
- fork 거절 검사(2.12.2의 네 가지)를 먼저 하고, 통과한 호출만 풀을 본다. 거절은 지금처럼
  바로 inline fallback이다.
- 풀이 차 있으면 대기열에 들어간 순서(`queued_ts`)대로 자리를 받는다. 대기 상한은
  `min(queue_max, cflow2_fork_queue_max)`이다. 호출에 `queue_max`가 없으면 데몬 값
  `cflow2_fork_queue_max`(기본 600 s, 웹 Settings에서 편집)를 쓴다. `queue_max: 0`이면
  풀이 찼을 때 바로 inline이다.
- 대기에 들어간 호출은 `fork.pool_wait {since, why}`를 한 번 기록한다(저널
  `call_pool_wait`). 비동기 invoke는 이때 노드가 끝나 블록이 다음으로 간다.
- 상한을 넘으면 inline fallback이다(원인 `fork pool quick_fork:<세션> full ... for Ns`).
  노드를 이미 떠난 비동기 invoke가 이렇게 inline이 되면 `preempt`가 서고, 그 callee가
  끝날 때까지 이 런의 `flow_report`·`flow_select`·`flow_fork`·`flow_call`이 거절된다.
  드라이버는 거절 문구가 가리키는 callee 스코프를 먼저 진행한다.
- 작업 키 `queue_max`는 `fork_calls: true`와 함께 쓰며 그 작업의 `flow_call`에 같은
  상한을 준다.

**기존 `fork_calls`에 대한 동작 변경.** 이 변경 전에는 `fork_calls` 호출이 풀 없이 바로
quick-fork됐다. 지금은 같은 드라이버의 실행 중 fork가 3개를 넘으면 기다린다.
improv-worker-v2의 knowledge·category fork(`fork_calls: true`, `queue_max` 없음)는 이제
대기 상한 600 s를 쓴다. 그 yaml에 60 s를 넣는 일은 claunch-az237.11.7의 범위다.
동시 fork 수의 실측(2026-11-24, 이 저장소의 메인 체크아웃과 워크트리 677개의 `.cflow2`
저널 4,705개): `call_forked` 177건(2026-11-23T07:32Z ~ 2026-11-24T14:33Z), 드라이버
세션 35개. 세션별 최대 동시 실행 fork 수는 35개 모두 1이었다. 3개 이하인 동안 결과는
이전과 같다(`test_up_to_three_forks_take_the_pool_at_once`).

**제외 범위.** 그룹 fork 위임(`flow_fork`)은 이 풀에 들어가지 않는다(claunch-az237.11.3).
mutex와 자원 표(.11.2), acquire와 `cflow2_pools`(.11.3), signal(.11.4), Resources 탭(.11.5),
yaml 전환(.11.7)은 이 절의 범위가 아니다.

**표시.** status의 `waits`에 `invoke`(callee를 기다리는 invoke 노드)와 `await`(열린 핸들
`pending`)가 실린다. `calls` 항목에는 `handle`·`async`·`awaited_by`·`preempt`·
`masked_fail`이 더해진다. 런 페이지의 Calls 표에 `async` 열이 있다.

#### 2.17.2 `mutex`: 임계 구역 (claunch-az237.11.2)

`do`는 이 블록 인스턴스가 이름 있는 키를 쥐는 동안에만 돈다. 키는 머신 하나에 하나인
자원 표 `<base home>/daemon/cflow2-resources.json`에 있고, 그 파일은 OS 파일 잠금
(`cflow2-resources.lock`)으로 직렬화된다. 엔진의 `_mutate`가 데몬 클록과 MCP·CLI 프로세스
양쪽에서 돌기 때문에 표는 데몬 메모리가 아닌 파일에 둔다(window의 claunch-afmzw와 같은
이유). 구현은 `cflow2/resources.py`다. 설계 근거는 claunch-az237.11 설계 문서 3.2·3.5·4·5절이다.

```yaml
- mutex:
    name: "index:${data.workspace_move.worktree}"   # 렌더 결과가 키 이름
    scope: repo        # run | session | repo | machine (기본 run)
    wait: 600          # 필수. 대기 상한(초)
    do: [slice-merge]
    else: [index-busy] # 선택. 없으면 결과 lock_timeout
```

**키.** `mutex:<scope>:<한정자>:<name>`이다. 한정자는 scope마다 다르다.

| scope | 한정자 |
|---|---|
| `run` | 런 slot 디렉터리 |
| `session` | 런의 드라이버 세션 |
| `repo` | `git rev-parse --git-common-dir`의 실경로(git 밖이면 디렉터리 실경로) |
| `machine` | 빈 값 |

`name`의 `${...}`는 진입할 때 렌더된다. 렌더되지 않는 참조(null, 실패)가 남으면 블록은
`fail`로 끝난다.

**소유자와 재진입(d-lock-owner).** 소유자는 키를 얻은 블록 인스턴스(런 slot + 인스턴스)다.
같은 런에서 이 블록을 감싼 mutex가 이미 쥔 키를 요청하면 기다리지 않고 `lock_reentry`로
끝난다. 호출 결과를 기다리는 caller의 블록이 쥔 키도 같다. 기준은 아래 「호출 경계」다.
같은 런이라도 concurrent 분기 둘은 서로 다른 소유자이므로 차례로 실행된다. callee 런이
잡은 키는 그 callee 런의 것이다.

**대기.** 자리가 없으면 키별 대기열의 끝에 선다(엄격한 FIFO). 인스턴스는 `await:
resource`로 기다린다. 해제는 같은 표 쓰기에서 맨 앞 대기자를 보유자로 옮기고, 그 런은
클록의 다음 틱이나 그 런을 바꾸는 다음 호출에서 `do`로 간다. `wait`초가 지나면 대기열에서
빠지고 `else`로 간다. `else`가 없으면 `lock_timeout`(비-ok)으로 끝난다. `wait: 0`이면
대기열에 서지 않는다.

**교착(d-deadlock, DECISION B).** 대기를 표에 등록하는 같은 잠금 구간에서 대기 그래프를
따라간다: 요청한 키 → 그 보유자 → 그 보유자 안에서 기다리는 블록의 키 → … 이 경로가
요청자를 감싼 보유 블록으로 돌아오면 사이클이다. 그때 대기를 등록하지 않고, 기한이 지난
대기와 같이 `else`로 간다(없으면 `lock_timeout`). 사이클 전용 outcome 이름은 두지 않는다.
저널에 `resource_deadlock {cycle: [{key, holder}…]}`가 남는다. 식 이름으로 생긴 교착도 이
검사가 잡는다. 이 검사는 mutex에만 있다. semaphore(acquire, .11.3)의 교착 탐지는
claunch-az237.11.9의 범위다.

**호출 경계(claunch-az237.11.10).** 재진입 판정과 사이클 검사는 이 런의 보유 블록에 더해,
이 런을 기다리는 caller의 보유 블록도 읽는다. 호출(`flow_call`, `invoke`)이나 중첩
delegation 런이 열리는 순간, 부른 인스턴스를 감싸고 키를 쥔 mutex 블록의 소유자 id를 새
런의 parent 링크에 `mutex_holders`로 복사한다. 그 caller가 다른 런의 callee이면 caller가
물려받은 목록도 함께 복사한다. 새 런은 디스크의 caller state를 다시 읽지 않는다. inline
callee는 caller가 저장하기 전에 본문에 들어가기 때문이다. 그래서 링크를 따라가는 깊이
상한이나 읽기 실패가 없다. 사슬의 깊이는 호출 깊이 상한(`CALL_DEPTH_MAX`)을 따른다.

- (a) callee가 caller가 쥔 키를 요청하면 기다리지 않고 `lock_reentry`로 끝난다
  (사용자 결정 d1). caller는 callee가 끝나야 그 블록을 떠나므로 그 대기는 풀리지 않는다.
- (b) caller가 X를 쥐고 callee가 Y를 요청하고 Y의 보유자가 X를 기다리면 사이클이다.
  callee의 대기 기록이 caller의 블록을 ancestors에 싣기 때문에, 어느 쪽이 사이클을
  닫든 닫는 쪽이 대기를 등록하지 않고 `else`(없으면 `lock_timeout`)로 간다(DECISION B).

목록을 싣지 않는 경계는 두 가지다.

- fork로 도는 `async` invoke: caller의 블록이 계속 진행하므로 callee가 도는 동안 키를
  풀 수 있다. 이 callee는 다른 소유자이고 caller 뒤에 줄을 선다. inline으로 도는
  async invoke(`mode: inline`, forkable이 아닌 절차)는 caller가 기다리는 동안 먼저
  돌므로 동기 호출과 같이 목록을 싣는다. fork가 대기열에 선 뒤 데몬이 거절해 inline으로
  바뀐 callee는 목록 없이 열린 채로 남고, 이 경우는 `wait` 기한이 대기를 끝낸다.
- side 런(`<scope>+<side>`): parent 링크가 없다. 그래서 사슬이 그 자리에서 끝난다.

caller의 블록이 목록을 복사한 뒤 키를 놓았으면(호출을 기다리는 인스턴스가 취소된 경우)
그 소유자 id는 표의 보유자에 없으므로 판정에 쓰이지 않는다.

**해제.**

- **블록 이탈.** ok·비-ok·취소·`return`·런 중단·step out 모두 인스턴스가 사라지는 경로
  (`_forget`)를 지나고, 그 트랜잭션의 save가 commit 직전에 표에서 지운다. 블록의 결과가
  정해지면 블록 자신의 `on` 처리기보다 먼저 해제한다. 트랜잭션이 거절되면(예외) 해제도 쓰이지
  않는다.
- **쓰기 실패.** 표를 쓰지 못하면 런 상태에 `release_pending [{key, owner, instance,
  error}]`이 남고 저널에 `resource_release_pending`이 남는다. 살아 있는 런은 다음 틱에서,
  끝난 런은 클록이 그 slot을 지날 때(`runtime.retry_release_pending`) 다시 쓴다. 남아 있는
  동안 런은 quiescent가 아니다.
- **세션 종료(d-release).** 데몬 `exit_hooks`(`Cflow2Clock.session_exited` →
  `end_sides`)가 그 세션이 드라이버인 보유와 대기를 지운다. failed로 끝난 기록은 지우지 않고,
  사람이 그 기록을 kill·archive·remove할 때 `settle_hooks`(`session_settled`)로 지운다.
  pause는 종료가 아니다. 대기열에서 빠진 대기는 그 런의 다음 틱에서 기한이 지난 대기와 같이
  끝난다(`resource_timeout {lost: true}`).
- **데몬 재기동.** 표는 파일로 남고 재기동 때 지우지 않는다. 클록의 첫 패스와 그 뒤 60 s마다
  (`RESOURCE_RECHECK`) 보유자마다 소유 런을 다시 읽어, slot이 없거나 다른 런이거나 런이
  끝났거나 그 인스턴스가 키를 기록하지 않으면 지운다. 대기자는 기동 뒤 300 s
  (`WAITER_GRACE`, window의 `REATTACH_GRACE`와 같은 값)가 지난 패스부터 같은 검사를 받는다.
  쓴 지 60 s(`FRESH`) 안 된 항목은 아직 commit되지 않은 트랜잭션의 것일 수 있어 건너뛴다.

**강제 해제와 `lock_lost`**는 claunch-az237.11.5의 범위다. 세션 종료로 보유가 지워져도
`do`는 계속 돈다.

**컴파일 검사(설계 3.5).**

| 검사 | 판정 |
|---|---|
| `wait` 없음 | 오류 |
| `scope`가 네 값 밖 | 오류 |
| 같은 정적 이름(같은 scope)의 mutex를 그 `do` 안에서 다시 잡음 | 오류 `mutex-reentry` |
| concurrent 분기, group의 `do`와 `member`가 정적 이름 둘 이상을 서로 다른 순서로 잡음 | 오류 `mutex-order` |
| `name`이 식(`${...}`) | 경고 `mutex-dynamic-name` |

중첩 검사는 어휘적 포함에만 걸린다. `else` 안이나 다른 concurrent 분기의 같은 이름은 중첩이 아니다.
동적 호출(invoke) callee 안의 mutex는 정적으로 보이지 않는다. 오류는 컴파일(`compile_text`)이
거절하고, 같은 판정이 `claunch cflow2 check`에도 나온다. 강제 이동(2.11)의 대상은 mutex
안에 둘 수 없다(이동이 키를 얻지 않는다).

**표시.** status의 `waits`에 `{kind: resource, key, holder, position, granted, deadline}`이
실린다. `position`은 1부터 센다. 저널 이벤트는 `resource_requested`, `resource_granted`,
`resource_released`, `resource_timeout`, `resource_reentry`, `resource_deadlock`,
`resource_release_pending`이다. 세션 레일 칩, Window 페이지 Resources 탭,
`claunch cflow2 resources`는 claunch-az237.11.5의 범위다.

**반영.** 엔진과 데몬 코드이므로 착지 뒤 사용자가 데몬을 재기동해야 반영된다.

## 3. IR

IR은 JSON으로 직렬화되는 statechart다. 버전은 `ir_version`(현재 1)으로 표시한다.

```json
{
  "ir_version": 1,
  "name": "improv-worker-v2", "kind": "workflow", "description": "…",
  "meta": {"default_role": "worker", "filter_roles": null, "default_child_cflow": null, "priority": 0},
  "params": {…}, "returns": {…}, "data": {…},
  "rules": {"no-master-merge": {"text": "…", "why": "…", "effect": {…}}},
  "spec": {…},
  "root": "n0",
  "nodes": {
    "n0": {"type": "seq", "children": ["n1", "n2"], "src": "improv-worker-v2.yaml:40"},
    "n1": {"type": "task", "label": "intake", "title": "…", "prompt": "…", "text_id": "…",
           "executor": ["inline"], "needs": [], "returns": {…}, "effects": [], "rules": ["…"],
           "verify": null, "ask": null, "done_when": "…", "budget": null}
  }
}
```

`meta`에는 위 네 키 외에 `max_visits`(2.1)와 `inputs`(2.6, 컴파일러가 채운
선언)가 실린다. 런타임이 시작 입력을 적용한 스냅샷에는 `meta.inputs_applied:
true`가 붙는다. 작업 노드에는 `effects_declared`(작성자가 `effects` 키를 썼는지)가
붙는다 — `effects: []`(효과 없음 선언)와 키 생략(알 수 없음)을 구분하기 위해서다.
wait 노드에는 `undecided_max`가 붙는다.

| 노드 type | statechart 대응 | 필드 |
|---|---|---|
| `task` | 원자 상태 | 2.2절 필드 + `label` |
| `seq` | 복합 상태(순차) | `children`, `pass_prev` |
| `cond` | 가드 전이를 가진 복합 상태 | `branches: [{guard, child}]` |
| `choose` | 외부 선택 전이 | `prompt`, `chooser`, `options: [{name, description, guard, child}]` |
| `loop` | 복합 상태 + 자기 전이 | `mode`(while/until/foreach/retry), `guard`, `max`, `child`, `between`, `every`, `items`, `as`, `parallel`, `rounds`(선언한 루프의 반복이 회차라는 표시, 2.1) |
| `concurrent` | 동시성 영역 | `branches: {name: child}`, `settle` |
| `timeout` | 시간 전이를 가진 복합 상태 | `child`, `seconds`, `else` |
| `try` | 복합 상태 + 결과 전이 | `child`, `catch: {outcome: child}`, `finally` |
| `wait` | 외부 이벤트 대기 원자 상태 | `probe`, `poll`(`poll_pace`), `seconds`(`seconds_pace`), `undecided_max`, `wake`, `describe`; `wait until`이면 `until`, `consume`; 타이머면 `backoff`(`same`, `factor`, `max`), `park` |
| `group` | 동적 병렬 영역 | `child`, `member`(펼친 프로시저의 루트), `limit`, `limit_counts`(쓴 때만), `settle`, `name` |
| `control` | 전이 | `op`(continue/break/raise/return/end), `target`, `outcome`, `value` |
| `scope` | `call`을 펼친 복합 상태 | `proc`, `child`, `with`, `bind`, `params`(블록 param 제외), `returns` |

`seq`는 두 가지 출처 표시를 더 가질 수 있다: `splice: {block, call}`(블록 인자를
놓은 자리. `call`은 블록을 받은 호출의 scope id), `cases: [선택지…]`(`call … cases`를
펼친 `[call, cond]` 묶음, 2.10). `control`의 `return`이 `target`을 가지면 그 scope
(또는 `$run`)를 끝낸다. 없으면 가장 가까운 scope다.

모든 노드에 공통: `id`, `type`, `parent`, `src`(원본 파일:줄), `executor`(위임
지점이면), `bind`, `on`. 선언한 노드에만: `do`(효과 목록 `[{op, at, when, …}]`),
`triggers`(`[{do, at, push?}]`, 2.8).

노드 id는 작성자가 준 `id`·작업 이름에서 만들고, 없으면 부모 id와 위치에서
만든다. 같은 정의를 다시 컴파일하면 같은 id가 나온다.

## 4. 런타임

### 4.1 상태 저장

`<repo>/.cflow2/runs/<scope>/` (v1의 `.cflow/`와 분리):

| 파일 | 내용 |
|---|---|
| `chart.json` | 시작 시점의 IR 스냅샷 사본. 시작 입력(2.6)은 스냅샷 전에 차트에 반영된다. 사람이 정의 갱신을 적용하면(`runtime.update_definition`, 2.15) 새 차트로 다시 쓰인다 |
| `state.json` | 활성 구성(active configuration), 데이터 모델, 노드별 방문 수, 위임 실행 단위, 드라이버 세션(`driver`), 중첩 위임 런이면 상위 런 위치(`parent`) |
| `journal.jsonl` | 추가만 하는 이벤트 로그 |
| `receipts/` | 위임 실행 단위의 영수증 |
| `checkpoint.sqlite3` | 상태·정의·이벤트·영수증의 트랜잭션 정본. 기존 정상 런은 다음 저장 시 전환된다 |
| `.driver` | 세션 밖에서 시작한 런에만 있다(CLI, `$CLAUNCH_SESSION` 없음). 스캔을 맡을 데몬(`daemon`), 드라이버 이름(`driver`), 시작 시각. 런이 live가 아니게 되거나 새 시작이 슬롯을 차지하면 지운다 (claunch-miiov) |

체크포인트가 있으면 런은 DB의 확정 내용을 읽고 JSON 파일은 조회용 사본으로
유지한다. 상태와 이벤트를 한 트랜잭션에 저장하며 DB 손상 시 JSON으로 자동
전환하지 않는다. 비정상 종료 시 보장 범위와 `claunch cflow2 recover` 절차는
[저장 내구성과 손상 복구](cflow2-recovery.md)에 설명한다.

중첩 위임 런(7절)은 같은 디렉터리의 `.cflow2/runs/<scope>~<위임 id>/`에 놓인다.

#### 4.1.1 slot 이름의 daemon 구분자 (claunch-9jmdz)

scope는 세션 이름 뒤에 그 세션을 매긴 daemon을 붙인 형태다:
`<세션>@<daemon>`. side 런은 `<세션>@<daemon>+<side>`, 중첩 런은 그 뒤에
`~<위임 id>`가 붙는다(`s15@main`, `s15@main+stack`, `s15@main+stack~d2`).
세션 이름은 daemon마다 따로 매겨지므로, 기본 daemon과 이름 있는 인스턴스가 같은
디렉터리에 세션을 두면 둘 다 `s15`를 가질 수 있다. 구분자 전에는 둘이
`runs/s15` 하나를 같이 썼다.

| 항목 | 규칙 |
|---|---|
| daemon id | 이름 있는 인스턴스는 그 이름, 기본 daemon은 `main`(`daemon.paths.DEFAULT_INSTANCE_ID`, 이 값을 쓰는 곳은 이 상수 하나만 읽는다) |
| 예약 | `main`은 이름 있는 인스턴스 이름으로 쓸 수 없다(`validate_instance`가 거절, `known_instances`가 제외). `default`는 여전히 유효한 인스턴스 이름이다 |
| daemon을 생략한 scope | 그 프로세스의 daemon 것으로 읽는다(`store.qualify` — `$CLAUNCH_DAEMON`, 없으면 `main`). 세션 이름만 넘기는 소비자(MCP·CLI·onboard·rail)는 그대로 맞는 slot에 닿는다 |
| `default` | 세션이 없는 slot이라 daemon을 붙이지 않는다 |
| 세션 이름으로 되돌리기 | `store.session_of`(`s15@main+stack~d2` → `s15`), 세션 관리자 조회는 `store.own_name`(다른 daemon의 slot이면 None) |
| 기록 | 런은 시작할 때 `state["daemon"]`에 자기 daemon을 남긴다 |

**구분자 이전 slot.** `runs/s15`처럼 daemon이 없는 slot은 그 daemon이 다음에
기동할 때 한 번 옮긴다(`cflow2/slot_migration.py`, 기동 훅
`daemon/cflow2_slots.py`). 옮기기 전에는 그 자리에서 그대로 읽고 쓴다
(`store.legacy_dir`): 정규 이름의 slot이 없고 옛 slot의 런이 다른 daemon을
기록하지 않았으면 옛 slot을 쓴다. 목록(`list_scopes`)은 옛 slot을 그 런이 기록한
daemon, 없으면 현재 daemon의 이름으로 보여 준다 — 구분자 전과 같은 판정이고,
옮긴 뒤에는 남지 않는다.

| 단계 | 규칙 |
|---|---|
| 시점 | 각 daemon이 기동할 때 한 번(사용자가 재시작할 때). 결과는 daemon 디렉터리의 `cflow2-slots.json`에 남고, 이 파일이 있으면 다시 하지 않는다. 다시 하려면 파일을 지운다 |
| 대상 디렉터리 | 그 daemon의 모든 세션(종료 포함)의 cwd와 cflow2 clock이 마지막으로 훑은 디렉터리 |
| 귀속 | (1) 런이 기록한 daemon (2) 런 시작 시점에 그 이름의 세션이 살아 있던 daemon이 하나 (3) 그 이름의 세션을 가진 daemon이 하나. 모든 daemon의 `sessions.db`를 읽기 전용으로 본다 |
| 귀속 불가 | 후보가 없거나 둘 이상이면 옮기지 않고 기록·로그에 남긴다 |
| 다른 daemon의 slot | 건드리지 않는다. 그 daemon이 기동할 때 옮긴다 |
| 이동 | slot의 lock을 잡고 디렉터리 이름을 바꾼 뒤, 런이 가진 scope 문자열(`scope`, 중첩 런의 `parent`, 위임의 `nested`, side 런의 `main`)을 새 이름으로 고쳐 쓰고 `slot_moved`를 저널에 남긴다 |
| 옛 이름 | 새 이름을 가리키는 심볼릭 링크를 남긴다. 재시작 전부터 살아 있는 세션의 MCP 서버는 시작할 때의 코드로 돌아 옛 이름을 읽기 때문이다. 새 코드는 링크를 목록에 넣지도 읽지도 않는다. 링크를 만들 수 없는 환경(권한 없는 Windows)에서는 로그만 남긴다 |
| 이미 있는 새 이름 | 옮기지 않는다 |
| 보관(`archive/<옛 이름>`) | 옮기지 않는다 |
| 미리 보기 | `claunch cflow2 slots [--cwd D] [--json]` — 읽기만 한다 |

기본 daemon은 같은 기동에서 `daemons/main`(예약 전에 `main`으로 띄운 이름 있는
인스턴스의 디렉터리)을 정리한다: 세션이 0건이고 그 디렉터리에서 도는 서버가
없으면 지우고, 아니면 남기고 로그에 적는다. `daemons/default`는 손대지 않는다.

**설계 선택(2026-10-14, claunch-9jmdz 코멘트의 DECISION).** 후보는 둘이었다:
slot 이름에 접미(`runs/s15@main`)와 디렉터리 한 층(`runs/<daemon>/s15`). 접미를
골랐다. 같은 이름 충돌이 남는 자리는 scope 문자열만 들고 다니는 곳(런 상태에
영속된 `parent`·`nested`, clock의 `owns`, 웹 주소, CLI `--scope`)이고, 접미를 붙이면
그 문자열 하나가 daemon을 품는다. 디렉터리 층은 상태 문자열을 그대로 두지만 scope만으로
런을 식별하지 못하게 되어 `list_scopes` 호출자와 웹 API가 (daemon, scope) 쌍을
다뤄야 한다. 메시 핸들의 daemon 구분은 이 절의 범위 밖이다(claunch-9jmdz.1).

### 4.2 실행 의미

- 활성 구성은 현재 진행 중인 원자 상태(task, wait)와 그 조상 복합 상태의
  집합이다. `concurrent`와 `group` 아래에서는 원자 상태가 여럿일 수 있다.
- 원자 상태 하나는 `pending → active → done(outcome, value)`로 진행한다.
- 결과가 나오면 엔진은 부모로 올라가며 다음 활성 상태를 정한다(`advance`).
  `on` 매핑, `try`의 `catch`, 반복의 `continue`/`break`, `concurrent`의 `settle`이
  이 단계에서 평가된다.
- 반복 상한: `loop.max`(`retry`·`foreach`의 `max` 포함)는 반복에 한 번 들어갈
  때마다의 회차 상한이다. 반복을 다시 들어가면 다시 0부터 센다. 상한에 닿았는데
  조건이 계속을 요구하면 그 반복 인스턴스가 `waiting_approval`(reason `loop_limit`)로
  멈춘다(`claunch cflow2 extend`). 사람의 답은 세 가지다. `--by N`은 상한을 N만큼
  올리고, 웹 카드·터미널 스트립의 두 버튼도 같은 것을 한다 — 그 값은 그 루프의
  `max`에 비례한다: 1/5과 3/5(정수 내림, 각각 최소 1, 두 값은 서로 다름)라 상한
  25인 루프는 「Allow 5 more」·「Allow 15 more」, 상한 5인 await-landing 루프는
  「Allow 1 more」·「Allow 3 more」다(`daemon/flow_nudge.py`의 `loop_raise_steps`,
  `app.js`의 `cf2LimitPresses`). 상한을 싣지 않은 옛 페이로드에는 5·15가 남는다.
  `--reset`(본문
  `reset: true`, CLI·API 전용이며 웹 카드에는 버튼이 없다)은 회차 수를 0으로 되돌려 반복이 선언된 `max`만큼 다시 돌게 하고,
  그때까지 올린 상한은 버린다. 반복의 위치는 유지된다: `foreach`는 다음 항목부터
  이어 가고, `retry`의 `attempt`와 모은 값은 그대로다. 한 회차도 돌지 않은 상한
  (항목 수가 `max`보다 많은 병렬 `foreach`)에는 `--reset`을 거절한다. `--stop`은
  그 반복을 `fail`로 끝낸다.
- 상한의 자기 답(`loop.self_answer`, claunch-9poqc): 반복이 `self_answer: {probe,
  describe}`를 선언하면, 상한에 선 그 반복을 **런의 driver(그 세션 에이전트)가**
  `flow_extend`(MCP)로 한 회차만 열 수 있다. 이때 엔진이 `probe`를 먼저 돌리고
  **exit 0일 때만** 연다 — 0이 아니면 상한은 그대로 서고 사람만 답할 수 있다.
  그러므로 이것은 승인이 아니라 기계가 낸 답이다: 세션은 「대기가 끝났다」를
  스스로 정하지 못하고, 워크플로가 지목한 사실(예: 착지)을 명령에게 물어 그
  답을 얻을 때만 문이 열린다. 남의 런은 열 수 없다(그 런의 driver만). `probe`는
  `wait.probe`와 같은 명령 규칙을 따르며 런 값은 환경변수(`CFLOW_DATA_<NAME>`,
  `CFLOW_IN_<NAME>`)로만 읽는다. 선언하지 않은 반복의 상한은 사람의 것이다
  (`claunch cflow2 extend`). 상한에 걸린 항목과 대기 카드에는 그 선언이
  `self_answer`로 실려 `flow_status`의 `loop_limits`와 `waiting` 이벤트에서
  보인다. 재촉 타이머가 돌지 않아도, 통지로 깨어난 턴이 이 문으로 진행한다.
- 방문 상한: 차트 최상위 `max_visits`(기본 200)를 넘는 진입은 그 노드의 본문이
  시작되기 전에 멈추고, 런은 `waiting_approval`(reason `visit_limit`)가 된다. 사람이
  `claunch cflow2 extend --visits [--by N | --stop]`(웹 `POST /api/cflow2/extend`,
  `kind: visits`)로 그 노드의 허용 방문 수를 늘리거나 그 인스턴스를 `fail`로 끝낸다.
  비교하는 방문 수는 노드의 위치에 따라 다르다(claunch-1ltj1, 사용자 결정 th-c3e992).
  - 반복 안의 노드: 부모 사슬에서 가장 가까운 반복의 현재 회차(병렬 `foreach`는 그
    항목) 안에서 그 노드에 들어간 횟수다. 회차가 바뀌면 0부터 다시 센다. 그래서
    회차마다 한 번씩 들어가는 본문은 반복의 `max`만 따르고, 한 회차 안에서 같은
    노드에 다시 들어가는 순환(본문 노드로의 강제 이동 등)은 계속 상한에 걸린다.
    실측: `milestone-scheduler-v2`의 `schedule` 반복(`max: 5000`)이 2026-12-11에
    `schedule.do`·`dispatch`·`wake` 등의 201번째 진입에서 멈췄고 사람이 다섯 번
    연장했다. 이 규칙에서는 그 반복이 `max`까지 돈다.
  - 반복 밖의 노드: 런 전체에서 그 노드에 들어간 횟수다. v2에는 goto가 없으므로
    이 경우는 강제 이동(`force_target`, 2.11)으로 다시 들어가는 노드다.
  표시용 `visits`(`$visits`)는 두 경우 모두 런 전체의 누적값이다. `visit_limits`
  항목은 반복 안의 노드면 `per: "iteration"`, `loop`(센 반복), `visits_total`(누적값)을
  함께 싣는다. 이 규칙은 엔진의 판정이므로, 데몬이 재기동되면 이미 실행 중인
  런에도 적용된다.
- 반복의 상한 정책(`loop.limit_hold`, claunch-1ltj1. 이전 이름 `loop.visit_hold`,
  claunch-fb1ej): 반복이 `limit_hold: {extend: [N...], timeout: 초, release: <bool
  입력>}`를 선언하면 그 반복의 `loop_limit` 카드와, 본문(`do`)에 걸린 방문 상한이 그
  정책으로 답해진다. `extend`는 사람이 누를 연장 폭 목록(정수 1 이상, 1~6개)이다.
  반복 상한 카드에서는 `max`의 1/5·3/5로 정하는 기본 연장 폭 대신 이 목록을 보여
  주고, 목록이 없으면 기본 연장 폭을 그대로 쓴다. 오래 도는 반복
  (`improv-coordinator-v2`의 `issue-loop`·`intake-loop`, `milestone-scheduler-v2`의
  `schedule`·`landing`)은 `[100, 500, 1000]`을 선언한다. 선언하지 않은 반복은 기본
  연장 폭을 쓴다. 기본 연장 폭은 `max`에 비례하므로 짧은 반복에는 맞는 크기다.
  `release`는 선언된 bool 시작 입력의 이름이고(아니면 검사 오류
  `visit-hold-release`), 답 「release」(`extend --release`, 방문 상한이면
  `extend --visits --release`, 웹 본문 `release: true`)는 그 입력을 `false`로 쓴다.
  반복 상한이면 반복을 마지막 값으로 `ok` 종료하고, 방문 상한이면 멈춘 본문을
  실행하지 않은 채 `ok`로 끝내 그 입력을 읽는 `while`이 거짓이 되어 반복이 정상
  종료된다. `visit_hold`로 쓴 정의도 같은 뜻으로 컴파일되고 검사 경고
  `visit-hold-alias`가 붙는다. 두 키를 함께 쓰면 컴파일 오류다.
  release는 본문과 그 아래 노드마다 방문 예산을 새로 준다: `visits`는 그대로 두고
  `visit_extra`를 `max(현재 값, visits)`로 올려 상한을 지금 방문 수보다
  `max_visits`만큼 위에 둔다. 그래서 같은 런에서
  그 입력을 다시 켜면 본문이 다시 `max_visits`번 돈다. 방문 수는 노드 key마다 런
  전체에서 세므로, 본문 밖에서도 들어가는 아래 노드는 그 바깥 경로의 상한도 같이
  늘어난다.
  `timeout`(초, `release` 필요)이 지나도록 답이 없으면 엔진이 그 release를 스스로
  적용한다(저널 `selected` `option: release, by: timeout`). `flow_status`의
  `loop_limits` 항목은 `limit_hold`를, `visit_limits` 항목은 `visit_hold`를 싣는다
  (둘 다 `extend`, `release`, `timeout`, `deadline`). 선언하지 않은 노드의 방문 상한은
  위의 +1/stop 그대로다.
- 멈춤의 범위:

  | 대기 | 범위 |
  |---|---|
  | `halt` 모니터 위반(`monitor_violation`) | 런 전체. 보고, 선택, fork, 위임 결과 제출, 응답, 시간 기반 진행(wait, timeout, 반복 간격)이 모두 거절되거나 보류된다. 데몬 실행기가 가져온 위임 결과와 통과한 verify는 보관했다가 `claunch cflow2 resume` 시점에 적용한다 |
  | `human` 단계의 ask | 그 ask를 연 작업 인스턴스만. 다른 분기는 계속 진행한다 |
  | `loop_limit`, `visit_limit` | 그 반복 또는 노드 인스턴스만 |
  | `acceptance`(2.6) | 런의 마지막 단계. 진행 중인 인스턴스는 이미 없다 |

- 런 전체 대기(halt)가 기록된 채 런이 끝나는 경로는 없다. 끝난 런에서도 그 기록은
  남고 `resume`으로 지울 수 있다. 인스턴스에 묶인 대기는 인스턴스와 함께 지워진다.
- 취소: 어떤 경로로 인스턴스가 사라지든(timeout 만료, concurrent 결정, group 취소,
  break/continue/return 전파, abort) 그 인스턴스의 대기·위임·ask가 함께 정리되고,
  런의 `status`/`reason`은 남은 대기 항목에서 다시 계산된다.
- `bind`가 있으면 노드 자신의 결과 값을 `data`에 저장한다. `spec.ensures`가 실패해
  결과가 `fail`로 바뀌어도 저장되는 값은 노드가 낸 값이다. 부모가 받는 값은
  `{reason, original}`이다.
- 병렬 `foreach` 안의 `break`는 그때까지 `ok`로 끝난 항목들의 값을 항목 순서대로
  모은 목록을 반복의 값으로 남긴다.
- 식 오류: 식 평가는 `ExprError`만 낸다(깊이 64 초과, 30자리를 넘는 정수 리터럴,
  목록·매핑을 키로 쓴 색인, 그 밖에 Python이 거절한 연산 포함). 렌더는 해석하지
  못한 참조를 원문 그대로 둔다. 가드(`cond`, `loop`, `retry.until`), `with`,
  `foreach.in`, `return` 값에서의 오류는 그 노드를 `fail`(값의 `reason`에 오류 문구)로
  끝낸다. `spec.ensures`·`monitors`의 오류는 위반으로 기록된다(`error` 필드).
  선택지 가드 오류는 그 선택을 거절한다.
- 동시 호출: 런을 바꾸는 모든 호출은 런 잠금 안에서 먼저 시간 틱(기한이 지난
  wait·timeout·ask)을 적용한 뒤 요청을 적용한다.

### 4.3 저널 이벤트

`started`(params, inputs, driver), `entered`, `left`(outcome 포함), `selected`,
`reported`, `bound`, `delegate_started`, `delegate_returned`, `delegate_failed`,
`delegate_held`, `nested_started`, `call_started`, `call_returned`, `fallback`(원인과 경로), `group_fork`,
`group_settled`, `monitor_violation`, `waiting`, `done`, `aborted`, `verify_started`,
`verify_passed`, `verify_failed`(종료 코드, 출력 끝부분, `lost`), `probe_undecided`(종료 코드, 횟수, 출력 끝부분),
`probe_waiting`(종료 코드, poll 횟수, 출력 끝부분 — 아직 아님 판정의 흔적),
`ask_routed`(그룹, 응답자), `ask_answered`(결정, 답한 쪽, 경로), `ask_timeout`,
`ask_deferred`, `ask_undelivered`, `ask_withdrawn`, `acceptance_checking`,
`acceptance_passed`, `acceptance_failed`, `acceptance_waived`, `round_requested`,
`round_auto_started`, `round_cancelled`, `select_held`, `hold_cancelled`,
`restart_requested`, `restart_completed`, `restart_interrupted`,
`restart_unsupported`, `checks_passed`, `checks_expired`. ask가 그룹을
건너뛰거나 `otherwise`로 넘어갈 때는 `fallback`(`decision: ask`)을 남긴다.

- 런의 `waiting_approval`은 열린 대기 항목에서 계산한다: `loop_limit`,
  `visit_limit`, `monitor_violation`, `acceptance`, `human` 단계의 ask가 하나라도
  있으면 `waiting_approval`, 없으면 `running`. halt가 있으면 reason은
  `monitor_violation`이다.

### 4.4 완료 기준(acceptance) 검사

시작 입력의 `acceptance` 항목 중 `probe`가 있는 것(`spec.acceptance`)은 런이
`ok`(또는 차트가 선언한 결과)로 끝나기 직전에 검사한다.

- 검사는 백그라운드에서 런 잠금 밖으로 실행한다(`acceptance_checking`). probe는
  wait·모니터 probe와 같은 방식(환경 변수로 값 전달, 종료 코드 0이 충족)으로 실행한다.
- 모두 충족: `acceptance_passed` 후 런이 끝난다.
- 하나라도 미충족: 런은 끝나지 않고 `waiting_approval`(reason `acceptance`)가 된다.
  `flow_status`의 `acceptance.failed`에 항목(`id`, `text`, 종료 코드, 출력 끝)이
  실린다. 해소 경로는 둘이다. (1) 작업을 계속해 원인을 고친다. `flow_status`(30초
  간격) 또는 데몬 클럭 틱이 검사를 다시 실행하고, 모두 충족되면 런이 끝난다.
  (2) 사람이 `claunch cflow2 approve acceptance`(웹 approve의 `node: "acceptance"`)로
  그대로 받아들인다(`acceptance_waived`). 에이전트의 `flow_approve`는 거절된다.
- `probe`가 없는 항목은 엔진이 검사하지 않는다. 규칙 `input-acceptance`로 모든
  작업 프롬프트에 실린다.
- 중첩 위임 런은 이 검사를 하지 않는다.

### 4.5 컬렉션과 trigger의 실행

**상태.** `state.json`에 `collections: {이름: {kind, items: [...], seq, epoch}}`,
`cursors: {주소: seq}`(자기 log는 이름, 다른 런의 log는 주소 전체, 이름별 cursor는
`<키>#<이름>`), `cursor_epochs: {키: epoch}`(다른 런의 log), `triggers: [{id, run, node, label, instance, at, do, round?, push?, queued_at, claimed_at?, claim_boot?}]`를
둔다. `round`는 기록할 때의 회차(`runtime.round_of`)다. 이 필드가 없는 레코드는 그
필드를 쓰지 않던 프로세스가 남긴 것이며, 수행하는 쪽이 런 상태에서 같은 값
(`round_of`)을 읽는다 — 기록하는 프로세스와 수행하는 프로세스는 따로 재기동되므로
두 코드가 어긋날 수 있다(claunch-6rjgg). 컬렉션 선언은 `chart.json`의 `meta.collections`, trigger와 `do:` 효과는 노드의
`triggers`, `do` 필드다.

**적용 순서.** 노드 인스턴스에 들어갈 때: `do`(at enter) → trigger(at enter) 기록 →
본문 시작. 떠날 때: 결과 확정 → `do`(at leave) → trigger(at leave) 기록 →
`lifecycle.reset_at`의 정리 → 부모로 진행. 런이 끝날 때: `reset_at: [finish]` 정리.
`do` 효과가 실패하면(접근 거절, 형식 오류, 식 오류) 그 노드의 결과를 `fail`로
바꾸고 값의 `reason`에 사유를 적는다.
- at leave `do`는 결과가 정해진 직후, 그 노드의 `on` 처리기보다 먼저 실행한다. 그래서
  `do` 실패로 바뀐 `fail`은 노드 자신의 `on`과 감싸는 `try`의 `catch`가 일반 `fail`처럼 처리한다.
- 중첩 위임 런은 컬렉션을 갖지 않는다. 위임된 하위 트리 안의 노드는 컬렉션을 읽을 수도
  없다(검사 오류 `collection-read-in-delegation`). 하위 트리 루트의 `do`와 trigger는 위임하는
  런이 한 번만 실행한다.
- at enter `do`가 실패해 본문 없이 `fail`로 끝난 노드도 떠나는 단계(at leave `do`,
  trigger, `reset_at`)를 거친다. 실패한 노드에서 건너뛰려면 `when: "$outcome == 'ok'"`를 쓴다.
- trigger는 생략하면 `at: enter`다. 문자열 축약형(`briefing`)과 매핑 모두 같다.
- `reset_at`은 노드 id와 라벨을 모두 받는다.

**저널.** `collection_pushed`, `collection_set`, `collection_removed`,
`collection_reset`, `collection_inherited`, `collection_watch`(코드, 바꾼 필드),
`cursor_moved`, `trigger_queued`, `trigger_requeued`(사유), `trigger_deferred`(시도·상한·간격·사유), `trigger_done`, `trigger_skipped`(사유).

**구현 계약** (모듈 사이의 경계. 이름이 바뀌면 이 표도 바꾼다)

| 함수 | 위치 | 하는 일 |
|---|---|---|
| `collections.normalize(spec, types) -> dict` | `cflow2/collections.py` | 선언 검사와 `type:` 펼치기. 프런트엔드가 부른다 |
| `collections.apply_push/apply_set/apply_remove(col_state, spec, ..., principal)` | 같은 곳 | 순수 함수. 접근·형식 검사 후 상태를 바꾸고 이벤트 dict를 돌려준다 |
| `collections.reset(col_state, spec) -> summary` | 같은 곳 | lifecycle 정리 |
| `runtime.start_side(name, *, cwd, main, workflow, params, inputs, caps, force, driver, caller)` | `cflow2/runtime.py` | side 런 시작(2.9) |
| `runtime.abort_sides(session, cwd, reason) -> list` | 같은 곳 | 세션의 살아 있는 side 런 중단(데몬) |
| `runtime.poke_peers(cwd, scope, now) -> list` | 같은 곳 | 같은 세션의 다른 런의 `wait until` 재평가 |
| `runtime.side_info(cwd, main, name) -> dict` | 같은 곳 | `side(NAME)`의 값 |
| `runtime.collection_op(op, name, *, cwd, scope, principal, session, key=None, item=None, fields=None, tid=None)` | `cflow2/runtime.py` | 외부(데몬, MCP, CLI)의 연산. 런 잠금 안에서 적용하고 status를 돌려준다. `tid`는 trigger push의 `_tid` |
| `runtime.collection_view(cwd, scope) -> dict` | 같은 곳 | 컬렉션 요약(웹, MCP, status) |
| `runtime.claim_triggers(cwd, scope, *, boot, now, held=()) -> list` | 같은 곳 | 표시되지 않은 trigger와 풀린 trigger에 표시하고 돌려준다(기록은 남는다). `held`는 호출자가 아직 들고 있는 id |
| `runtime.complete_trigger(cwd, scope, tid, performed, detail)` | 같은 곳 | 기록을 지우고 `trigger_done`/`trigger_skipped` 기록 |
| `runtime.defer_trigger(cwd, scope, tid, *, attempt, limit, interval, reason)` | 같은 곳 | 기록을 남긴 채 `trigger_deferred` 기록(다음 패스에서 다르게 잴 수 있는 실패 — 수신자가 회차 사이인 착지 push, 읽히지 않은 보드) |
| `runtime.watch_due(cwd, scope, now) -> list` | 같은 곳 | 지금 확인할 (컬렉션, key, probe, env, on) 목록 |
| `runtime.watch_apply(cwd, scope, name, key, code, now)` | 같은 곳 | probe 결과를 `on`대로 적용(주체 daemon) |
| `runtime.holders(name, session, cwds) -> list` | 같은 곳 | 드라이버가 `session`이고 컬렉션 `name`을 선언한 살아 있는 v2 런의 (cwd, scope) |
| `cflow2_triggers.perform(...)` | `daemon/cflow2_triggers.py` | trigger 실행(briefing, checks, push, enqueue-landing, landing-nudge), facts 측정, 부모 대상 찾기, v1 연결 |

## 5. 에이전트 인터페이스(MCP)

v1 툴과 이름이 겹치지 않도록 `flow_` 접두어를 쓴다.

| 툴 | 의미 |
|---|---|
| `flow_start` | v2 런 시작(`workflow`, `params`, `inputs`, `force`). 호출 세션의 slot에만 시작한다. 그 세션이 런의 드라이버가 된다 |
| `flow_status` | 활성 구성, 렌더된 현재 작업 프롬프트, 고를 수 있는 옵션, 시작 입력, 진행 중인 verify, 대기 항목 |
| `flow_report` | 작업 결과 보고(`node`, `outcome`, `value`, `text`). verify가 있으면 `verifying`으로 바로 돌아온다 |
| `flow_select` | `choose` 노드의 옵션 선택(`node`, `option`, `reason`). 자기 런의 `chooser: user` 선택은 사람의 것이고, 부모 세션은 자식 런을 `scope`로 지목해 그 선택을 대신 답한다(2.11의 「부모 세션으로의 위임」) |
| `flow_gates` | 이 세션의 살아 있거나 hold된 자식 세션 런이 사람에게 기다리는 것: 열린 `chooser: user` 선택(프롬프트·옵션·지금 가용한지), 열린 이동·보고 요청, 루프·방문 한도, 열린 ask(`resolution`·`delegate.allow`·그 상태에서 부모가 쓸 수 있는 호출을 담은 `how`). 부모만 답할 수 있는 항목과, 사람 몫이라 정보로만 싣는 ask를 함께 보여 준다 |
| `flow_move` | 자식 런의 열린 이동·보고 요청에 답함(`decision`: `approve`·`deny`, `reason`, `scope`, `cwd`). 부모 세션만 쓸 수 있고, 그 답은 `by: <부모 세션>`으로 저널에 남는다 |
| `flow_fork` | `group`에 멤버 추가(`group`, `with`) |
| `flow_call` | 활성 작업이 `calls`에 선언한 프로시저를 중첩 런으로 호출(`procedure`, `node`, `with`). 끝나면 같은 작업이 `call_result`와 함께 다시 활성이 된다(2.12) |
| `flow_delegate` | 위임 노드의 브리프 조회와 결과 제출(`delegation`, `outcome`, `value`, `receipt_path`, `scope`, `cwd`) |
| `flow_rule` | 규칙의 `text`·`why` 조회 |
| `flow_approve` | `self` 단계로 넘어간 자기 런의 ask에 답함(`node`, `option`, `decline`, `reason`). 다른 단계에서는 거절. 부모 세션은 자식 런을 `scope`로 지목해 그 런의 사람 ask에 답한다 — 허용 목록은 그대로 걸리고, 저널에 `channel: parent`로 남는다(claunch-rbn72, 2.11) |
| `flow_extend` | 자기 런의 `loop_limit`을 한 회차 연다(`node`, `reason`). 반복이 `self_answer`를 선언했고 그 명령이 exit 0일 때만 — 0이 아니면 상한은 그대로 서고 사람만 답한다(4.2). 남의 런은 열 수 없다 |
| `flow_answer` | 다른 세션의 런이 라우팅한 ask에 응답자로서 답함(`ask_id`, `decision`, `reason`). 응답자의 도구 목록에는 v1 `answer`도 함께 있으므로 계열은 id가 정한다: `ask2-…`는 이 도구가, `ask-…`는 v1 게이트가 받는다 — 어느 도구로 불러도 그 ask를 받은 세션만 답할 수 있다(claunch-c3vq4) |
| `flow_asks` | 이 세션의 답을 기다리는 ask 목록 |
| `flow_collection` | 컬렉션 조회와 연산(`action`: `list`, `push`, `set`, `remove`; `collection`, `key`, `item`, `fields`). 주체는 `driver`이고 `access`를 따른다(2.7) |
| `flow_landing_ack` | 착지 접수 응답 조회·일괄 갱신(`owner_run`, `updates`). 리더 드라이버 또는 사람만 쓰며 착지 판정·권한은 변경하지 않는다(2.8) |
| `flow_input` | 시작 뒤에 채우는 입력 쓰기(`name`, `value`). `set_by: [agent]`로 선언되고 비어 있는 입력만, 드라이버만(2.6). `set_by: [user]` 입력은 쓰지 못한다 |
| `flow_request_move` | `force_target` 노드로의 이동(`node`, `reason`) 또는 활성 작업의 결과 보고(`outcome`, `value`)를 사람에게 요청, 또는 철회(`cancel`). 아무것도 옮기지 않고, 답이 올 때까지 드라이버의 진행을 막는다(2.11) |
| `flow_nudge` | 자기 런(본 런 또는 `side`)이 사람을 기다릴 때(`chooser: user` 선택, 사람에게 넘어간 ask, 이동 요청, 루프·방문 한도, halt, v1 런의 waiting_selection·approval) 대시보드 알림 채널(코너 카드·알림 기록·벨 대기 수)에 올림(`message`). 사람을 기다리는 것이 없으면 거절하고, 런당 카드는 하나이며 기다리던 것이 풀리면 데몬이 스스로 정산한다(`daemon/flow_nudge.py`, claunch-g08xz). 아무것도 옮기지 않는다 |

`flow_start`가 실패하고(컴파일 오류, 입력 거절 등) 그 슬롯에 살아 있는 런이 없으면,
도구는 오류를 그대로 돌려주는 것과 함께 두 가지를 남긴다(claunch-jlr6m). (1) 슬롯
디렉터리의 `start-failure.json`(`cflow2/start_failure.py`): 실패한 워크플로, 오류
본문, 그 시점 슬롯의 런 id(`after_run`)를 담는다. 다음 시작이 성공해 슬롯의 런이
바뀌면 그 기록은 더 읽히지 않는다. (2) 대시보드의 오류 카드(`kind: start-failure`,
`daemon/flow_nudge.py`): 알림 카드·알림 기록과 세션 헤더의 빨간 `fatal` 배지로
보인다. 슬롯 위치가 바뀌거나(다음 시작 성공) 세션이 끝나면 데몬이 정산하고, 사람은
배지의 ×(`POST /api/flow-nudges/{id}/resolve`)로 직접 내릴 수 있다. 데몬의 v2
kill-on-end는 끝난 런의 id와 같은 `after_run` 기록이 있으면 세션을 종료하지 않고
보류하며, WAL에 보류 블록을, 세션에 error 알림을 남긴다.

상태를 돌려주는 `flow_*` 툴은 상태를 요약판으로 돌려준다(`mcp.brief`, claunch-ejvoy.1).
`runtime.status`는 바뀌지 않으므로 웹 UI·CLI·데몬은 전체 payload를 읽는다.

- `result`: 같은 `{outcome, value}` 레코드는 키 하나(라벨 키가 있으면 처음 기록된 라벨
  키, 없으면 처음 기록된 키)에만 싣고, 같은 레코드를 가진 다른 키는 `same`에 적는다. value의 필드 중 JSON 길이가 80자를 넘는 것은
  `<elided: N chars>`로 바꾸고 `result_elided`에 그 사실을 적는다. outcome이 `ok`가 아닌
  레코드(wait의 `timeout`과 그 `checks`, 실패의 `reason` 등)는 줄이지 않는다.
- `tasks[].rules`: 컴파일러가 `prompt` 끝 `── 규칙 ──` 절에 붙인 규칙 본문은 응답에서
  `prompt` 밖으로 옮겨 `rules[]`에 `text`와 `text_id`(`ir.text_id("rule", id, text)`)로
  싣는다(`reply_delta.split_rules`, claunch-trh9f.10). 그 자리에는
  `── 규칙: rules[] (<id 목록>) ... ──` 한 줄이 남는다. 한 응답 안에서 같은 본문이 두 번째로
  나오면 `text` 대신 `text_omitted: "above"`, 같은 세션에 이미 보낸 본문이면(delta와
  `first`·`full_every` 전체 응답) `text_omitted: true`이고 `reply.rule_text_omitted`가 그
  id를 적는다. `compaction`·`uncertain`·`requested`와 처음 받는 세션은 전문을 받는다. 본문은
  `flow_rule(name=<id>)`로 다시 읽는다. 절에 글자 그대로 있지 않은 본문(렌더링이 다르다)은
  `prompt`에 남고 `{id, in_prompt: true}`로 표시한다. `runtime.status`(웹·CLI·저널)는
  컴파일러의 `prompt`를 그대로 둔다.
- `data.inputs`: 최상위 `inputs`와 같으면 뺀다.
- `collections`(claunch-trh9f.11): status를 선언한 queue는 status가 `settled` 값인
  레코드를 `items`에서 빼고 `omitted`에 그 수(`settled`)와, `reply_delta.NAMES_MAX` 이하이면
  그 키(`keys`)를 적는다. `count`·`statuses`는 컬렉션 전체 값 그대로다. log는 `items`를
  비우고 `omitted.records`에 수를 적으며 `count`·`seq`·`cursor`·`fresh`는 그대로 둔다.
  무엇이든 뺐으면 `collections_omitted` 한 줄이 `flow_collection(action='list')`와
  `full=true`로 되찾는다고 적는다. `flow_collection`의 응답은 레코드를 빼지 않는다.
  판정에 쓰는 `settled` 목록은 `runtime.status`의 컬렉션 항목에 같은 이름의 키로 실린다
  (spec의 `status.settled`, 기존 키·값은 그대로).
- `choices`(claunch-trh9f.11): 같은 `node`의 choice가 여러 인스턴스로 열려 있고
  `instance`·`opened_at`·`prompt`·`text_id` 밖의 필드(options, chooser 등)가 같으면, 이
  응답에서 prompt를 싣는 첫 인스턴스만 전문으로 두고 나머지는 `instance`·`opened_at`·
  `text_id`와 `same_as`(그 첫 인스턴스), `prompt_diff`(첫 인스턴스 prompt에서 이 prompt로
  가는 unified diff 줄, 문맥 줄과 파일 머리 없음)로 싣는다(`reply_delta.fold_choices`).
  접기는 delta 처리(`shape`) 뒤에 하므로 `same_as`는 언제나 같은 응답 안에서 prompt를 싣는
  choice를 가리킨다. diff가 prompt보다 짧지 않으면 접지 않는다. 접었으면
  `choices_folded` 한 줄이 그 형식을 적는다. `full=true`는 접지 않는다.
  접은 choice의 `text_id`는 세션의 전송 기록(sent)에서 뺀다 — 드라이버가 받은 것은 diff이므로,
  MCP 프로세스 재시작 뒤의 전체 응답은 그 prompt를 `prompt_omitted`로 생략하지 않는다.
- 작업의 `prompt`·`done_when`·`returns`, `asks`는 줄이지 않는다.
- `flow_status(results=[키])`는 그 키의 레코드를 전문으로, `flow_status(full=true)`는
  전체 payload를 돌려준다.

### 5.1 MCP 응답 스키마 버전과 v3 계약 (claunch-kj99i.1)

`cflow2/reply_schema.py`가 응답 스키마 버전을 정한다. 버전은 도구 응답의 모양만
바꾸고 `runtime.status`·웹 UI·CLI·데몬의 payload는 바꾸지 않는다.

| 버전 | 의미 |
|---|---|
| `v1` | `runtime.status`의 전체 payload 그대로(봉투·`next`·요약 없음). 대시보드·CLI·데몬 소비자와 workflow 내부 `value`·`result`·`call_result`가 읽는 모양이다. |
| `v2` (기본값) | 지금까지의 에이전트 응답: 맨 앞 `next`, `mcp.brief` 요약, `text_id`·`recall`, `daemon.flow_reply_reduce`가 켜졌을 때의 delta·fold, `RECEIPT_TOOLS`의 receipt. |
| `v3` (선택) | 같은 현재 상태 데이터에 버전 봉투와 도구별 레지스트리 정책을 씌운 응답. `daemon.flow_reply_schema: v3`로 켠다. |

전환·폴백: `claunch daemon config flow_reply_schema v3`(또는 `v2`)로 바꾸며 모든
`flow_*` 호출이 설정을 LIVE로 읽는다. 키가 없거나 모르는 값이면 `v2`로 폴백한다.
기본값을 `v3`로 올리는 시점은 `flow_reply_reduce`의 기본값 전환과 함께 별도로 정한다.
v1로의 폴백은 설정에 없고 소비자가 `runtime.status`를 직접 읽는 것이다.

**v3 봉투.** v3 적용 도구의 응답은 `schema`(`"cflow2.mcp.v3"`), `run`, `scope`,
`status`, `next`를 항상 싣는다. 유휴 슬롯(`status: idle`)은 `run: null`이며 이
때만 `run`이 null이다. `next`는 discriminated union JSON Schema
(`reply_schema.NEXT_SCHEMA`, `do`: `report`·`select`·`person`·`wait`·`delegate`·
`done`·`start`)로 검증한다. `flow_report`/`flow_select`/`flow_call`의 응답 `next`와
`tasks[].returns`·`next.returns`는 YAML `returns` 단축 표기를 컴파일 단계의 같은
타입 표(`reply_schema.RETURN_TYPE_SCHEMA`)로 JSON Schema로 바꿔 싣는다. 엔진
검증(`runtime.validate_result`)도 같은 표를 쓰므로 결과 스키마와 엔진 검증이
같은 정의에서 나온다. 엔진이 선언 없이도 받는 `fail` outcome은 변환 스키마에도
항상 branch로 포함된다(선언이 없으면 value는 어떤 값이든 받는다). `flow_status`
의 `recall=[...]` 응답도 v3에서는 예외 없이 이 봉투 안에 `recall`·`of_run`을
담고 `as_of`를 싣는다(v2 recall 응답 모양은 유지).

**값 규약.** 값 기반 `null`/`[]` 후처리로 필드를 지우지 않는다. 선택 필드는
값이 없으면 키를 넣지 않고, 필수 배열은 비어 있으면 `[]`로 싣는다. `null`은
의미가 정의된 자리(유휴 슬롯의 `run`, 선택형 `returns` 필드 `str?` 등)에만 쓴다.
요약에서 빠지거나 잘린 목록은 구조화된 `truncated` 맵(예: `truncated.result.
{total, see}`, `truncated.tasks.{shown, total, see}`)으로 알린다.

**도구 레지스트리.** `reply_schema.TOOL_REGISTRY`는 정규 도구 이름 → `summary_schema`,
`default_sections`, `selectable_sections`, `receipt`, `inline_max`를 명시한 표다.
`mcp__claunch__call(tool=...)`과 `mcp__claunch__` 접두사는 내부 도구 이름으로
정규화한다. regex로 도구 이름을 판별하지 않는다. 미등록 도구(`flow_rule`,
`flow_asks` 등)는 `reply_schema.DEFAULT_POLICY`에 따라 v2 응답을 그대로 돌려준다.
`inline_max`는 응답 객체 저장소(5단계, 조건부)가 인라인으로 둘 크기 기준이다.
`flow_move`(부모가 자식 런의 move/report 요청에 답하는 쓰기 도구)도 v3에서는
등록되어 receipt로 응답하고 `full`/`sections`/`results` selector 인자를 받는다.

**기본 요약과 `sections`.** v3에서 읽기 도구(`flow_status`, `flow_start`,
`flow_fork`, `flow_input`, `flow_request_move`)의 기본 응답은 요약이다: 현재
행동에 필요한 현재 task의 prompt·returns·rules(또는 선택해야 할 choice의 prompt·
options), 열린 id(`open.tasks/choices/asks/waits/verifying/calls/delegations`),
waits·asks·loop/visit limit·verifying, 종료·오류 상태(outcome/value/note/reason/
halted)만 싣는다. `data`·`result`·`collections`·`inputs`·`context`·`active` 등 나머지
섹션은 뺀다. 내용이 있는데 빠진 섹션은 구조화된 `truncated.omitted_sections`에
이름이 오른다. `sections=[...]`는 현재 run 상태에서 요청한 섹션을 통째로 계산해
싣는다. `sections`를 지정하면 공통 메타(`schema`·`run`·`scope`·`status`·`next`·
`as_of`·`changed_since_reference`·`reference`)와 `open`은 함께 실리고 요청한
섹션만 추가되며, `tasks`는 자동으로 포함되지 않는다 — task 안내(`prompt`·
`returns`·`done_when`)가 필요하면 `sections`에 `"tasks"`를 넣어
`sections=["tasks","inputs"]`처럼 호출한다. 실측(s1463)에서 기본 `flow_status`
응답이 7,908 chars일 때 `sections=["inputs"]`는 `tasks`를 빼고 `inputs`(627 chars)
만 실어 3,184 chars로 줄었다. `results=[키]`는 그 result 레코드를 전문으로 싣고,
`full=true`는 모든 섹션을 봉투 안에 싣는다. 오래된 호출 시점 스냅샷은 저장하지
않는다 — `flow_*`에는 응답
객체 저장소가 없고, 모든 상세 조회는 그 순간의 현재 run 상태를 읽는다. 응답 객체
저장소(5단계)는 실측과 coordinator 승인 전까지 보류하고 `flow_*`에 적용하지 않는다.

**쓰기 receipt (2단계).** v3에서 `flow_report`·`flow_select`·`flow_call`의 기본
응답은 receipt다: 기록 결과(`recorded`: node/outcome/value 등), 열린 작업 id
(`open`), `next`, 그리고 있으면 `called`/`verifying`를 싣는다. `flow_approve`,
`flow_extend`, `flow_collection`(쓰기), `flow_delegate`(제출), `flow_move`(부모의 자식 move/report 요청 응답)도 receipt 규칙을
따르며 봉투로 감싼다. `sections=[...]`·`results=[...]`·`full=true`를 주면
receipt 대신 현재 상태를 돌려준다. workflow 내부의 `value`·`result`·`call_result`와
`_next` 계산은 전체 payload를 그대로 쓴다. v3는 `brief`·`shape`·`fold_*`·receipt를
다시 만들지 않고 그 위에 봉투와 레지스트리 정책만 더한다(축약 계층 단일화).

**현재 상태 표시(`as_of`·`changed_since_reference`).** v3의 모든 상태 응답은
`as_of`(`observed_at`, `state_revision`, `run_seq`)를 싣는다. `changed_since_reference`는
`"true"`/`"false"`/`"unknown"`이고 비교 대상은 `reference`(`"reference"`/
`"session_last"`/`"unavailable"`)에 적는다.
- 호출자가 `state_revision` 또는 `observed_at`을 주면 그 값과 비교한다(`reference`).
- 인자가 없으면 서버가 세션별로 기억한 「이 세션에 마지막으로 응답한 revision」과
  비교한다(`session_last`). 그 기록은 `reply_delta`의 세션별 전송 기록(`flow-text-ids.json`)
  옆 `flow-last-reply.json`에 둔다.
- 둘 다 없으면 `changed_since_reference: "unknown"`, `reference: "unavailable"`,
  「참조 시점과 달라졌을 수 있음」 안내(`reference_note`)를 싣는다. 비교 불가를
  같은 상태(`false`)로 적지 않는다.

**압축·재시작·`recall` 유지.** v3도 기존 `reply_delta`의 판정을 그대로 쓴다:
데몬이 압축을 감지하면(`compaction`) 다음 응답은 sent 기록을 비우고 prompt·rule
전문을 다시 싣고, 감지할 수 없으면(`uncertain`·데몬 무응답) 전문을 싣고,
재시작 뒤 첫 응답이나 `full_every` 전체 응답은 이미 보낸 prompt를 `prompt_omitted:
true`와 `reply.note`의 `recall` 안내와 함께 싣는다. `flow_status {recall: [<text_id>]}`는
현재 전문이나 `stale_id`를 답한다. `runtime.status` 직접 소비자는 이 모든 전환의
영향을 받지 않는다.

런 중단(abort), 보관(archive), 강제 이동(move), 사람의 강제 결과 보고는 MCP 툴이
없다. 사람이 CLI나 웹 UI로 한다(2.11). 드라이버는 이동과 결과 보고를 요청만 할 수
있다(`flow_request_move`). 이동·보고 요청에 답하는 길은 하나 열려 있다: 자식 런의
부모 세션이 `flow_move`로 답한다. 드라이버 자신은 자기 요청을 승인할 수 없다.

권한(`cflow2/mcp.py`, `runtime.may_drive`):

- 호출 세션은 MCP 서버 환경의 `CLAUNCH_SESSION`이다. 인자로 정하지 않는다.
- `scope`·`cwd`를 생략하면 호출 세션의 slot이다. 모든 툴은 대상 런의 드라이버만
  쓸 수 있다. 예외가 둘이다. 하나는 중첩 위임 런이다. 그 런은 해당 위임의 담당 세션(`subagent`면
  상위 런의 드라이버, `session`이면 배정된 자식 세션)이 `scope`(와 필요하면 `cwd`)를
  지정해 쓸 수 있다. 다른 하나는 사람의 gate다: `flow_status`(읽기),
  `flow_select`, `flow_move`는 드라이버의 부모 세션(`SessionDef.parent`)이 자식 런을
  `scope`(와 필요하면 `cwd`)로 지목해 쓸 수 있다(2.11의 「부모 세션으로의 위임」).
  판정은 `runtime.gate_authority`가 런 상태의 `driver_parent`와 호출 세션을 견주어
  하고, 드라이버 자신·형제·무관한 세션은 지금처럼 거절한다.
- `flow_start`는 다른 scope나 `cwd`를 받지 않는다. `force`는 기존 런의 드라이버만
  쓸 수 있고, 기존 런이 사람을 기다리는 동안(`chooser: user` 선택, 열린 ask, halt,
  `loop_limit`, `visit_limit`, `acceptance`) 거절된다. 열린 중첩 위임 런이 사람을
  기다리는 경우도 같다. 부모를 교체하면 그 중첩 런이 중단되기 때문이다. 이때 부모
  런의 상태는 `running`이고, `flow_status`의 `waiting_in_nested`가 중첩 런 안의 대기를
  보여 준다.
- 에이전트의 `force` 시작은 교체되는 런의 `invariants`·`acceptance` 형식 입력 항목을
  새 입력 앞에 합쳐 유지한다. 에이전트는 자기 run에 검사를 더할 수 있고, 사람이 준
  검사를 뺄 수는 없다. 사람의 CLI `start --force`는 주어진 입력만 쓴다.
- `flow_delegate` 제출: `subagent` 위임은 런의 드라이버만, `session` 위임은 배정된
  자식 세션(`assignee`, 없으면 `child`)만 제출한다. 데몬이 가져온 자식의 영수증
  파일은 데몬 내부 경로로만 들어온다. 중첩 위임 런으로
  실행되는 위임은 어느 경로로도 제출을 받지 않는다(데몬 내부 함수 포함). 결과는
  중첩 런이 끝날 때만 돌아온다. 브리프 조회는 드라이버와 담당 세션이 할 수
  있다.
- `receipt_path`는 실제 경로(심볼릭 링크 해석 후)가 런의 `receipts/` 또는 호출
  세션의 `CLAUNCH_SCRATCH` 아래일 때만 읽는다.

## 6. capability와 provider 기술

### 6.1 원자 capability 목록

위임 실행이 기대는 기능을 서로 겹치지 않는 원자 단위로 나눈다.

| id | 의미 | 사용하는 곳 |
|---|---|---|
| `subagent.spawn` | 드라이버 에이전트가 하네스 안에서 새 컨텍스트의 하위 에이전트를 띄울 수 있다 | `subagent` 실행 주체 |
| `subagent.parallel` | 하위 에이전트 여럿을 동시에 띄울 수 있다 | `concurrent`·`group` + `subagent` |
| `subagent.tools.restrict` | 하위 에이전트의 도구를 제한할 수 있다 | 읽기 전용 위임 |
| `subagent.worktree` | 하위 에이전트를 별도 git worktree에서 실행할 수 있다 | 쓰기 효과가 있는 병렬 위임 |
| `mcp.claunch` | 실행 주체 안에서 claunch MCP 툴을 부를 수 있다 | `flow_delegate`로 결과 제출 |
| `session.spawn` | claunch spawn으로 자식 세션을 만들 수 있다(데몬·정책 기능) | `session` 실행 주체 |

`headless.*` 일곱 개는 `headless` 실행 주체와 함께 제거했다(claunch-xjbrh). 설정에
남아 있는 `headless.*` 키는 경고 없이 무시한다(`caps.REMOVED_FAMILIES`).

### 6.2 기술 위치와 합성

capability는 세 층에서 기술하고 아래 순서로 합성한다. 뒤의 층이 앞의 층을
덮어쓴다.

1. 하네스 기본값: 패키지 `harnesses.yaml`의 `capabilities:` (하네스의 CLI가
   제공하는 기능). 사용자 `harnesses:` 블록도 같은 키를 쓸 수 있다.
2. provider: `~/.claude-launcher/.claunch.yaml`의 `providers.<이름>.capabilities:` (모든 하네스에
   적용) 와 `providers.<이름>.harness_options.<하네스>.capabilities:`
   (그 하네스에만 적용).
3. profile: `profiles.<이름>.capabilities:` 와
   `profiles.<이름>.harness_options.<하네스>.capabilities:`.

```yaml
providers:
  ds4-provider-official:
    capabilities:
      mcp.claunch: false                # 이 백엔드에서는 claunch MCP를 쓰지 않음
    harness_options:
      claude:
        capabilities:
          subagent.parallel: false
```

값은 `true`, `false`, 또는 매핑 `{enabled: bool, args: [...]}`이다. 남은
capability는 모두 하네스·데몬의 기능이라 `args`를 읽지 않는다(하네스 명령에 인자를
붙이던 것은 제거된 `headless.*`뿐이었다). `true`만 적은 층은 아래 층의 `args`를
그대로 보존한다.

기술되지 않은 capability는 `false`로 본다.

### 6.3 패키지 기본값

`--help` 출력으로 확인한 것만 기본값을 `true`로 둔다(2026-10-06, 이 머신).

| capability | claude | codex | pi | devin | kimi, agent |
|---|---|---|---|---|---|
| `subagent.spawn` | true (Agent 도구) | false | false | false | false |
| `subagent.parallel` | true | false | false | false | false |
| `subagent.tools.restrict` | true | false | false | false | false |
| `subagent.worktree` | true (`isolation: worktree`) | false | false | false | false |
| `mcp.claunch` | true | true | false | false | false |
| `session.spawn` | 데몬 정책(`spawn.*`)으로 결정 | 같음 | 같음 | 같음 | 같음 |

- 값과 인자는 `src/claude_launcher/harnesses.yaml`의 `capabilities:` 블록이 정본이다.

`claunch cflow2 caps [--profile P]`가 합성 결과와 각 값의 출처 층을 보여 준다.

### 6.4 fallback 경로

모든 분기는 실행 시점에 `fallback` 저널 이벤트(원인 capability, 선택된 경로)를
남긴다. 정적으로 결정 가능한 것은 `cflow2 validate --profile P`가 미리 보여 준다.

**실행 주체 선택.** 노드의 `executor` 목록을 앞에서부터 보고, 아래 조건을
만족하는 첫 항목을 쓴다. 하나도 만족하지 않으면 `inline`이다. `inline`은 어떤
capability에도 기대지 않으므로 마지막 경로는 항상 존재한다.

위임 서브트리가 평탄하지 않으면(task·seq 이외의 제어 구조를 포함) 플래너
(`caps.plan_node(node, caps, flat=False)`)는 `mcp.claunch`가 꺼져 있으면
`subagent`·`session`을 건너뛴다. 건너뛴 사유는
`subtree not flat`으로 `fallback` 이벤트에 남는다.

`executor` 목록에 `headless`가 있으면 컴파일러가 경고를 남기고 그 항목을 뺀다.
제거 전에 시작된 런의 위임 기록이 `headless`로 남아 있으면 clock이 노드의 다음
실행 주체로 넘기고 `fallback`(`headless -> <다음>`)을 남긴다.

| 실행 주체 | 필요 조건 | 조건이 깨졌을 때 |
|---|---|---|
| `session` | `session.spawn` (데몬이 정책으로 판정) | 목록의 다음 항목 |
| `fork` | `session.spawn`, `mcp.claunch`. 데몬 시점 판정: 드라이버가 살아 있고, quick-fork가 아니며, auto-compact까지 남은 토큰이 `cflow2_fork_min_context`(기본 100000) 이상 | 목록의 다음 항목. clock이 드라이버에게 알린다 |
| `subagent` | `subagent.spawn` | 목록의 다음 항목 |
| `inline` | 없음 | — |
| `engine` | 없음 — 엔진이 그 자리에서 실행한다(아래) | — |

**`engine` 실행 주체** (claunch-vrlus.1). `executor: [engine]`인 태스크는
`do:` 스텝(enter)을 엔진이 실행한 뒤 **에이전트 보고 없이** `ok`로 끝난다.
`tasks`에 서지 않으므로 드라이버의 턴을 쓰지 않고, 위임도 하지 않는다
(`ir.delegated()`가 `inline`과 `engine`을 같은 자리로 본다). 위임하지 않으므로
`ask`·`verify`·`session_workflow`·`routing_slot`의 대상이 아니다.
`run`을 쓰려면 노드가 `process.run` effect를 선언해야 하는 규칙은 그대로다.

```yaml
pending-verdict:
  executor: [engine]
  effects: [process.run, state.write]
  do:
    - run: {cmd: ["'uv'", "'run'", "'--no-sync'", "'python'", "'tools/pending_verdict.py'",
                  "'--branch'", "$params.branch", …],
            into: verdict, parse: json, allow_exit: [0]}
      at: enter
    # 판정과 무관하게 초록을 세우면 붉은 항목이 착지한다 — 초록일 때만 옮긴다.
    - set: {in: pending_tests, key: "$params.branch", fields: {status: "'green'"}}
      when: '$data.verdict.value.verdict == "green"'
      at: enter
```

`run`이 `into`에 남기는 레코드는 `{code, stdout, stderr, value}`이고, `parse: json`이
푼 값은 그 `.value` 아래에 있다. 그래서 위 가드는 `.verdict`가 아니라
`.value.verdict`를 읽는다 — `.verdict`를 읽는 가드는 늘 거짓이라 판정을 읽었는데도
행을 옮기지 못한다(`runtime._run_effect`가 레코드를 그대로 `into`에 쓴다).

`set`이 `when:` 아래에 있는 것이 요점이다. 판정을 읽지 않고 초록을 세우는 예제는
붉은 항목을 착지시키는 정의를 그대로 가르친다 — 실제 배선
(`improv-worker-v2.yaml`의 `pending-verdict-one`)도 `green`일 때만 옮기고, 그 밖의
판정(red·skip·stale·unknown)은 손대지 않고 에이전트 태스크로 넘긴다
(claunch-vrlus.2).

이 어휘가 서기 전에는 「초록 판정을 엔진이 내리고 대기 항목을 옮긴다」를 정의에
쓸 수 없었다 — `run`은 태스크에만 설 수 있고 태스크는 보고로 끝나기 때문이다
(`tests/test_cflow2_improv_worker.py`의
`test_an_engine_task_runs_its_steps_and_finishes_without_a_report`와
`test_a_task_node_with_do_run_still_waits_for_the_agent`가 두 성질을 각각 잰다).

**엔진 태스크의 결과 값(`value:`, claunch-u7zh7).** `executor: [engine]`인 태스크는
`value:` 맵으로 결과 값을 만든다. 값은 `with:`와 같은 식 맵(`{필드: "EXPR"}`,
`{필드: {expr: "EXPR"}}`, `{필드: {lit: V}}` 꼴)이고,
enter 스텝이 끝난 뒤(`do: run`·`do: set`이 남긴 `data`를 읽을 수 있는 시점) 평가해
`returns`의 `ok` 스키마로 검사한 다음 `ok` 결과의 `value`로 기록한다. 그래서
하류의 `result['<노드>'].value.*`와 `bind:`가 에이전트 태스크의 보고와 같은 모양으로
동작한다. `value:`를 생략하면 결과 값은 종전처럼 `null`이다. `executor`에 `engine`이
없는 태스크에 `value:`를 쓰면 컴파일 오류다(에이전트 태스크의 값은 보고가 정한다).
평가 오류나 `returns` 검사 실패는 노드를 `fail`로 끝낸다(`{"reason": ...}`).

```yaml
branch-setup:
  executor: [engine]
  returns: {ok: {branch: str, base: str, base_hash: str, worktree: "str?", shared: bool,
                 mode: "str?", covers: "list?"}}
  value:
    branch: "$data.branch_setup_path.branch"
    base: "$data.branch_setup_path.base"
    base_hash: "$data.branch_setup_path.base_hash"
    worktree: "$data.branch_setup_path.worktree"
    shared: "$data.branch_setup_path.shared"
    mode: "$data.branch_setup_path.mode"
    covers: "$result['branch-plan'].value.covers"
```

`value:`의 식은 기존 식 문법(2.4)을 그대로 쓴다. 식 문법에 조건 선택이 없으므로
두 출처 가운데 하나를 고르는 값은 미리 정해진 정본 하나를 식으로 읽는다
(`branch-setup`의 `covers`가 그 예다 — `branch-plan`의 목록이 정본이고, 없으면
`null`로 평가되어 `"list?"` 필드에 통과한다).

**반환값 수집.**

| 조건 | 경로 |
|---|---|
| subagent + `mcp.claunch` | 하위 에이전트가 `flow_delegate`로 직접 제출. 엔진이 스키마 검증 |
| subagent, `mcp.claunch` 없음 | 하위 에이전트가 영수증 파일(`receipts/<id>.json`)을 쓰고, 드라이버가 `flow_delegate`로 그 경로를 제출. 엔진이 파일을 읽어 검증 |
| session | 자식 세션이 `flow_delegate`로 제출(자식이 claunch 세션이므로 MCP가 있다). 없으면 영수증 파일 |
| fork | 복사본이 `flow_delegate`로 제출하거나 중첩 런을 끝낸다. 영수증 파일 경로는 없다 |

**효과 제한(`effects`가 쓰기를 포함하지 않는 위임, 즉 읽기 전용).**

| 실행 주체 | 1순위 | 2순위 | 3순위 |
|---|---|---|---|
| subagent | `subagent.tools.restrict` | `subagent.worktree` | 브리프에 읽기 전용 규칙을 적고, 끝난 뒤 `git status --porcelain`이 위임 전과 같은지 검사. 다르면 `monitor_violation` |
| session | 자식 세션의 worktree | — | — |
| fork | 브리프에만 적는다(복사본은 드라이버의 체크아웃에 선다) | — | — |

**쓰기 효과가 있는 병렬 위임.**

| 조건 | 경로 |
|---|---|
| 분기들의 `paths`가 서로 겹치지 않음(정적 검사) | 그대로 병렬 |
| 겹치거나 `paths` 미선언, 실행 주체가 worktree 격리 가능(subagent: `subagent.worktree`, session: 항상) | 분기마다 worktree에서 실행하고 결과 브랜치를 순서대로 머지 |
| 격리 불가 | 직렬 실행(`settle` 의미는 유지) |
| fork | 격리하지 않고 병렬(`parallel-shared-checkout`). 경로 분리는 워크플로가 멤버마다 소유 경로를 주는 것으로만 선다 |

**병렬 실행 수.**

| 조건 | 경로 |
|---|---|
| session | 데몬이 분기마다 자식 세션을 띄운다 |
| fork | 데몬이 멤버마다 드라이버의 quick-fork를 띄운다 |
| subagent + `subagent.parallel` | 드라이버에게 한 번에 여러 개를 띄우라고 지시 |
| subagent, 병렬 없음 | 직렬. `race`는 선언 순서대로 실행해 첫 성공에서 멈춘다 |

**예산.**

| 조건 | 경로 |
|---|---|
| `budget.seconds` | 모든 실행 주체에서 데몬이 벽시계 시간으로 강제한다(드라이버에게 중단 통지 후 `timeout` 결과) |
| `budget.usd` | 비용 상한을 강제하는 실행 주체가 없다. 강제하지 않고 `fallback` 이벤트에 「비용 상한 미강제」를 남긴다. 노드에 `strict_budget: true`가 있으면 그 실행 주체를 건너뛴다 |

**재시도 이어하기.**

| 조건 | 경로 |
|---|---|
| 모든 경우 | 새 실행에 이전 결과의 요약(`carry`)만 실어 보낸다. `carry: resume`은 끝난 실행을 재개할 수단이 없어 요약으로 내려가고 `fallback`을 남긴다 |

**`fork` 실행 주체** (claunch-dm09i.1). `group`의 `member_executor: [fork,
inline]`처럼 쓴다. `flow_fork`가 멤버를 세우면 멤버의 scope 노드가 위임
지점이 되고, 평탄하지 않은 프로시저는 중첩 런(`<scope>~<위임 id>`)이 된다.
clock은 위임을 집기 전에 드라이버를 판정한다(`cflow2_exec.fork_refusal`):

- 드라이버가 quick-fork면 거절한다 — fork는 다시 fork하지 않는다.
- `context_left`(`daemon/ctxsize.py`의 최신 요청 크기를 auto-compact 임계값,
  없으면 모델 context window에서 뺀 값)가 `cflow2_fork_min_context`보다 작거나
  읽을 수 없으면 거절한다. 복사본은 드라이버의 대화 전체로 시작하므로 같은
  자리에서 곧 compact된다.

거절하면 `delegate_reroute`로 다음 실행 주체로 옮기고(`inline`이면 멤버의
task가 드라이버의 `flow_status`에 나타난다) 드라이버 터미널에 fallback 블록을
보낸다. 통과하면 `POST /api/sessions/<driver>/quick-fork`로 복사본을 만든다.
본문은 `executors.fork_task`(위임 표지 줄 포함)와 `self_merge_allowed: true`다.
복사본은 위임의 assignee로 기록되어 그 중첩 런을 몬다. 결과가 들어가면 MCP
`handoff`로 드라이버에게 요약을 넘기고 스스로 끝난다. 결과 없이 끝나면 위임은
`failed`다. group은 `do`와 모든 멤버가 끝난 뒤에 합류한다.

### 6.5 데몬 실행기의 수명

데몬의 cflow2 clock(`daemon/cflow2_clock.py`)과 실행기(`daemon/cflow2_exec.py`)가
지키는 규칙이다.

**소유 daemon** (claunch-7iub9). clock은 자기 세션들이 서 있는 디렉터리의 slot을
전부 읽지만, 다루는 것은 slot이 이 daemon을 가리키고(`s15@main`의 `@main`,
4.1.1) 드라이버 세션(`store.session_of(scope)` — side·중첩 slot은 메인 slot의
세션)이 이 daemon의 세션이며 끝나지 않은 경우뿐이다(`Cflow2Clock.owns`). 끝나지 않았다는 것은 live이거나, exited여도 hold·pause
상태라는 뜻이다. 이 판정은 wait·monitor·dispatch·budget·ask·trigger·restart·
round·wake-up·watch 전부의 앞에 있고, 디스패치 훅이 더한 디렉터리(`extra_cwds`)에도
같이 적용된다.

| slot의 드라이버 | 처리 |
|---|---|
| 이 daemon의 live 세션 | 틱한다 |
| 이 daemon의 세션이고 exited이지만 hold 또는 pause | 틱한다(돌아올 세션이고, hold된 드라이버는 통지로 깨운다) |
| 이 daemon의 세션이고 exited(hold·pause 아님) | 틱하지 않는다 |
| 이 daemon에 없는 이름, 또는 `default` | 틱하지 않는다 |
| 다른 daemon의 slot(`s15@kimyori`) — 이 daemon에 같은 이름의 live·hold·pause 세션이 있어도 | 틱하지 않는다 |
| 옮기기 전 slot(daemon 없음) | 이름만으로 판정한다(구분자 전과 같다) |

드라이버가 끝난 런에는 주인이 없다. clock의 동작은 전부 드라이버에게 알리거나
드라이버를 대신해 하는 일(restart는 그 세션의 `CLAUNCH_SESSION`으로 나간다)인데,
끝난 세션은 둘 다 받지 못한다. 또 세션 이름은 daemon마다 따로 매겨지므로, 같은
이름의 exited 기록은 오래전 다른 세션의 것일 수 있다(실례: 이름 있는 인스턴스에
10-01의 옛 `s15` 기록이 있었고, 기본 daemon의 `s15`가 런을 몰고 있었다). 이런 런은
드라이버 자신의 호출(`flow_status`가 wait를 확인한다)로 진행되고, 같은 daemon에서
드라이버가 다시 살아나면 다음 패스부터 다시 틱한다. exited 세션의 side 런 중단은
이 판정과 별개로 그 daemon의 종료 훅(`end_sides`)에서 온다.
이 규칙 전에는 두 daemon(이름 있는 인스턴스와 기본)이 같은 디렉터리에 세션을 두면
둘 다 같은 런을 틱했고, 남의 런의 restart를 자기 `CLAUNCH_DAEMON`으로 실행했다
(2026-10-13 gds6: 기본 daemon의 `s15` 런 restart를 kimyori daemon이 실행해 dev
서버와 그 서버가 띄운 세션들이 kimyori에 섰다). 같은 이름 충돌 자체는 slot 이름의
daemon 구분자(4.1.1, claunch-9jmdz)가 없앤다.

**엔진 동작의 환경.** restart 명령(`RestartClock._execute`)과 wait·monitor·watch
probe(`run_probe`)는 daemon의 환경을 그대로 물려받지 않는다
(`instance_manifest.engine_env`): daemon의 정체 변수(`CLAUNCH_DAEMON`,
`CLAUNCH_DAEMON_PORT`, `CLAUNCH_INSTANCE_APPLIED`, `CLAUNCH_INSTANCE_PREV`,
`CLAUNCH_INSTANCE_BASE` — `instance_manifest.IDENTITY_ENV`)를 빼고, 매니페스트가
바꾼 변수(launcher home, config, port)는 `CLAUNCH_INSTANCE_PREV`의 이전 값으로
되돌린다. 그다음 드라이버 세션의 인스턴스를 명시적으로 준다 — 이름 있는 인스턴스면
`CLAUNCH_DAEMON=<이름>`, 기본이면 없음. 소유 규칙 덕분에 실행하는 daemon의 인스턴스가
곧 드라이버의 인스턴스다. 명령 안의 `claunch`는 세션 터미널에서와 같이 그
인스턴스의 매니페스트를 스스로 적용하고(`cli.main`), daemon의 포트는 보지 않는다.

**session 자식.**

- spawn 호출 전에 위임을 `running` + `runner.phase: spawning`으로 저장한다. 오프닝
  태스크 끝줄에 표식 `[cflow2-delegation <scope>/<run_id>/<did>]`을 넣는다.
- 자식 이름을 받으면 `child`와 `assignee`(제출할 수 있는 세션)를 기록한다.
- spawn 호출이 실패(타임아웃 포함)하면 먼저 부모의 자식 목록에서 표식을 가진
  세션을 찾는다. 있으면 그 자식을 채택하고, 없으면 다음 실행 주체로 넘긴다. 넘긴
  뒤 `LOST_WATCH`(900초) 동안 표식을 가진 자식이 나타나면 부모-자식 kill 경로
  (`POST /api/sessions/<parent>/children/<child>/kill`)로 종료하고 `orphan_child`
  이벤트를 남긴다. 같은 브리프로 두 곳에서 작업이 진행되는 것을 막는 쪽을 택했다.
- `session`·`fork` 위임이 `cancelled`가 되면(인스턴스 drop, 형제 실패, 런 abort)
  clock은 기록된 `child`가 살아 있을 때 같은 kill 경로로 한 번 종료하고
  `cancelled_child` 이벤트(`outcome`: `killed` 또는 `kill failed: ...`)를 남긴다.
  kill 전에 위임에 `child_ended`·`child_end`를 기록하므로(`runtime.delegate_child_ended`,
  런 상태와 무관한 compare-and-set) 실패한 kill은 반복하지 않는다. 이미 종료된
  자식은 kill하지 않고 `child_end: already exited`만 기록한다. fork 자식은 드라이버와
  같은 체크아웃을 쓰므로 취소 뒤 편집을 막기 위한 조치다(claunch-dm09i.4).
- 부팅 시 자식 기록이 없는 `running` 위임: 표식을 가진 자식이 있으면 채택하고,
  없으면 `queued`로 한 번 되돌린다(`respawns`). 두 번째에는 다음 실행 주체로 넘긴다.
- 영수증 파일(`receipts/<did>.child.json`): MCP 없이 실행되는 평탄한 `session`
  위임에만 쓴다. spawn 직전에 위임마다 키를 만들어 자식의 오프닝 태스크에만 적고,
  위임 기록에는 그 SHA-256 해시(`runner.receipt_key`)만 남긴다. 영수증은 `key`
  필드가 그 해시와 맞을 때만 제출된다. 키가 없거나 다른 파일, 그리고 키를 받지 않는
  위임(중첩 런, MCP로 제출하는 자식)의 파일은 읽지 않고 `<did>.refused.<ms>.json`으로
  옮긴 뒤 `receipt_refused` 이벤트와 자식 통지를 남긴다. 부모 드라이버도
  `receipts/`에 쓸 수 있으므로 이 키가 자식의 결과임을 구분한다. 부모가 자식의
  오프닝 태스크 원문을 읽을 수 있는 경로가 남아 있으면 이 구분은 성립하지 않는다.
  자식은 `.tmp`에 쓴 뒤 이름을 바꾼다.
  clock은 `outcome`을 가진 완전한 JSON일 때, 또는 `RECEIPT_SETTLE`(30초) 동안
  바뀌지 않았을 때만 읽는다. 읽기 전에 다른 이름으로 옮기고, 옮기기에 실패하면
  제출하지 않고 다음 tick에 다시 본다.

**heartbeat.** 한 패스가 probe(최대 60초)나 spawn 호출(최대 120초)에서 오래
멈춰도 `HEARTBEAT_STALE`(90초)를 넘기지 않도록, 패스 중에도 20초마다 다시 쓴다.
쓰는 주체는 전용 스레드 `cflow2-heartbeat`다. 패스가 도는 background 풀은 쓰지
않는다(claunch-2ybw3.14). 쓰기는 마지막 패스가 최근에 시작했거나 진척이 있을
때만 한다. 다음 셋 중 하나이면 정지(stall)로 보고 쓰기를 멈춰 다른 프로세스가
fallback하게 한다(`Cflow2Clock.stalled`).

| 상태 | 정지 조건 |
|---|---|
| 패스 실행 중 | `PROGRESS_MAX`(600초) 동안 진척 없음 |
| 패스를 풀에 제출했으나 시작 전 | 제출 후 `SCHEDULE_MAX`(60초) 경과. 풀의 스레드가 모두 다른 일에 잡혀 있는 경우다 |
| 패스 사이 | 마지막 진척 후 `PROGRESS_MAX` 동안 다음 패스가 시작되지 않음(트리거·재기동 처리에서 루프가 막힌 경우) |

첫 패스 전에는 판정하지 않는다. 정지가 시작되면 heartbeat 스레드가 데몬 로그에
`cflow2 clock stalled: <이유>` WARNING을 정지 한 번에 한 줄 남기고, 같은 로그에
모든 스레드의 스택(`sys._current_frames`)을 붙인다. 정지가 풀리면
`cflow2 clock resumed`를 남긴다. 데몬은 free-threaded Python이라 py-spy로 스택을
읽을 수 없으므로 이 로그가 프로세스 안의 근거다.

데몬은 기동 시 `faulthandler`를 SIGUSR1에 등록한다(SIGUSR1이 없는 Windows는 제외).
`kill -USR1 <데몬 pid>`를 보내면 모든 스레드의 스택이 `<데몬 디렉터리>/stacks.log`에
덧붙는다. 등록 경로는 기동 로그의 `SIGUSR1 writes every thread's stack to ...` 줄에
있다.

시계 상태는 `/api/health`와 `/api/cflow2/run`의 `cflow2_clock` 필드로도
나간다(`Cflow2Clock.state`, claunch-2ybw3.14 (4)). 웹 UI의 v2 런 화면은 `state`가
`stalled`일 때 머리에 경고 줄을 보인다(`cflowClockNote`). health는 인증 없이
읽히므로 상태와 시각만 싣고 스택·경로는 싣지 않는다.

| 필드 | 값 |
|---|---|
| `state` | `ok` / `stalled` / `idle`(첫 패스 전). 시계를 돌리지 않는 데몬은 필드 전체가 `null` |
| `kind` | 정지일 때 위 표의 행: `no-progress`(패스 실행 중) / `not-scheduled`(제출 후 시작 전) / `no-pass`(패스 사이). 그 밖에는 `null` |
| `since` | 정지일 때 시계가 마지막으로 일한 시각(epoch 초): 마지막 진척, 또는 제출 시각. 한 번의 정지 동안 값이 바뀌지 않으므로 화면이 폴링마다 다시 그려지지 않는다 |

**rounds·restarts·wake-up** (claunch-yq80p.6).

| 상황 | 처리 |
|---|---|
| 끝난 런에 `next_round.auto` | `runtime.start_next_round`로 다음 회차 시작, 드라이버에 「next round started」 블록(2.1 「recur」) |
| 활성 작업에 `restart` | `runtime.claim_restarts`(boot id)로 가져가고 「restart」 블록. 패스 뒤 별도 작업에서 실행, `runtime.complete_restart`로 기록하고 「restart result」 블록(2.2 「restart」). 스레드에서 실행하므로 다음 패스는 기다리지 않는다 |
| 패스의 시간 틱이 런을 옮김(`wait_tick`의 `ticked` > 0) | 런이 이제 드라이버의 작업이나 에이전트 선택(보류 아님)을 기다리면 드라이버에 「the run moved」 블록. wait 통과·시간 초과, 선택 창 확정이 여기에 든다 |
| 시계 밖 호출의 시간 틱이 런을 옮김(run state `unseen_moves`) | 드라이버가 아닌 호출(다른 세션의 CLI `cflow2 status`, 부모의 `flow_*`, 데몬의 웹 API·`asks.tick`)이 기한이 지난 이동을 적용하면 런타임이 `unseen_moves`에 기록한다. 다음 패스의 `tick_slot`이 `take_unseen_moves`로 꺼내 `ticked`에 합치므로 블록은 위 행과 같이 한 번 간다. 호출 주체는 `runtime.acting_as`로 판정한다: MCP 서버와 CLI는 `CLAUNCH_SESSION`을 세우고 데몬은 세우지 않는다. 드라이버 자신의 호출과 끝난 런은 기록을 지운다. 패스 안의 `asks.tick`이 옮긴 것은 다음 패스(폴링 1회 뒤)에 알린다(claunch-2ybw3.15) |

블록은 런의 드라이버 세션(없으면 scope 이름의 세션)에 `queue_delivery`로 보낸다.

**probe.** wait·monitor probe는 적힌 명령 그대로 자기 프로세스 그룹에서 실행하고,
타임아웃이면 그룹 전체를 죽인다(종료 코드 124). 런의 값은 명령 문자열에 넣지 않고
환경 변수로만 전달한다(`CFLOW_IN_<NAME>`/`CFLOW_DATA_<NAME>`, 런타임이 정함).
종료 코드의 뜻(0 성립, 1 아직, 그 밖 판정 불가)과 판정 불가 횟수 세기는 런타임이
정한다.

## 7. 위임 실행

- 위임 지점은 `executor`가 붙은 노드다. 그 하위 트리 전체가 실행 주체 하나에서
  진행된다.
- 브리프: 노드의 렌더된 프롬프트 + 명시적으로 넘긴 값(`with`) + 반환 형식 +
  적용 규칙. 메인 런의 대화 맥락은 넘기지 않는다.
- 결과: `returns` 스키마의 값 + 영수증 경로. 메인 드라이버에게는 이 둘만 보인다.
- 엔진은 `spec.ensures`를 영수증에 대해 평가한다(8절).
- 하위 트리의 모양에 따라 실행 방식이 둘로 나뉜다(`ir.subtree_is_flat`).

  | 하위 트리 | 실행 방식 | 실행 주체 |
  |---|---|---|
  | 평탄함(task·seq만, 루트 아래에 `on`·`bind`·`ensures` 없음) | 브리프 하나, 결과 제출 하나. `ok` 결과는 하위 작업의 verify가 통과해야 받아들인다(2.2) | `session`, `subagent` |
  | 그 밖(loop, cond, choose(agent), concurrent, try, on, ensures 등) | 중첩 위임 런 | `session`, `subagent`(`mcp.claunch`가 있을 때) |
  | `chooser: user` 선택이나 `ask`가 있음 | 위임하지 않음. 그 자리에서 실행하고 `fallback`을 남긴다(정적 검사 오류이기도 하다) | `inline` |

- 중첩 위임 런: 엔진이 같은 디렉터리에 scope `<scope>~<위임 id>`로 새 런을 시작한다.
  차트는 위임 노드의 하위 트리다(루트의 `executor`·`on`·`bind`·루트 대상 `ensures`는
  상위 런이 적용하므로 빠진다. 모니터는 상위 런만 돈다). 규칙, 하위 트리 대상
  `ensures`, `max_visits`, 위임 지점의 params, 상위 런 `data`의 사본을 가져간다.
  담당 세션이 그 scope를 지정해 `flow_status`·`flow_report`·`flow_select` 등으로
  진행한다(브리프의 `nested`와 `submit` 안내). 작업 보고는 각자 verify를 거친다.
  중첩 런이 끝나면 루트의 결과·값이 위임 결과가 되고 `returns`로 검증된다(중첩 런은
  다시 실행할 수 없으므로 잘못된 결과는 바로 노드 `fail`). 중첩 런이 abort되면 위임은
  `fail`로 끝난다. 상위 런에서 위임이 취소되면(취소 경로 4.2) 중첩 런도 abort된다.
  결과 전달은 중첩 런을 끝낸 호출이 잠금을 놓은 뒤 하고, 놓친 경우 상위 런의
  `flow_status`가 다시 전달한다.
- `subagent`: 드라이버가 `flow_status`에서 브리프를 받아 하네스의 하위 에이전트
  기능으로 실행하고 결과를 `flow_delegate`로 제출한다(중첩 런이면 하위 에이전트가
  그 런을 진행한다).
- `session`: 데몬이 자식 세션을 spawn하고 브리프를 오프닝 태스크로 준다. 자식
  세션은 상위 런의 `scope`·`cwd`를 지정해 `flow_delegate`로 제출하거나(평탄),
  중첩 런을 진행한다. 다른 실행 주체로 재배정되면 `assignee`가 지워져 이전 자식의
  제출은 거절된다. 자식의 `$CLAUNCH_SESSION`은 상위 런의 scope와 다르므로, 런의
  기록(저널, 커밋, 회차 보고서)을 읽거나 쓰는 명령은 그 scope를 명시해야 한다
  (`-t`/`--session <scope>`). 오프닝 태스크(`executors.session_task`)가 이것을
  안내한다.
- `session` 자식의 수명: 작업의 `session_workflow`가 비어 있으면 자식은 런 없이
  (`workflow: "-"`) 뜬다. 데몬의 v2 kill-on-end는 세션의 main 런이 `done`일 때만
  그 세션을 종료하므로, 런이 없는 자식은 제출 뒤에도 누가 kill할 때까지 남는다
  (claunch-pbh7k). `session_workflow: <v2 워크플로>`를 주면 데몬이 자식을 그
  워크플로의 런으로 띄운다(`cflow2_exec.spawn_body`의 `workflow`·
  `workflow_version: 2`). 그 워크플로가 시작 입력 `delegation`·`delegation_scope`·
  `delegation_cwd`를 선언하면 위임 id, 위임한 런의 scope, 런 디렉터리가 채워진다
  (선언한 것만 보낸다 — 선언하지 않은 입력은 시작이 거절한다). 이름이 해석되지
  않거나 컴파일되지 않으면 spawn이 실패하고 위임은 다음 실행 주체로 넘어간다.
  작업의 `session_inputs: {<입력>: <값>}`은 그 런의 시작 입력을 더 준다
  (claunch-yunqs). 값은 `with:`와 같이 쓴다: `$`가 든 문자열은 식이고 자식을 띄우는
  순간 위임된 작업의 자리에서 평가된다(`params`, `data`, `result` 등). 그 밖은
  리터럴이고 `{lit: V}`/`{expr: E}`로 명시할 수 있다. `session_workflow` 없이 쓰거나
  위의 세 이름을 쓰면 컴파일 오류다. 이름이 그 워크플로의 `inputs`에 없거나 값이
  평가되지 않으면 자식을 띄우지 않고 위임을 다음 실행 주체로 넘긴다(routing slot이
  해석되지 않을 때와 같다) — 선언된 세 입력과 달리 조용히 빼지 않는다. 값의 type은
  그 런의 시작 검사가 본다.
- `session` 자식의 부모는 위임한 런 슬롯의 세션이다(`store.session_of`): side 런
  (`s15@main+sync`)과 호출된 procedure의 런(`s15@main~c2`)에서도 `s15`다
  (claunch-yunqs). 정적 `call:`로 합친 procedure 파일의 작업이 그 파일의
  `routing_slots`를 가리키면 slot id는 include와 같이 `<그 파일의 name>/<slot>`이다.
  패키지의 `oneshot-job-v2`가 이 용도의 워크플로다: job 하나(브리프 수행과 제출)
  뒤에 에이전트의 `finish` 선택이 있고, `done`을 고르면 런이 끝나 데몬이 종결
  기록을 남기고 세션을 종료한다.

## 8. 명세(spec)

```yaml
spec:
  invariants:
    no-master-merge: {never_effect: git.merge, target: master}
  paths:
    settle-before-end: {to: end, must_pass: [settle]}
  ensures:
    land.landed: "$result.land.value.merge != null"
  monitors:
    master-unmoved:
      always: "$probe.master_tip == $data.master_at_start"
      probe: {master_tip: "git rev-parse master"}
      every: 300
      on_violation: halt
    landing-answered:
      when: {left: integration-request}
      within: 15000
      expect: {entered: [landed, wrapup]}
```

| 종류 | 검사 시점 | 방법 |
|---|---|---|
| `invariants.never_effect` | 컴파일 | 어느 작업의 `effects`에도 그 효과가 없어야 한다 |
| `paths.must_pass` | 컴파일 | IR의 제어 흐름 그래프에서 시작부터 `to`까지의 모든 경로가 지정 노드를 지나야 한다 |
| 모든 반복의 상한 | 컴파일 | `loop`·`retry`에 `max`가 있어야 한다 |
| `ensures` | 실행(노드 결과 확정 시) | 식이 거짓이면 결과를 `fail`로 바꾸고 `monitor_violation` |
| `monitors.always` | 실행(데몬 주기) | probe 값으로 식을 평가. 위반 시 `on_violation`(`halt`, `notify`, `record`) |
| `monitors.within` | 실행(데몬 주기) | `when` 이벤트 뒤 `within`초 안에 `expect` 이벤트가 없으면 위반 |

정적 검사(`cflow2/check.py`)의 코드:

| 코드 | 수준 | 내용 |
|---|---|---|
| `unbounded-loop` | 오류 | `max`가 없는 반복 |
| `never-effect` | 오류 | 불변식이나 규칙 `effect`가 금지한 효과를 선언한 작업 |
| `must-pass` | 오류 | `to`에 닿는 경로 중 `must_pass` 노드를 지나지 않는 것이 있음(메시지에 경로) |
| `no-end` | 오류 | 완료에 닿는 경로가 없음 |
| `unknown-capability`, `unknown-rule` | 오류 | 모르는 capability·규칙 이름 |
| `delegated-ask` | 오류 | `ask`가 있는 작업이 위임 실행 단위(비-inline `executor`를 가진 노드나 그 조상의 하위 트리) 안에 있음 |
| `delegated-user-gate` | 오류 | `chooser: user`인 `choose`가 위임 실행 단위 안에 있음. `delegated-ask`와 같은 규칙(사람을 기다리는 게이트는 위임 안에 둘 수 없다 — 위임받은 쪽이 답하거나 건너뛴다)이며, 기존 코드를 유지하려고 두 코드로 나눴다 |
| `concurrent-write-overlap` | 경고 | 병렬 분기가 겹치는(또는 선언되지 않은) 경로에 씀 |
| `effects-undeclared` | 경고 | `never_effect` 불변식이나 규칙 `effect`가 있는 차트에서 `effects` 키가 없는 작업. 그 작업은 `never-effect` 검사에 보이지 않는다. 효과가 없으면 `effects: []`로 선언한다 |

`must-pass`·`no-end`가 쓰는 제어 흐름 그래프는 런타임의 결과 전파를 따른다:

- 원자 노드의 가능한 결과는 `returns`의 키, `ask`의 결과(옵션의 `outcome` 또는
  `on_decline`), `fail`, `timeout`이다. probe가 있는 wait는 `undecidable`이 더해진다.
- `ok`가 아닌 결과는 노드 자신과 조상의 `on` 처리기, 감싸는 `try`의 `catch`
  (`*` 포함) 중 가장 가까운 것으로 간다. 처리하는 곳이 없으면 런이 끝나며, 차트의
  `returns`가 그 결과를 선언할 때만 완료로 본다. `retry`는 다시 시도하고, `concurrent`는
  `settle`에 따라 정한다.
- 결과 전파와 제어(`end`, `return`, `break`, `continue`)는 빠져나가는 모든
  `finally`를 먼저 지난다. 그래프는 그 경로마다 `finally` 하위 트리의 사본을 두어
  `finally`가 끝난 뒤 원래 목적지로만 이어지게 한다(정상 경로가 제어의 목적지로
  새지 않는다).
- `else`가 없는 `cond`에서 참인 가드가 없으면 `fail`로 끝난다.

## 9. 화면과 CLI

- CLI: `claunch cflow2 ls | show | validate | compile | caps | start | status | journal | abort | archive`,
  사람의 경로 `select | extend | resume | approve [NODE] [--decline | --option O] [--reason R]`,
  `move <노드> [--reason R]`, `move --approve | --deny [--reason R]`(드라이버의 이동 요청에
  답함), `report <작업> <결과> [--value JSON] [--reason R]`(2.11),
  `recur [--cancel] [--reason R]`(다음 회차 요청 확인·취소, 2.1 「recur」).
- 런을 가리키는 명령은 모두 `-t/--scope`로 슬롯을, `-C/--cwd`로 그 런이 있는
  디렉터리를 받는다(claunch-q5pmp). 해석 순서는 하나다: `-C`가 있으면 그
  디렉터리, 없으면 현재 디렉터리에 그 슬롯의 런이 있으면 거기, 없고 `-t`를
  주었으면 데몬의 슬롯 색인(`GET /api/cflow2/slots?scope=`)이 아는 디렉터리다 —
  후보가 하나면 거기, 둘 이상이면 고르지 않고 후보를 전부 나열하며 거절, 없으면
  `no cflow2 run here for scope '<이름>'`로 거절한다. `-t`가 없으면 지금
  디렉터리만 본다(다른 런을 집어 오지 않는다). 데몬이 답하지 않으면 지금
  디렉터리만 본다. 명령은 슬롯 디렉터리를 만들지 않는다 — 런이 없는 경로에서
  잠금을 잡으려 하면 `no cflow2 run in <cwd> for scope <scope>`로 끝나고
  `.cflow2/runs/<scope>/`도 `.lock`도 생기지 않는다(예전에는 이것이 남아 다음
  명령이 `run snapshot .../chart.json is missing`으로 읽었다). 슬롯을 만드는
  자리는 `start`(과 그 형제인 2.9 side 런 시작, 2.12 호출·중첩 런 열기)뿐이다.
  `-C`와 해석한 디렉터리도 `_refuse_own_session`·`_parent_hand` 판정을 그대로
  지나고, 명령의 응답(`status` 등)은 어느 런에 답했는지 `cwd`와 `scope`로 싣는다.
- ask 응답 API: `POST /api/cflow2/approve`(본문 `{cwd, scope, node?, decision?, reason?}`,
  처리 함수 `daemon/cflow2_approve.approve`, 이벤트 루프 밖에서 호출).
- API: `GET /api/cflow/workflows`가 v1·v2 항목을 함께 싣고 `version`(1 또는 2)과
  `deprecated`(v1이면 true)를 붙인다. v2 런 상세는 `GET /api/cflow2/run?cwd&scope`.
  - 같은 이름이 두 형식에 다 있으면 v1이 시작된다. v2를 시작하려면 요청에
    `workflow_version: 2`를 싣거나 이름을 `v2:<name>`으로 쓴다. v2에만 있는
    이름과 `.cflow2/generated/*.yaml` 경로(또는 `cflow: 2`로 시작하는
    `.cflow/generated/` 파일)는 그대로 v2다. 판정은 `daemon/cflow2_web.choose`.
  - v2 런의 params는 요청의 `workflow_params`로 넘긴다. 차트가 `context`
    param을 선언하면 `context`가 그 값이 된다.
  - 그 밖의 API: `GET /api/cflow2/runs`(v2 런 목록), `GET /api/cflow2/definition?name`
    (컴파일 트리, 검사 결과, 시작 입력 선언, 읽기 전용. `name`은 정의 이름만 받고
    경로면 400), `POST /api/cflow2/select`(사용자 선택, `caller=user`),
    `POST /api/cflow2/extend`(`loop_limit` 응답: `by`·`reset`·`stop`·`release`, 본문에
    `visits: true`면 `visit_limit` 응답이며 `reset`은 400), `POST /api/cflow2/input`
    (사람의 시작 입력 변경, `set_by: [user]`, 2.6), `POST /api/cflow2/nudge | abort | archive | report | move`
    (사람의 조작, 2.11). `GET /api/cflow2/slots?scope=`는 이 데몬이 아는 그 슬롯의
    디렉터리 목록(`cwd`·`scope`·`run`·`workflow`·`status`·`updated`)이다
    (claunch-q5pmp): 데몬이 스캔하는 디렉터리(살아 있는 세션의 cwd와 `POST
    /api/cflow2/slot`으로 알린 것, 위 「세션 cwd 밖의 슬롯」)만 보고, 이름이 맞는 슬롯만
    남긴 뒤 그 행의 상태만 읽는다. `/api/cflow2/rail`을 그대로 읽지 않는다. 런 상세의 `input_decls`는 시작 입력 선언 목록이다(런 화면의
    입력 편집기가 읽는다). v2 런만 있는 슬롯에서 `GET /api/cflow/run`은 `v2: true`를
    싣는다. 런 상세의 `chart.nodes[*].force_target`은 강제 이동 대상 표시다.
  - 런 상세의 `calls`(`daemon/cflow2_web.calls`)는 동적 호출 목록이다(2.12):
    호출한 작업, 프로시저, 상태, 결과, callee 런의 `scope`·`cwd`. 런 화면의 Calls
    표가 callee 열에서 그 런의 화면으로 잇는다. 런 목록 항목(`run_summary`)의
    `calls`는 열린 호출 수다. `claunch cflow2 status`는 호출마다 한 줄(`call <id>
    <작업>: <프로시저> <상태>[ -> <결과>] (scope <callee>)`)과, 돌아온 작업 아래에
    `call_result` 한 줄을 찍는다.
  - `GET /api/cflow2/node?cwd&scope&node=<id>`(`daemon/cflow2_web.node_detail`): 런
    차트의 노드 하나. 정의가 준 필드 전부(작업의 `prompt`, `done_when`, `returns`,
    `rules`(본문 포함), `verify`, `ask`, 선택지의 `options`와 guard 등), 유형별 동작 설명
    (`how`, `NODE_HOW`), 자식과 역할, 살아 있는 인스턴스, 방문 수, 마지막 결과, 저널
    꼬리 중 그 노드의 줄. 런이나 노드가 없으면 404.
  - `GET /api/cflow/definitions`의 v2 목록은 레이어 디렉터리의 파일 목록·수정
    시각으로 만든 스탬프로 캐시하며, 이벤트 루프 밖 스레드에서 컴파일한다.
  - 요청이 v2를 명시하지 않았는데(`workflow_version` 없음, `v2:` 접두어 없음, 생성
    파일 경로 아님) v2 레이어를 읽는 중 예외가 나면 데몬은 경고를 남기고 v1 요청으로
    처리한다. v2 레이어의 문제가 v1 spawn을 거절시키지 않는다.
  - v2 부모 세션의 자식은 부모 런의 `chart.json`의 `meta.default_child_cflow`를
    물려받는다.
- 새 세션 폼과 spawn 모달(같은 폼, `index.html`의 `#new-session`): 워크플로 선택
  목록에 버전 표시를 붙이고, v1 항목에는 deprecated 표시를 붙인다. v2를 고르면
  데몬이 v2 런으로 시작한다. 고른 v2 항목이 `inputs`를 선언하면 Workflow 행 아래에
  입력 칸을 그린다(2.6). 워크플로를 바꾸면 칸을 비우고 다시 그린다. 400 응답의
  `errors`는 해당 칸 아래에 표시한다.
- 실행 패널: v2 런이면 머리(링크와 런 조작 버튼, 이름, 상태, 런 정보) 아래에 두
  열을 둔다. 왼쪽은 사람의 응답을 기다리는 카드(선택, 질문, 반복 상한), 진행 중인
  작업, 에이전트의 보고(저널의 `reported`, 최신 것이 펼쳐진 markdown), 위임 표,
  컬렉션, 트리거, 저널이다. 오른쪽은 차트다. 너비가 980px보다 좁으면(분할 창, 세션
  접이식 영역) 한 열이다. 차트는 안내선, 노드 유형 칩, 역할 태그(`do`, `option x`,
  `catch fail`)를 가진 접는 트리이고, 루트와 살아 있는 노드·선택한 노드의 조상이
  펼쳐진다. 「Expand all」과 「Collapse」로 전체를 펼치거나 처음 상태로 돌린다.
  질문 카드의 선택지 표는 선택지마다 카드로 그린다(짧은 열은 태그, 긴 열은
  markdown). 권장안은 텍스트가 아닌 data 값(`data-value`, `data-recommended`)으로
  싣고, 그 값으로 권장 라벨 카드와 버튼의 「권장」 배지를 그린다. 위임 실행 단위는
  실행 주체, 상태, 영수증을 표시한다. 그 밖에 런의 시작 입력
  (`data.inputs`, 접힌 블록), 완료 기준 확인 상태, `verifying` 중인 작업과 그
  명령, `visit_limit` 대기(「Allow one more visit」/「Stop here」 버튼), probe가
  연속으로 판정하지 못한 횟수와 `undecidable`로 끝난 wait를 표시한다.
- v2 run 페이지의 조작(v1 페이지의 대응 기능): 머리의 왼쪽에 「← All runs」 링크,
  소유 세션 칩, attach 링크, 오른쪽에 Nudge·Abort(살아 있는 런)와 Archive(끝난 런)
  버튼(분할 창과 세션 접이식 영역에는 「Open the run page」 버튼도). 세션 접이식
  영역에는 Abort·Archive를 두지 않는다(v1과 같음). 활성 작업 카드마다 결과 선택
  상자, reason 칸, 「Force outcome」 버튼이 한 줄에 있다. 선택·질문 카드의 답 버튼도
  reason 칸과 한 줄이다. reason은 언제나 생략할 수 있다(ask의 `require_reason` 항목 참조).
  입력 중인 칸이 있으면 폴링 재그리기를 건너뛰고, 입력한 값은 화면별로 기억한다.
- 노드 패널: 트리의 행을 누르면 화면 오른쪽 가장자리에 패널이 열린다(× 버튼 또는
  Esc로 닫고, 같은 행을 다시 누르면 닫힌다). 패널은 `GET /api/cflow2/node`를 읽어
  유형의 동작 설명, 「Force run to …」(`force_target` 노드에서만), 상태(id, 방문 수,
  살아 있는 인스턴스, 정의 위치), 프롬프트와 완료 기준(markdown), returns, effects,
  규칙, 선택지와 guard, 그 밖의 정의 필드, 자식 목록(누르면 그 노드로 이동), 마지막
  결과, 그 노드의 저널 줄을 보여 준다. `force_target` 노드의 행에는 ⇥ 표시가 붙는다.
  선택·펼침 상태는 화면(page, split, fold)마다 따로 기억해 폴링 재그리기 뒤에도
  유지한다.

## 10. v1 deprecation

- 정의 교체와 진행 중인 런: v2 정의가 바뀌면(예: claunch-yq80p.11의 `cases`·`pr-or-local`
  교체) 노드 id가 달라질 수 있어, 이전 정의의 노드(예: 이전 ask 노드)에서 대기 중인 런은
  새 정의로 이어지지 않을 수 있다. 정의 교체 뒤 진행 중인 런은 재시작한다.
- `cflow ls`·`cflow show`, 정의 편집기, 목록 API에 v1 정의가 deprecated라는 표시를
  붙인다. 실행은 계속 지원한다.
- v1 정의 파일 자체의 `Workflow.deprecations`에는 넣지 않는다(번들 파일의
  deprecation을 금지하는 `tests/test_cflow_layers.py`의 검사는 v1 문법 내부의
  옛 표기를 잡는 용도이므로 그대로 둔다). 형식 자체의 deprecation은 별도 필드
  `format_deprecated`로 싣는다.


### v1 연결 (착지 큐)

- v2 워커 → v1 부모: `enqueue-landing`이나 `push: {to: parent:landing}`의 대상이
  v1 런(`landing_queue:` 선언)이면 데몬이 v1 `engine.enqueue_landing`을 부른다. 레코드
  필드 `issue`, `branch`, `tip`, `requested_by`가 v1 항목의 같은 이름 필드가 된다.
- v1 워커 → v2 부모: v1 `TriggerClock._enqueue_landing`은 부모 세션에 v1 큐 런이 없고
  v2 `landing` 런이 있으면 `runtime.collection_op("push", "landing", principal="child")`로
  넣는다. v2 런이 여럿이면 메인 런이 먼저이고, 그다음은 순서에서 처음 것이다.
- v1 워커의 부모가 병합을 수행할 수 없으면 v1 `TriggerClock.landing_target`이 2.8의
  「착지 요청의 대상」과 같은 규칙(`landing_route.Router.stacked`)으로 직계 조상, 그다음
  직계 조상이거나 워커·조상의 형제인 mesh leader의 v1 큐 런을 찾는다. 이 경로는 조부모 이상의
  v2 `landing` 런은 보지 않는다.
- MCP `landing_queue` 도구는 호출 세션의 v1 런에 `landing_queue`가 없고 v2 런이
  `landing` 컬렉션을 가지면 그 컬렉션을 보여 주고 바꾼다(`status` 값은 v1과 같다).
- 한 세션에서 v1 `landing_queue`와 v2 `landing` 컬렉션을 동시에 가진 런이 있으면
  v2 착지 요청은 같은 선택 규칙(메인 런 먼저, 그다음 순서에서 처음 것)으로 하나를
  고르고, v1 워커의 요청은 v1 큐 런으로 간다.

## 10a. PR 착지 (improv-worker-v2, claunch-yq80p.5)

v2 워커의 착지 요청은 기본으로 pull request를 거친다. 로컬 착지(상위가 워커
브랜치를 `--no-ff`로 머지)도 시작 입력으로 고를 수 있는 경로로 남는다.

| 입력 | 착지 매체 | PR을 만들 수 없을 때 |
|---|---|---|
| 둘 다 끔(기본) | PR | 착지 행선지가 상위면 사유를 이슈 코멘트(`LANDING MEDIUM: local (…)`)에 남기고 로컬로 대체, 리더 착지 큐면 `BLOCKED:`로 사람의 선택을 기다린다 |
| `force_pr` | PR | 대체하지 않는다. 사람의 선택(`retry` / 이번 회차만 `local`)을 기다린다 |
| `force_no_pr` | 로컬 | 해당 없음 |

두 입력은 `input_constraints`의 `not ($inputs.force_pr and $inputs.force_no_pr)`로
함께 켤 수 없고, `force_pr`은 `precheck: gh`다(2.6).

- 판정 시점: 회차의 `branch-setup` 뒤 프로시저 `landing-medium`(작업
  `remote-setup`). 사실은 `claunch cflow2 pr-preflight`가 낸다 — `prflow.preview`
  (세션 패널 PR 마법사와 같은 확인: 저장소, 커밋, GitHub 호스트의 원격, gh 설치,
  그 호스트에 로그인)를 JSON 한 줄(`ready`, `remote`, `repo`, `base`, `blockers` …)로
  출력하고 종료 코드 0이 ready, 1이 아님이다. 원격은 `git config claunch.pr.remote`,
  없으면 `origin`이고 base는 `claunch.pr.base`, 없으면 master다. `--base <브랜치>`는
  base를 바꾸고 그 브랜치가 원격에 있는지 `git ls-remote`로 재어 `base_sha`를
  싣는다(없으면 blocker) — 스택 자식이 쓴다(아래 「stacked PR」).
- 로컬 대체의 조건(claunch-wh20u.1): PR을 만들 수 없을 때 곧바로 로컬로 가지 않고
  `claunch gate landing-target --json`으로 이 행의 착지 행선지를 잰다. 행선지는
  `owner`(없으면 `holder.run`)이고 `demoted`는 「stacked가 독립으로 강등됐다」는
  설명일 뿐 판정에 쓰지 않는다 — 강등이 비어 있어도 행선지가 메시 리더인 경우가
  흔하다. 판정 순서는 셋이다. (1) 행선지가 메시 리더면 — 그 세션이 이 세션의
  부모이기도 해도 — 로컬이 아니다: 그 큐는 원격 베이스를 가진 PR(번호 1700
  이상)만 머지하므로 로컬 행은 머지될 수 없는 행이다(claunch-smv44).
  (2) 그 밖에 행선지가 상위(로컬 `--no-ff` 수신자)면 로컬. (3) 게이트가 exit 1
  이거나 `owner`·`holder`가 비어 오면(받을 세션 없음 — `undecidable`과 다르다)
  로컬이고, 사유에 `landing-target exit 1`을 적는다. 이 경우 큐 자체가 없으므로
  착지 절차의 no-target 갈래가 `landing-target-gate`로 사람에게 묻는다.
  게이트를 부를 수 없거나 응답이 `undecidable`일 때는 `BLOCKED:`로 사람에게 간다.
  `force_no_pr`(사람이 명시한 로컬)는 이 검사를 지나지 않는다.
- 원격 편성(상위 세션이 다른 머신)에서는 로컬 착지가 성립하지 않으므로 PR을 만들 수
  없으면 `force_pr`과 같이 사람의 선택을 기다린다. 머신을 넘는 커밋 참조는
  `<sha> @ <remote>/<ref>`로 쓰고(docs/remote-commit-protocol.md), rebase 기준은
  `<remote>/<base>`(브랜치 upstream)다.
- 결과는 `data.landing`(`medium`, `reason`, `remote`, `repo`, `base`, `pr_url`,
  `pr_number`, `tip`, `at`, `title`, `status`)에 묶인다. `tip`은 게시
  (`pr-publish`)가 PR이 가리키는 커밋으로 채운다(10a.1의 `PR SUBMITTED` 마커가 이
  값을 쓴다). `at`은 기록 시각(`now()`), `title`은 PR 제목, `status`는 이 회차가
  마지막으로 아는 PR 상태다 — `pr-publish`가 `open`, `confirm-landed`를 지난
  경로가 `landing-status`로 `merged`를 쓴다(`collections.prs`가
  `lifecycle: {reset_at: [finish], drop: settled}`라 런이 끝나면 정산된 항목이
  빠지므로, PR 탭이 상태를 잃지 않으려면 착지 기록에 값이 있어야 한다;
  docs/pr-tab.md §1.2). 로컬 착지는 `status`가 null로 남는다.
- 게시: 동료 리뷰 통과 뒤 `medium == 'pr'`이면 프로시저 `pr-publish`(작업
  `pr-open`)가 명시 refspec으로 push하고 `git ls-remote`로 원격 SHA를 확인한 뒤 PR을
  열거나(이미 같은 브랜치의 OPEN PR이 있으면 갱신만) 결과를 `data.landing`에 다시
  묶는다. 실패하면 `force_pr`이 꺼져 있을 때는 사유를 남기고 로컬로 바꾸고, 켜져
  있으면 사람의 선택을 기다린다.
- PR 모음: 런의 `prs` 컬렉션(queue, key `number`, 상태 open/merged/closed,
  `inherit`)이 이 세션이 연 PR을 회차를 넘어 기록한다. `pr-open`의 leave `do:`가
  넣고, watch가 `gh pr view`로 MERGED를 재서 상태를 옮긴다. 재작업·후속 수정은 같은
  브랜치의 열린 PR에 push로 모이고, 다른 브랜치의 연관 작업은 새 PR 본문 첫 줄의
  `Follow-up of #N`과 이전 PR의 링크 코멘트로 이어진다.
- 착지 요청: `integration-request`의 leave push가 착지 큐 레코드에 `medium`,
  `pr_url`, `pr_number`, `base`를 싣는다(`$data.landing`, 2.8). `improv-common`의
  `landing-queue` 타입이 이 필드를 선언한다. `pr_url`이 있는 행은 리더의 PR 후보
  (`gh pr merge --merge --match-head-commit <tip>`, claunch-yq80p.6)이고 없으면 로컬
  후보다. 마커는 `LANDING REQUEST @ <sha> @ <remote>/<브랜치> pr: <url>`이다.
- 착지 판정: 착지 대기 프로브는 `claunch gate landed-check --landing --require-clean`이다
  (값 없이 주면 `CFLOW_DATA_LANDING`을 읽는다). 판정 코드는 패키지의
  `claude_launcher.gates.landed_check`에 있어서 어느 저장소에서나 답한다.
  `--require-clean`은 프로브가 셸에서 `git diff --quiet && git diff --cached
  --quiet`를 부르던 절반을 게이트 안으로 들인 것이다 — 셸의 cwd는 착지 기록이
  다른 저장소를 가리키는 회차에서 판정 대상과 다른 트리다(gds6-zvwm.3.3).
  기록에 `merge`가 실려 있으면(자기 착지 회차가 `self-merge-apply`의 머지 커밋을
  `landing-status`로 남긴다) 게이트는 동결 tip 대신 **그 커밋이 대상 브랜치에
  있는지**를 직접 묻는다 — 리베이스·retip으로 tip이 바뀐 회차에도 답이 선다
  (gds6-zvwm.3.1 규격 3).
  `claunch gate landed-check`는 체크아웃 안에서도 설치본으로 돈다 — 이 게이트는
  cwd 저장소의 git ref·커밋만 읽는다(claunch-kst3n; 이전에는
  체크아웃의 `tools/landed_check.py`를 실행했다, claunch-bxxji.1).
  게이트별 디스패치 규칙은 아래 「`claunch gate` 디스패치」에 있다.
  기록의 `medium`이 `pr`이면 `--target <remote>/<base> --fetch`와 같은 질문이 된다 —
  리더가 원격 base에서 `gh pr merge`로 만든 머지는 fetch 전에는 이 저장소에 없다.
  `pr`인데 `remote`·`base`가 없으면 판정 불가(2)다. 그 밖의 매체와 기록이 없을 때는
  로컬 질문(머지 부모 검사) 그대로다(claunch-yq80p.4). v1 `improv-worker-remote`는
  이 경로로 대체되었다.
- 에이전트가 넘기는 커밋: `claunch gate landed-check --tip <commit>`은 같은 질문을
  **이 체크아웃의 HEAD가 아니라** 그 커밋에 대해 묻는다(claunch-gukrf). 값 없이 주면
  런의 커밋 기록(`data.commit.tip`, 프롬프트 환경변수 `CFLOW_DATA_COMMIT`)에서 읽어,
  셸이 JSON을 전개하지 않고도 cmd.exe에서 같은 명령이 된다. 이 체크아웃에 없는
  커밋이면 판정 불가(2)이고, 「아직」(1)도 「착지」(0)도 아니다 — 재지 못한 것을
  판정으로 밀지 않는다는 이 게이트의 규칙이 그대로다. `improv-worker-v2`의 `land`는
  「착지 요청을 받을 세션이 없다」(`no-target`) 갈래 첫 자리와 `landing` 바로 앞
  (`already-merged`)에서 이 명령을 엔진의 프로브(`landing-target-landed-recheck`)로
  한 번 잰다 — 0이고 커밋 기록이 있으면 `confirm-landed`를 거쳐 `landed`로 끝내고,
  그 밖의 코드는 다음 단계로 간다. 예전에는 에이전트 선택(`chooser: agent`)과 그
  근거를 다시 재는 작업(`already-merged-check`)이었다(claunch-1uvx5.4).
- 웹 UI: 런 패널의 컬렉션 표는 값이 http(s) URL인 필드를 텍스트에서 빼고 새 탭
  링크로 보인다. `url`·`pr_url`이 `/pull/<N>` 형태면 링크 이름은 `PR #N`(번호는
  같은 행의 `number`·`pr_number`가 우선)이고, 그 밖의 URL은 필드 이름이다. 그래서
  워커 런의 `prs`와 리더 런의 `landing` 행에서 PR로 바로 이동한다. 상태 열은
  `prs`의 open/merged/closed를 색으로 구분한다. v1 리더의 `landing_queue:`는 PR
  필드를 싣지 않으므로 그 경우 PR 주소는 착지 요청 마커에서만 읽힌다.

### `claunch gate` 디스패치: 트리의 스크립트와 설치본 (claunch-kst3n)

`claunch gate <이름>`은 게이트마다 둘 중 한 쪽을 실행한다. 기준은 그 게이트의
판정이 **트리 자신의 코드·시험·영수증을 실행해서** 나오는가다.

| 실행 위치 | 게이트 | 판정 입력 |
|---|---|---|
| 체크아웃 안이면 그 체크아웃의 `tools/<게이트>.py`, 밖이면 판정 불가(2) | `merge-ready` | 이 저장소의 시험 계층·게이트 파일·영수증 규칙. 패키지 사본이 없다 |
| 설치본(`claude_launcher.gates`), 체크아웃 안과 밖 모두 | `landed-check`, `abandoned-pr` | cwd 저장소의 git ref·커밋과 원격의 PR 상태 |
| | `landing-target`, `plan-waiting` | 데몬의 세션 슬롯·트리 기록, 세션의 plan 상태 |
| | `review-marker`, `session-idle`, `targeted-done` | 보드 코멘트, 세션 프로세스, done 파일과 pid |

설치본 쪽 게이트의 입력은 어느 사본에서 읽어도 같다. 반면 게이트에 넘기는 인자는
워크플로 정의가 정한다. v2 정의는 데몬이 기동할 때 패키지에서 읽은 최신본이고,
브랜치의 `tools/` 스크립트는 그 브랜치가 분기한 시점의 코드다. 두 버전이 갈리면
(예: 정의가 `targeted-done --current <파일>`을 넘기는데 브랜치는 `--current`가
생기기 전에 분기했다) 트리의 옛 스크립트가 `unrecognized arguments`로 exit 2를
내고, 프로브는 이를 판정 불가로 읽어 세 번 뒤 `tests-cannot-tell`로 간다
(s7479 회차, 2026-12-02). 그래서 트리 쪽 집합(`cli_gate.TREE_GATES`)은 판정이
트리 자신의 코드로 나오는 게이트로 한정한다. 게이트를 이 집합에 더하는 근거는
「git을 읽는다」가 아니라 「트리의 코드·시험·영수증을 실행한다」다.

한계: 설치본 쪽 게이트를 고치는 브랜치는 착지 전에는 그 수정으로 측정되지 않고,
설치본이 master를 따라온 뒤에 반영된다. `tools/<게이트>.py` 스크립트는 저장소 자신의
프로젝트 레이어가 직접 부르는 경로(`tests/test_gates_run_this_checkout.py`가 검사)로
남아 있고 `claunch gate`의 설치본 쪽 게이트에는 쓰이지 않는다.

### 자식 작업의 관계: stacked / independent (claunch-yq80p.9)

워커가 자식 워커를 둘 때, 자식 런의 시작 입력 `relation`(improv-worker-v2, enum
`stacked` | `independent`)이 그 자식의 기준 브랜치와 착지 경로를 정한다. 이 입력은
기본값이 없다(claunch-7l7z7): `set_by: [user, agent]`라서 런이 시작될 때 비어 있고,
부모·조율자가 `cflow_inputs`로 실어 주지 않았으면 목표 수립(intake)이 작업 성격을
보고 한 번 쓴다 — 기본 판단은 independent이고, 같은 영역의 후속 수정처럼 아직
master에 없는 부모 브랜치 위에서 시작해야 할 때만 stacked다. 사람은 run panel의
cflow variable에서 언제든 덮어쓴다. 값이 빈 채 이 값을 읽는 자리에 닿으면
independent로 읽고 `relation was empty; read as independent`를 남긴다.
관계는 spawn 필드가 아니다. spawn과 웹 폼이 이미 전달하고 검사하는
`cflow_inputs`로 준다(`cflow_inputs: {relation: independent}`).

| 항목 | stacked | independent |
|---|---|---|
| 기준 브랜치 | 부모의 스택 브랜치(`<부모>-stack`, 부모가 리더면 master) | 대상 브랜치(master) |
| 착지 요청 | `parent:landing` — 부모 워커의 stack 런(부모가 리더면 리더 런). 부모가 병합할 수 없으면 직계 조상, 그다음 mesh leader(2.8) | `leader:landing` — mesh leader(직계 조상, 또는 워커·조상의 형제)의 착지 큐(2.8) |
| PR base | 부모의 원격 스택 브랜치(아래 「stacked PR」) | master |
| 부모의 역할 | 리뷰, 기준 이동 통지, 컷 | 상태 관제(정지·실패·완료 확인) |
| 부모 기준이 바뀔 때 | stack 런이 새 tip과 `rebase --onto` 명령을 통지(아래) | 영향 없음 |
| 보드 | 부모 회차 이슈의 자식(`--parent`), 회차 이슈가 자식 이슈에 blocks | `--parent` 없이, related |

- 판단 기준(부모 워커의 work 문구): 자식이 아직 master에 없는 코드(부모의 회차
  브랜치나 스택 브랜치에만 있는 것)를 필요로 하면 stacked, 아니면 independent. 고른
  관계와 근거는 자식 이슈의 `RELATION: <관계> — <근거>` 코멘트로 남긴다.
- 착지 요청: `integration-request`의 leave push trigger 둘이 `when`으로 갈린다(2.8).
  independent 자식은 리더에게 nudge하고 부모 워커에게는 fyi만 보낸다.
- 리더 연결: 기본 `auto_link`는 자식을 부모에게만 잇는다. 그래서 independent 자식은
  spawn의 join에서 위 mesh leader 규칙이 고른 leader(자식 저장소의 착지 큐를 가진
  leader)에게 한 번 더 연결된다(claunch-u7nu3). 그런 leader가 없으면 아무에게도
  잇지 않고 spawn 응답의 `mesh.landing_leader`에 사유를 남긴다.
- 착지 여부 질문: 워커의 기계 확인이 깨져 `landing`이 escalate하면, 묻는 상대는 착지
  요청을 받을 세션이다(claunch-yq80p.12). stacked는 `landing-review`(응답자: 조상 워커,
  조상 리더, 형제 리더 순), independent는 `landing-review-leader`(조상 리더, 형제 리더,
  루트 리더 순, 세 그룹 모두 `connect: true` — wire되지 않은 리더는 질문이 열릴 때
  연결된다, claunch-u7nu3)다. 두 노드는 질문 문구·선택지·작업 프롬프트를 YAML 앵커로 공유하고 `from`만
  다르다. 30분 안에 답이 없으면 둘 다 사람 앞에 선다.
- 착지 여부 질문의 선택지는 셋이다(claunch-5l7mj): `request`(착지 진행 — 통합 요청),
  `hold`(착지 보류 — 동결하고 회차 마감), `retry`(재측정 — 요청도 마감도 하지 않고
  착지 대상 확인과 응답자 탐색을 다시 한 뒤 같은 질문을 다시 세운다). 선택지 이름이
  `retry`이므로 이 질문에서는 엔진의 사람 전용 제어 `retry`(질문을 후보 그룹에 되돌림,
  claunch-m5frn)가 꺼지고 이 선택지가 그 자리를 쓴다(`runtime._ask_retry_available`).
  `to-parent` 제어는 그대로다.
- 질문 앞 재측정(`landing-review-ready`, claunch-5l7mj): 두 질문 노드는 루프
  (`landing-review-leader-loop`/`landing-review-loop`, max 5) 안에서 먼저 wait checks
  둘을 잰다 — `target`(`claunch gate landing-target --json`이 0 또는 1, 즉 판정 가능)과
  `responders`(`claunch cflow2 responders <질문 노드>`가 0). `poll: 300`,
  `seconds: 720`, `undecided_max: 3`이라 측정은 진입 즉시·300초·600초의 세 번이다
  (같은 틱에서 마감 판정이 probe보다 먼저 서므로 seconds를 600으로 두면 셋째 측정이
  돌지 않는다). 둘 다 서면 첫 측정에서 질문으로 가고(리더가 있는 정상 경로), 세 번
  다 서지 않으면 그래도 질문을 세운다 — 그 질문이 지금처럼 사람 앞에 선다. 결과는
  `data.landing_ready`(`state`: `ready` | `target-cannot-tell` |
  `responders-cannot-tell` | `no-responders`, `why`)로 묶여 질문 문구에 실리고,
  `ready`가 아니면 워커가 회차 이슈에 `LANDING ASK RECHECK: <state> — <why>`
  코멘트를 남긴다. 측정마다의 항목별 종료 코드는 저널(`checks_passed`,
  `checks_expired`, `probe_undecided`)에 있다. 답 `retry`는 루프를 다시 돌아 이
  재측정부터 한다. 대기하는 동안에는 질문이 아직 없으므로 사람도 답할 수 없다.
  의도된 비용: 리더가 원래 없는 메시에서는 모든 착지 질문이 사람 앞에 서기 전에 약
  10분 기다린다(사용자 지시가 그 대기를 감수하기로 정했다).
- stack 런(stack-v2)은 stacked 자식만 다룬다. 표에 올리기 전에 자식 런의 입력
  (`claunch cflow2 status -t <자식> --json`의 `inputs.relation`)을 읽는다. independent
  자식만 두면 stack 런을 세우지 않는다.
- 기준 이동 통지: 메인 런의 `rebase`가 회차 브랜치를 다시 썼으면 보고의 `old_tip`에
  옛 tip을 싣고, 엔진이 `signals`에 `rebased`(tip = 새 tip, from = 옛 tip)를 쓴다
  (`old_tip`이 없거나 tip과 같으면 쓰지 않는다). stack 런의 standby는 그 신호로
  `rebase-notice`를 고를 수 있다. 그 작업이 스택 브랜치를 「스택 기준점」 뒤부터
  `--rebase-merges --onto <새 회차 tip>`으로 옮기고, stacked 자식에게
  `git rebase --onto <부모>-stack <옛 스택 tip>`을 한 번의 batch로 알린다(앞선 통지를
  적용하지 않은 자식은 가장 오래된 통지의 옛 tip을 쓴다). 그 신호가 새 것인 동안
  `cut`은 막힌다. 착지 뒤 `restack`은 스택을 master 위로 옮기므로 그 전의 `rebased`도
  소비한다. 충돌·원격 거절은 `restack-conflict`(ask-user)로 가고, resolved면 사람이
  옮긴 기준을 `stack-based`가 기록한 뒤 같은 신호들을 소비한다.
- 스택 기준점: stack 런 자기 `signals`에서 이름이 `cut` 또는 `based`인 마지막 레코드의
  tip이다. `open`(입력 base), `cut`(컷 tip), `rebase-notice`·`restack`(옮긴 대상 tip,
  보고의 `onto`), `stack-based`가 쓴다. `restack`과 `rebase-notice`의 upstream이 이
  값이다. 마지막 컷 tip을 그대로 쓰면 스택을 한 번 옮긴 뒤 그 컷 tip이 스택 브랜치의
  조상이 아니어서 옮긴 커밋을 다시 적용한다(claunch-yq80p.9 리뷰 B1·B2).

### 라우팅 명부: 착지와 질문이 읽는 명부 (claunch-eyz0s.1)

한 세션의 두 라우팅은 **같은 메시 명부를 읽지 않는다.** 이 차이는 실측에서 두 번
사람에게 결정이 내려온 원인이고, 한쪽만 고치면 나머지 절반이 그대로 남는다.

| 라우팅 | 읽는 명부 | 정해지는 자리 |
|---|---|---|
| 착지 요청 (`daemon/landing_route.py` `Router.merger_role`·`Router.leader`) | 세션이 속한 **모든** 메시 | 세션의 메시 가입 |
| 질문 라우팅 (`cflow2/asks.py` `plan_route`, `asks.home_mesh`) | 런에 지정된 **한** 메시 | `state.mesh` — 시작 때 고정, `claunch cflow2 mesh <이름>` |

- 착지 쪽은 `mesh.meshes_for_session(scope)`가 내놓는 메시를 전부 훑는다. 그래서
  세션이 리더가 있는 메시에 하나라도 가입해 있으면 그 리더가 후보가 된다.
- 질문 쪽은 `state.mesh` 하나의 명부만 읽는다(2.2 「런의 메시」). 그 값이 비어 있고
  세션이 팀 메시 여럿에 속해 있으면 `Pool.ambiguous`가 서고, 그룹은 소비되지 않은
  채 ask가 `unroutable`로 간다 — 「아무도 그 역할을 갖지 않는다」와 다른 답이다.
- 그래서 「메시에 가입하면 착지가 풀린다」와 「가입하면 질문이 unrouted가 된다」가
  동시에 참일 수 있다. 착지 요청이 리더에게 닿지 않아 사람에게 내려온 회차에서
  메시를 하나 더 가입시키면 질문 라우팅이 깨지고, `claunch cflow2 mesh`로 런의
  메시를 지목하면 질문 쪽이 다시 선다.
- **`claunch cflow2 mesh`는 착지 후보를 바꾸지 않는다.** 그 명령은 `state.mesh`와
  아직 라우팅 중인 ask의 메시만 쓰고(`runtime.set_mesh`), 착지 라우팅은
  `meshes_for_session(scope)`만 읽는다. 즉 런의 메시를 지목해도 착지 후보는 세션의
  메시 가입 그대로다 — 두 쪽은 서로 다른 손잡이로 움직인다.

**같은 핸들, 다른 데몬**은 양쪽에서 같은 규칙으로 걸러진다. 세션 이름은 머신마다
유일하므로 명부의 이름 일치만으로는 신원이 서지 않는다. 두 자리의 함수는 서로
다르고, 역할도 다르다:
- **착지 쪽**은 `MeshManager.is_local_member(mesh, member)`가 후보를 거른다
  (`landing_route.py` `Router.merger_role`·`Router.leader`).
- **질문 쪽**은 `cflow/responders.Responder.answerable`(119행)이 후보를 거른다 —
  `self.local`이 거짓이면 후보가 아니다. 그 값은 `_pool_from`의
  `local=bool(m.get("local"))`(477행)에서 온다.
  `_handle_in`(513행)은 **다른 일**을 한다: 묻는 세션 자신의 핸들을 찾아 `me`를
  정하는 함수이고, 응답자 후보를 거르지 않는다. 후보 거르기를 고치러 갈 자리는
  `answerable`이다.

미러된 명부에 같은 이름의 다른 머신 세션이 있어도 두 라우팅 모두 그 줄을 후보에서
뺀다. 이 규칙들은 테스트로 고정돼 있다(`tests/test_routing_rosters.py`).

착지 라우팅이 후보를 세울 때 런의 메시와 세션의 메시가 다르면, 그 사실은 착지
결정의 근거를 읽는 사람에게 필요하다. 그 값은 `claunch gate landing-target --json`의
`found_in`이다(claunch-t9rj8): 대상의 `leader` 역할을 **워커가 가입하지 않은 메시**에서
읽었을 때만 그 메시 이름이 실리고, 워커의 메시에서 읽었으면 빈 값이다. 한 줄 판정도
`-- found in mesh 'claunch', not one of the worker's own`로 같은 사실을 적는다.

착지 브랜치의 출처도 같은 JSON에 실린다(claunch-fnu6g.7). `base`는 데몬이 측정한
체크아웃(`measured`)의 트리 기록(`trees.json`의 `base_branch`·`base_commit`)이고
`recorded`·`branch`·`commit`·`trunk`·`consistent`·`why`를 든다. 기록이 없으면
`recorded`가 거짓이며 판정은 종전과 같다(라우팅만 본다). 기록이 있는데 그 브랜치가
로컬 ref가 아니거나 기록된 커밋이 그 브랜치의 조상이 아니면 라우팅 판정 0·1 대신
**2(판정 불가)** 이고, 한 줄 판정이 그 사유를 브랜치 이름과 함께 적는다. 답에
`measured`가 없으면(그 값을 내지 않는 빌드의 데몬) 기록을 읽지 않고 2다 — 게이트
자신이 선 트리의 기록은 밀려 올릴 트리의 근거가 아니다. 반영은 데몬 재기동 뒤다.

`found_in`이 서는 자리는 아래 「두 번째 패스」뿐이다. 착지 라우팅은 워커가 가입한
메시의 리더에서 대상을 찾고, 거기서 아무도 서지 않으면 **이 데몬의 다른 메시**까지
넓혀 착지 큐를 가진 로컬 리더를 찾는다(같은 큐 중복은 skip, 저장소 판정과
`is_local_member`는 그대로다). 그래서 위 표의 첫 줄은 이제 두 단계다 — 워커의 가입이
후보를 정하는 첫 패스와, 가입과 무관하게 큐 보유를 보는 두 번째 패스. 질문 쪽은
그대로 `state.mesh` 하나이며 이 확장은 질문 라우팅을 건드리지 않는다.

착지 대상 프로브는 슬롯 스캔을 몇 초 재사용한다(claunch-wgr5o). `claunch gate
landing-target`은 착지 요청마다 불리고, 그때마다 전체 슬롯(1,549개, 요청당 약 4초)을
다시 읽었다. 프로브 경로(`api._landing_target`)만 `cflow2_triggers.PROBE_SCAN_CACHE`를
쓴다: 키는 (컬렉션, 디렉터리 집합), TTL은 `LANDING_SCAN_TTL`(5초)이다. 저장소는 키가
아니라 호출마다 인덱스 위에 걸리는 필터라(`cflow_landing.common_dir(c) == repo`), 같은
스캔에서 두 저장소가 각자의 답을 받는다. **부정 답(수신자 없음)은 캐시된 스캔에서
돌려주지 않는다** — TTL 안에 선 런이 보이지 않으면 틀린 수신자를 대는 대신 「없음」이
나가므로, 그 답은 같은 요청 안에서 한 번 더 읽어 확인한 뒤에만 낸다. 그래서 양성 답의
최대 지연은 TTL이고 「없음」은 항상 그 답을 위한 스캔에서 나온다. `push_landing`은
캐시를 주지 않는다 — 수신자의 큐에 실제로 쓰므로 자기 푸시를 위한 스캔으로
라우팅한다.

### stacked PR (stack-v2, claunch-yq80p.2)

자식을 둔 워커(메인 런 + side 런 `stack`, 2.9)에서는 자식의 PR이 master가 아니라
부모의 스택 브랜치로 향한다.

- 원격의 스택 브랜치: 메인 런은 side 런을 세울 때 착지 매체가 pr이면 `remote`·
  `repo` 입력을 넘긴다. stack 런의 `open`이 `<세션>-stack`을 그 원격에 명시
  refspec으로 push하고 `git ls-remote`로 같은 SHA인지 확인한다. 원격에 같은
  이름이 다른 tip으로 있으면 덮지 않고 원격 스택 없이 진행한다. `remote`가 없으면
  스택은 로컬에만 있다.
- 자식의 base: 자식 워커의 `remote-setup`은 intake가 정한 스택 기준을
  `pr-preflight --base <부모 세션>-stack`으로 준다. 그 브랜치가 원격에 없으면
  blocker(`… is not on the remote`)이고, 판정 규칙대로 로컬 착지로 간다(부모의
  stack 런이 자식 브랜치를 `--no-ff`로 머지한다). 있으면 출력의 `base_sha`가 그
  원격 tip이고, PR의 base와 브랜치 upstream이 `<remote>/<부모 세션>-stack`이 된다.
- 자식의 착지 요청: 자식의 `integration-request` leave push가 부모 세션에서
  landing을 선언한 런, 즉 stack 런의 `landing`에 `pr_url`·`pr_number`·`base`를
  싣는다(2.8). 그 런의 `land`가 PR 후보를 리더와 같은 절차로 머지한다: 원격 스택
  브랜치가 로컬 tip과 같은지 확인, `gh pr view`(UNKNOWN이면 재조회),
  `gh pr merge --merge --match-head-commit <tip>`, `git fetch` 뒤 스택 워크트리에서
  `--ff-only`, 머지 커밋의 둘째 부모가 레코드 tip인지 확인. 레코드의 `base`가 스택
  브랜치가 아니면 머지하지 않는다. 로컬 후보를 머지했으면 원격 스택 브랜치를
  fast-forward push로 맞춘다. 어느 경로든 원격 스택 브랜치는 land 뒤 로컬과 같은
  tip이고, landing 레코드의 landed 표시는 로컬 브랜치를 보는 watch가 한다.
- 컷과 이전: `cut`은 원격 스택 브랜치가 컷 tip과 같은지 확인하고 코멘트에
  `<컷 tip> @ <remote>/<세션>-stack`으로 적는다. 메인 런이 master에 착지한 뒤의
  `restack`만 원격 스택 브랜치를 `--force-with-lease=<세션>-stack:<옛 tip>`으로
  다시 쓴다. 열린 자식 PR은 base 이름이 같으므로 그대로 남는다.
- 부모 회차의 PR: 메인 런의 `stack-merge`가 컷 tip을 회차 브랜치에 머지하므로
  부모의 PR(base master)에는 자식들의 머지 커밋이 들어 있다. 리더는 그 PR 하나를
  머지한다.
- 미실측: 이 경로(스택 브랜치로 향하는 PR의 `gh pr merge`, 스택 restack 뒤 열린
  자식 PR)는 실제 원격에서 아직 재지 않았다. 아래 실측은 base가 master 대신 전용
  브랜치였다는 점에서 같은 명령을 다루지만, 스택 브랜치 재작성 뒤의 PR 상태는
  포함하지 않는다.

### 실측 (2026-10-06, 실제 원격 github.ncsoft.com/RnIAgentDev/claunch, base = 전용 브랜치 `cflow2-pr-measure`)

| 항목 | 결과 |
|---|---|
| `--match-head-commit`에 틀린 SHA | 거절(exit 1, `Head branch was modified`) |
| 리뷰 뒤 head에 새 커밋 push, 이전 SHA로 머지 | 거절(같은 문구) |
| 올바른 SHA | 머지됨. merge commit의 부모 = base tip, PR head |
| 충돌하는 PR | 직후 `mergeable` UNKNOWN, 수 초 뒤 CONFLICTING. 머지 거절(`not mergeable`) |
| 새 fetch 뒤 head가 base의 조상인가 | 참 |
| gh 상태별 종료 코드 | 정상 0, 미로그인(`auth status`) 1, 미설치 127 |
| 이미 올린 브랜치를 rewrite한 뒤 일반 push | 거절(exit 1, `non-fast-forward`) |
| `--force-with-lease`(기대값 없음), 추적 ref == 원격 | 강제 갱신됨(exit 0). 명시 refspec push도 `refs/remotes/<remote>/<브랜치>`를 갱신하므로 재요청 경로가 이것이다 |
| `--force-with-lease`, 다른 곳에서 원격이 움직여 추적 ref가 낡음 | 거절(exit 1, `stale info`) |
| 강제 push 직후 `gh pr view --json headRefOid` | 이전 SHA가 남아 있었다. 재조회 필요 |
| `gh pr create`에 없는 base | 거절(exit 1, `Base ref must be a branch`) |
| 같은 head·base로 `gh pr create` 두 번째 | 거절(exit 1, `already exists:` 다음 줄에 기존 PR url) |
| `gh pr list --head <브랜치> --state open` | 기존 PR 번호와 headRefOid를 낸다 |

실패 경로 측정은 PR #3(base `cflow2-pr-measure`, head `s83-prm-3`)에서 했고, 측정 뒤
PR은 닫고 브랜치는 지웠다.

`mergeable`이 UNKNOWN이거나 push 직후 `headRefOid`가 HEAD와 다르면 판정하지 않고 수 초 뒤 다시 조회한다.

리더 쪽 머지(`improv-leader-v2`의 `pr-merge` 절차: `gh pr review`, `gh pr merge
--merge --match-head-commit`, 머지 뒤 fetch·둘째 부모·포함 확인)는 위 표의 명령으로
이루어지지만, **leader-v2 경유 미실측**이다. 리더와 워커가 같은 gh 계정일 때
`gh pr review --approve`·`--request-changes`가 거절되는지(GitHub는 작성자의 approve를
거절한다)도 이 표에 없다. 절차는 그 거절에서 `gh pr review --comment`로 판정을
남기고 판정의 정본을 보드 코멘트로 둔다. leader-v2의 실제 첫 사용에서 확인해 이
표에 행을 더한다.

### 10a.1 PR 제출에서 회차를 끝내기 (auto_merge, claunch-ijkge)

시작 입력 `auto_merge`(bool, 기본 `true`)는 PR을 연 뒤 머지까지 갈지, 제출에서
회차를 끝낼지 정한다. 기본값은 변수 도입 전의 동작(착지 요청 → 상위/리더의 머지
→ landed)이고, `false`가 사용자가 PR을 직접 머지하는 선택 경로다.

| `auto_merge` | PR을 연 뒤 | 이슈 | 회차 결과 |
|---|---|---|---|
| `true`(기본) | 착지 요청(integration-request) → 상위·리더의 머지 → landed | landed에서 닫힌다 | `landed` |
| `false` | 착지 요청을 세우지 않는다. `gh pr merge`도 하지 않는다 | `in_review` + `PR SUBMITTED @ <tip> <url>` 마커 | `pr-submitted` |

- `false`의 판정 자리는 `land`의 `submit` 루프에서 `issue-gate` 뒤,
  `publish`(`pr-publish`)가 끝난 다음이다. `data.landing.medium == 'pr'`이고
  `land`의 `mode`가 `full`일 때만 서고, 로컬 착지와 위임 전용 회차
  (`mode: stack-only`)에는 적용하지 않는다.
- 마커를 쓰는 작업은 `nodes.pr-submitted-mark`다. 대상은 주 이슈와 컬렉션
  `batch`의 실린 이슈 전부이고(주 이슈가 증거 코멘트를 갖고 나머지는
  `batch of <주 이슈>` 한 줄, `batch`는 회차 첫머리의 `batch-clear` 노드가 비우고
  기록자는 `item` 패스의 `commit.issues`다 — claunch-az237.28),
  상태 전이는 `integration-request`가 하던 것과 같다 — 다른 점은 머지가 없다는
  것이다.
- `pr-submitted`는 `land.returns`에 선언된 다섯째 결과다. `worker-round`의 배치
  `try` catch가 `break: batch`로 받으므로 배치를 다시 돌지 않고 wrapup·회차 보고를
  지난다(선언만 하고 catch가 없으면 fail로 탈출해 queue-recheck를 건너뛴다 —
  `blocked`가 그랬던 것과 같은 경로).
- `wrapup`은 이 결과에서 이슈를 닫지 않는다. `settle-check`는 `in_review`이면서
  이 세션이 쓴 `PR SUBMITTED @` 코멘트가 있는 이슈를 정산된 것으로 읽는다 — PR이
  원격에 있으므로 세션이 끝나도 작업이 유실되지 않고, 머지는 세션의 행위가 아니다.
  두 조건이 함께 서지 않는 `in_review`는 지금처럼 미정산이다.
- 머지 뒤에 그 이슈를 닫는 것은 사용자 또는 후속 회차의 몫이다. 마커가 그 줄을
  적으므로(위 요약 코멘트) in_review로 남은 이슈가 잊히지 않는다.
- PR 불가(gh 미설치·미로그인·원격 없음)로 로컬 착지로 내려온 회차는 `land`의
  `local-warning`이 `pr-local-notice`로 사용자에게 경고를 남긴다: 사유, 이 회차가
  로컬 브랜치로만 남는다는 사실, 세션·워크트리 정리나 머신 교체로 커밋이 유실될 수
  있다는 위험, `gh auth login` 뒤 push·PR로 복구하는 방법. `force_pr`·`force_no_pr`로
  사용자가 직접 로컬을 고른 회차는 경고하지 않는다(그 선택은 이미 사람의 것이다).
  보드의 `LANDING MEDIUM: local (PR 불가: <사유>)` 코멘트는 `remote-setup`이 그대로
  남긴다.

## 10b. 리뷰어의 profile·harness (improv-worker-v2, claunch-gqgcz → claunch-cvife.1)

`reviewer-ensure`가 세우는 자식 리뷰어는 기본으로 워커 세션의 profile과 harness를
물려받는다. 라우팅 slot `improv-worker-v2/reviewer`(10f)가 그것을 바꾼다. 순서는
시작 입력 → 설정 페이지 slot 설정 → 내장 기본값(워커의 profile)이다.

| 입력 | 값 | 비었을 때 |
|---|---|---|
| `reviewer_route` | `tier:<id>` 또는 `PROFILE[:HARNESS][@MODEL]` | slot 설정, 그것도 없으면 워커의 profile |

- 옛 입력 `reviewer_profile`·`reviewer_harness`는 claunch-cvife.1에서 이 입력 하나로
  바뀌었다. 옛 이름을 주면 시작·변경 모두 `input 'reviewer_profile' was replaced by
  'reviewer_route' ...`로 거절된다(`cflow2/inputs.RETIRED_INPUTS`). 별칭은 두지 않는다.
- 전달: 워커는 `claunch route-slot resolve improv-worker-v2/reviewer --input
  "${data.inputs.reviewer_route}" --json`의 `selector`를 spawn의 `profile`에, `model`을
  `model`에 넣는다. `selector`가 비면(기본값) `profile`을 보내지 않는다. 종료 코드 1
  (쓸 수 있는 엔트리 없음)이면 리뷰어를 세우지 않고 이슈에 `REVIEWER ROUTE FAILED:
  <사유>`를 남긴다. 종료 코드 2(선언 없음)나 명령이 없으면 profile 없이 세운다.
- 게이트: selector는 모두 `spawn.allow_profile`의 몫이다(`:HARNESS` 포함). 꺼져
  있으면 spawn이 403으로 거절하고, 워커는 profile 없이 다시 세우지 않는다 —
  이슈에 `REVIEWER PROFILE REFUSED: <selector> — <거절 문구>`를 남기고 넘어가며
  peer-review는 형제·조상 리뷰어나 리더에게 간다. `harness` 필드는 spawn이 항상
  거절하므로 쓰지 않는다.
- 기존 리뷰어: 응답자 판정이 0이어도 자식 리뷰어 그룹이 비었고 두 입력 중 하나가
  있으면 자식 리뷰어를 세운다. 형제·조상 리뷰어는 사람이 고른 profile로 서 있지
  않고, peer-review는 자식 리뷰어를 먼저 묻는다.
- 시작 뒤 변경: 이 입력은 `set_by: [user]`다(claunch-gqgcz.1). 사람이 런 도중에
  `claunch cflow2 input --user` 또는 웹 런 페이지의 inputs 편집기로 바꾼다(2.6).
  에이전트는 쓰지 못한다. `reviewer-ensure`가 회차마다 `${data.inputs.reviewer_route}`와 slot 설정을
  읽으므로 새 값은 그 뒤에 세우는 리뷰어부터 적용된다. 이미 살아 있는 자식
  리뷰어는 응답자 판정이 0으로 닿아 그대로 다시 쓰이고, 다른 profile로 바꿔
  세우지 않는다.

## 10b-1. 리뷰 보고 쓰레드 (improv-worker-v2, claunch-ui7wj / claunch-u3hmg)

리뷰어의 판정은 보드 코멘트(`REVIEWED: pass @ <tip>` / `CHANGES REQUESTED @ <tip>:
<무엇을>`)와 `flow_answer`가 정본이다. 그 위에 사용자가 그 판정을 읽는 창을 하나 더
두는 것이 이 기능이다. 두 노드가 자리를 나눈다:

- `review-report-thread` — `submit` seq 안에서 `reviewer-ensure` 바로 뒤,
  `peer-review-loop` 바로 앞. **쓰레드를 열기만 한다**(`thread_open`). 소유자는 워커
  세션이고 제목은 `리뷰 보고 — <주 이슈 id>`다. 이미 열린 쓰레드가 있으면
  (`data.review_thread.thread_id`) 새로 열지 않는다 — 쓰레드는 런 하나에 하나이고
  회차를 넘어 유지된다.
- `review-invite` — `peer-review-loop` **뒤**, `merge-approval` 앞. peer-review 답의
  `by`(응답자 핸들)를 읽어 그 세션을 손님으로 세운다(`thread_invite`).

**초대가 ask 뒤에 서는 이유(claunch-u3hmg).** 초대 대상을 ask 전에 정하려면 추측해야
한다. `reviewer-ensure`는 「질문이 갈 만한 곳」을 재지만 그 답은 `peer-review`가
그룹을 훑은 뒤에야 확정되고, 그룹이 비면 다음 그룹으로 넘어간다. 실측(s7358,
2026-11-16): 16:34:40에 `s6557`을 초대했는데 16:34:47의 ask는 `s6551-rev`에게 갔고,
16:34:58에 두 번째 손님이 붙어 쓰레드에 리뷰어가 둘이 됐다. 지금은 답한 세션 하나만
손님이 된다.

**핸들 대신 세션 이름(claunch-u3hmg).** `thread_invite`는 세션 이름만 받는다 —
`daemon/threads_api.py`의 `known()`이 세션 이름으로 조회하고, 명부의 핸들
(`s6535-rev` 같은 값)을 그대로 넘기면 `no session 's6535-rev' on this daemon` 404가
난다. 그래서 `reviewer-ensure`의 `reviewer` 필드와 `review-invite`가 읽는 값은 둘 다
세션 이름이고, 핸들에서 이름을 얻는 길은 `claunch mesh members <메시>`다. 관계 주석
(`s6535-rev (sibling)`)은 산문에만 적고 필드에는 넣지 않는다.

- 답이 `unanswered`이면(무응답 통과) 초대하지 않고 그 사유를 남긴다 — 다른 세션을
  지어내지 않는다. 같은 런이 회차마다 다시 서므로 **초대 전에 `thread_list`의
  `guests`로 이미 손님인지 확인한다.**
- 결과는 `data.review_thread: {thread_id, reviewer, invited, why}`에 모인다. `thread_id`는
  `review-report-thread`가 bind하는 유일한 값이고(`bind`는 변수를 통째로 바꾸므로
  `review-invite`는 bind하지 않는다 — 덮으면 다음 회차의 ask가 쓰레드 없이 렌더된다),
  `reviewer`·`invited`·`why`의 실제 값은 각 노드의 반환값에 있다. `peer-review` ask의
  「보고 쓰레드」 줄과 리뷰어 스폰 task의 「보고 채널」 절이 그 `thread_id`를 읽는다. 리뷰어는
  질문 직후 초대 블록을 받아 손님이 되고, ① 쓰레드 논의(`thread_reply`) ② 보드 코멘트
  ③ `answer` 순서로 적는다(claunch-kvh4l — 초대는 peer-review ask의 `invite`가 라우팅
  시점에 한다). 보드 코멘트를 답보다 먼저 남기는 순서는 착지 확인 4가 시각으로 짝짓는
  규칙이라 바뀌지 않는다.
- **제약 불변식(사용자 결정, th-885c2d): 손님은 같은 데몬의 세션뿐이다.** `threads/store.py`
  의 저장소가 데몬 한 대의 SQLite 파일이고 `daemon/threads_api.py`의 `h_invite`가
  `known()` 밖의 이름을 404로 거절한다. 원격 편성 리뷰어는 초대할 수 없고, 그것은 결함이
  아니라 이 기능의 제약이다 — 워커는 초대를 포기하고 404 문구를 `why`에 적으며, 리뷰는
  보드 코멘트·`answer` 경로로 계속한다. 원격 리뷰어까지 넓히는 일은 쓰레드 저장소를
  데몬 너머로 넓히는 별개 작업이다.
- 쓰레드를 열지 못해도(도구 없음, 데몬 무응답) 두 노드 모두 `ok`로 끝난다 — 쓰레드 실패가
  리뷰를 막지 않는다. 그 회차는 ask의 「보고 쓰레드」 줄이 값 없이 렌더되고, 리뷰어는
  그 줄을 「쓰레드 없음」으로 읽는다.

## 10c. 난이도에 따른 세션 라우팅 (improv-worker-v2, claunch-yl0to)

시작 입력 `session_routing`(bool, 기본 false, `set_by: [user]`)이 켜지면 각 일감의
구현을 이 세션이 직접 할지, fork한 자식 세션에 맡길지를 정한다. 꺼져 있으면 흐름은
이전과 같고, 추가된 동작은 하나다 — `coding-approval`의 거절(reject)이 `coding-plan`으로
돌아가 계획을 다시 쓴다.

`coding-approval`은 결정 형태의 ask이고 답은 셋이다(claunch-sxdnc):
`approve-once`(이번 일감만 승인, 다음 일감에서 다시 묻는다), `approve-always`(이번
일감을 승인하고 이 런의 이후 일감·회차에서는 묻지 않는다), `reject`(결과 `rejected`,
계획을 다시 쓴다). 두 승인은 결과 `ok`로 끝나 바로 `work`로 간다. item은 게이트의 답을
`$data.coding_approval`(`{decision, reason, by, ask}`)에 묶고, `coding-approval-check`는
`decision`이 `approve-always`이면 두 승인 게이트를 세우지 않는다 — `session_routing`이
꺼져 있으면 `coding-plan`도 건너뛰고, 켜져 있으면 계획의 권장대로 간다. 이 값은 런이
끝날 때까지 유지되며 되돌리는 답은 없다.

| 입력 | 값 | 비었을 때 |
|---|---|---|
| `session_routing` | true/false | false |
| `delegate_route` | `tier:<id>` 또는 `PROFILE[:HARNESS][@MODEL]`(MODEL은 모델 프리셋 `default`/`small`/`large`/`xlarge`/`subagent` 또는 모델 이름) | 라우팅 slot `improv-worker-v2/delegate`의 설정, 그것도 없으면 내장값 `ds4@small` |

- 판정: `session_routing`이 켜지면 `coding-plan`은 `require_coding_approval`과 무관하게
  돌고 `difficulty`(easy/hard), `recommend`(direct/delegate), `why`를 반환한다.
- 게이트: `require_coding_approval`도 켜져 있으면 `coding-approval-routing`이
  `approve-as-planned`/`approve-no-delegate`/`approve-down-delegate`/`approve-always`/`reject`를
  묻는다. 앞의 셋은 이번 일감만의 승인이고, `approve-always`는 계획의 권장대로 가면서
  위의 `coding-approval`과 같이 이후 일감의 게이트를 끈다.
  `approve`는 질문 옵션의 예약어(`cflow2/question.RESERVED_NAMES`)라서
  `approve-as-planned`로 쓴다. 게이트가 꺼져 있으면 계획의 `recommend`대로 간다.
- 기록: 경로가 정해질 때마다 이슈에 `ROUTED: <easy|hard> → <direct|PROFILE:model> — <근거>`
  코멘트를 남긴다.
- 위임(`delegate-work`): 부모의 대화를 fork한 자식을 부모의 워크트리에 세운다
  (`fork: true`, `worktree`·`cwd` 없음, `workflow: oneshot-job-v2`). 자식은 구현, 표적
  테스트, 부모의 회차 브랜치에 직접 커밋까지 하고 mesh로 `DELEGATE DONE` 또는
  `DELEGATE ESCALATE`를 보낸다. 부모는 그동안 파일을 고치지 않고 기다리며, 리뷰와
  착지는 부모가 한다. 살아 있는 stack side 런이 있으면 기존 stacked 경로를 쓴다.
- `delegated-rework-approval`: 입력 변수 없이 항상 사용자 게이트다. 자식이
  escalate하거나 실패했을 때, 부모의 표적 테스트가 실패했을 때, 리뷰가 위임 작업에
  재작업을 요구했을 때 열리고 `rework-direct`/`rework-delegate`/`reject`를 묻는다.
  `reject`는 `coding-plan`으로 돌아간다. `rework-direct` 뒤에는 경로가 direct가 되어
  같은 일감에서 이 게이트가 다시 열리지 않는다.
- 해석: `route-delegate`가 `claunch route-slot resolve improv-worker-v2/delegate --input
  "${data.inputs.delegate_route}" --json`을 부른다(10f). 종료 코드 0이면 그 `selector`와
  `model`로 위임하고, 1·2이거나 명령이 없으면 `ROUTED: ... → direct — 위임 slot 해석
  실패`를 남기고 직접 구현한다.
- 옛 입력 `delegate_profile`·`delegate_model`과 데몬 설정 `daemon.delegate_profile`·
  `daemon.delegate_model`(`claunch daemon config`, Settings의 "Delegated child session"
  카드, `GET/PUT /api/delegate-setting`)은 claunch-cvife.1에서 없어졌다. 옛 입력 이름은
  `delegate_route`를 가리키는 문구로 거절된다. 저장된 옛 설정값의 이전은 10f를 본다.
- 모델 프리셋 해석(`spawn._resolve_model_preset`, 자식 profile 기준):
  - claude: `default`는 `--model`을 붙이지 않는다(profile의 `ANTHROPIC_MODEL`).
    `small`/`large`/`xlarge`는 `haiku`/`opus`/`fable` 별칭이 되어 profile 환경변수로
    풀린다. `subagent`는 profile이 선언한 id, 없으면 `haiku`.
  - codex: codex는 `spec.models`를 읽지 않으므로 profile 공급자가 선언한
    `models.<role>` id를 넣는다. 선언이 없으면 `-c model=small`로 띄우는 대신 거절한다.
- 다른 profile로의 fork: 자식의 config dir에는 부모의 대화가 없으므로 데몬이 spawn
  직전(`manager`의 `make_worktree` 다음)에 `spawn.carry_forked_conversation`으로
  복사한다. claude는 `projects/<cwd>/<id>.jsonl`, codex는 `<CODEX_HOME>/sessions/**`의
  rollout이다. 원본은 그대로 둔다. MCP `spawn` 툴은 이제 `model`·`effort`를
  전달한다(`spawn.allow_args` 게이트).

## 10d. 시뮬레이션 입력 (improv-worker-v2, claunch-qrh0a)

시작 입력 `simulation`(enum `off`/`advisory`/`required`, 기본 `"off"`, `set_by: [user]`)이
회차에서 `sim-run` 절차를 쓰는 강도를 정한다. `off`는 YAML 1.1에서 불리언 false로 읽히므로
선언에서 따옴표로 감싼다.

| 값 | sim-check (full 회차, 코딩 전) | sim-gate (착지 절차 앞) |
|---|---|---|
| `off` | 돌지 않음 | 돌지 않음 |
| `advisory` | 1회 | 돌지 않음 |
| `required` | 1회 | `findings`가 `clear`가 될 때까지 `sim-recheck` (최대 5회) |

- 두 작업 모두 `calls: [sim-run]`으로 동적 호출하고 결과를 `data.sim`에 묶는다.
- `sim-precheck`의 조건은 `advisory`/`required`를 명시한다. 입력이 없는 기존 런의 null 값은
  `off`로 처리된다.
- `sim-recheck`의 `rework`는 batch의 기존 catch(`rework: {continue: batch}`)로 작업부터 다시 돈다.
  `bind`는 outcome과 무관하게 값을 대입하므로 `rework`도 `reason`과 함께 `ok`와 같은 필드를 싣는다.
  그래야 다시 선 `sim-recheck`가 같은 `sim_id`를 이어 받는다.
- 회차에서 `sim-check`가 돌지 않으면 `sim-precheck`의 else가 `sim-idle` 절차로 `data.sim`을
  초기값으로 되돌린다. 회차 중에 `required`로 바뀌어도 앞 회차의 `findings: clear`로 게이트를 통과하지 않는다.
- stack-only 회차에서는 게이트가 막지 않는다. 첫 회차를 착지 절차로 시작하는
  회차(`start_at=landing`, 회차 종류 `land-only`)에서도 마찬가지다 — 두 회차
  종류 모두 `sim-gate`의 조건(`mode == 'full'`)에 들지 않는다.
- 결과 해석과 원천 규칙은 `docs/simulation.md`의 해당 절에 있다.

## 10e. master 직접 작업과 종료 전 closure 대기 (improv-worker-v2, claunch-cetzf.2·claunch-5sryb)

시작 입력 `allow_work_on_main`(bool, 기본 false, `set_by: [user]`)은 이 세션의 작업
위치를 master로 지정한다. 다른 세션(독립 자식, 스택 자식)에는 적용되지 않는다.

- 머지·push 금지(사람이 읽는 규칙 `no-master-merge`와 정적 effect 금지인 조건부
  규칙 `master-merge-effect` — claunch-yzwut가 조건 없는 `spec.invariants`를 이것으로
  옮겼다)는 그대로다.
  그 규칙에 있던 「master 체크아웃에서 커밋 금지」는 조건부 규칙
  `no-master-commit`(`when: $result['branch-setup'].value.mode != 'main'`)으로 분리했다.
- 입력은 branch-setup만 읽는다. 켜져 있으면 조건부 규칙 `branch-on-main`이
  branch-setup에 전달되고, branch-setup은 통합 대상 거부와 공유·메인 체크아웃
  판정을 둘 다 건너뛰고 `mode: main`을 보고한다(꺼져 있으면 `new` 또는 `reuse`).
- 이 판정은 세 노드로 나뉘었다(claunch-fnu6g E, D10): `branch-plan`이 판정하고
  (`fs.read`, 경로 `worktree-create`·`branch-in-place`·`branch-reuse`), 그
  가운데 고른 경로 노드 하나가 실행하며(`worktree-create`는 `git.worktree`,
  나머지 둘은 `git.branch`), `branch-setup`이 결과를 합쳐 예전과 같은 returns
  (`branch`·`base`·`base_hash`·`worktree`·`shared`·`mode`)로 보고한다. 하류
  노드는 지금처럼 `result['branch-setup']`을 읽는다. `branch-plan`의 공유
  판정은 부모 cwd 추론 대신 세션의 작업 위치 기록을 읽는다(D3).
  여기에 `covers`가 더해졌다(claunch-jsnxt): land-only 회차가 함께 싣는 결과
  대기 항목의 branch 목록이고, `branch-plan`·세 경로 노드·`branch-setup`이 모두
  그 칸을 선언한다. 세 경로 노드의 보고 지시와 `done_when`도 그 칸을 열거한다 —
  land-only 회차는 새 브랜치를 파지 않으므로 `branch-reuse`가 정상 경로다.
  `branch-setup`의 프롬프트는 `branch-plan`의 값을 식으로 삽입하고(`${result['branch-plan'].value.covers}`),
  경로 노드의 값이 비어 있지 않으면 그것을 쓴다는 우선순위를 적는다. `wrapup`이
  이 값으로 초록 항목을 `landed`로 정산한다 — 정산을 빠뜨리면 `done` 가드가
  서지 않아 land-round가 기다림 없이 반복된다.
- branch-setup 뒤의 노드는 입력 대신 그 회차의 `mode`를 읽는다. mode가 main이면
  조건부 규칙 `work-on-main`이 delegate-work·commit·main-landed·wrapup에 전달되고,
  아니면 `no-master-commit`이 commit부터 wrapup까지에 전달된다. commit·stack-round·
  delegate-work의 본문도 이 `mode`를 읽는다. 위임 fork 자식은 부모와 같은
  디렉터리에서 일한다.
- `land` 절차의 첫 문장 `main-gate`는 `mode == 'main'`인 회차에서 `main-landed`
  (master 커밋 해시 확인) 뒤 `landed`를 반환한다. rebase·리뷰·착지 요청·PR·push는
  돌지 않고, wrapup은 그 해시로 이슈를 닫는다. `land(mode=stack-only)`는 이
  갈래에 들지 않는다. stack-only 회차는 branch-setup을 돌지 않아 `mode`가 앞
  회차 값으로 남고, 그 회차가 할 일은 자식 스택의 착지(stack-landing)이기
  때문이다(리뷰 CHANGES REQUESTED @ ea06fa49).
- 회차 도중 사람이 입력을 바꿔도 그 회차의 착지 경로와 규칙 문구는 바뀌지 않는다.
  바뀐 값은 다음 회차의 branch-setup부터 적용된다. 착지 시점에 입력을 읽으면
  피처 브랜치를 판 뒤 입력을 켠 회차가 착지 요청 없이 이슈를 닫는다(리뷰
  CHANGES REQUESTED @ 347ff9c8).

시작 입력 `require_plan_closure`(bool, 기본 false, `set_by: [user]`)는 `settle`
앞의 `closure-gate`가 읽는다. 두 갈래 모두 probe는 `claunch gate plan-waiting`이다.

| 값 | 대기 | 만료·판정 불가 |
|---|---|---|
| true | `closure-wait`, `seconds` 없음 | 판정 불가 세 번이면 `plan-wait-unclear`(사람이 계속 기다림·진행을 고른다) |
| false | `closure-gate-precheck`가 게이트 probe를 한 번 잰다(창 10초, `--all-user`). 0(남은 것이 없거나 전부 사용자 몫)이면 경주를 세우지 않고 정산으로 간다. 1(세션 몫 행이 남음)이거나 판정 불가면 `closure-race`(`concurrent`, `settle: race`): `closure-wait-timed`(`seconds` 없음, `--all-user`)와 pause/skip/reject 질문 `closure-choice`가 같은 300초 창(`closure-choice-deadline`) 안에서 함께 선다 | 남은 것이 없거나 전부 사용자 몫이 되면 probe 갈래가 먼저 끝나 질문을 닫고 정산으로 진행한다. 300초 동안 답도 해소도 없으면 skip과 같이 정산으로 진행한다. 판정 불가 세 번이면 probe 갈래는 `closure-probe-unclear`로 창이 닫힐 때까지 서 있고 질문은 열린 채 남는다 |

false 갈래는 60초 대기 뒤 300초 질문으로 이어지는 두 단계였다(claunch-umf88.1). 사용자 지시
(2026-11-16, claunch-kjh99.2)로 300초 창 하나로 합쳤다. 기한은 바깥 `timeout`의 300초 하나다. 질문 카드의 마감(`enclosing_deadline`)이 이것이고, `wait`에는
`seconds`를 두지 않는다 — plan 대기 카드의 gate timer(claunch-kjh99.1)와 TIMERS 줄
(`run_timers`)은 `seconds`가 있는 wait에 마감을 싣기 때문에 두면 실제 마감과 다른 타이머가 선다. `closure-probe-unclear`는 늘 거짓인
`until`로 경주가 취소될 때까지 선다(claunch-kjh99.4). 질문의 답 가운데 pause와 reject는 `raise`로
창 밖의 `catch`에 가므로 pause의 기한 없는 대기는 창이 닫혀도 끊기지 않는다.

프리체크(`closure-gate-precheck`, claunch-umf88.2)는 미결 0인 회차에 질문이 서지 않게 한다.
종전에는 질문 작업이 경주 진입 즉시 서서, probe의 첫 tick이 에이전트의 보고보다 먼저일 때만
질문이 게시되지 않았다(claunch-kjh99.3). 이제 경주 전에 게이트 probe를 한 번 재고, 0이면 경주를
건너뛰어 정산으로 간다. 1과 판정 불가는 경주로 가므로 판정 불가일 때도 질문이 선다. 창(10초)은
`wait`이 exit 1에서 스스로 끝나지 않는 것을 `else`의 `raise`로 경주에 넘기는 자리이고, probe는
대기 진입과 같은 `wait_tick` 안에서 측정되므로 이 창은 「미결 있음」 갈래의 지연이다.

프리체크와 경주의 probe는 `--all-user`를 단다(claunch-az237.31). 이 판정은 「사용자가 계획에
빚이 있는가」(0/1)가 아니라 「남은 것이 사용자 것 아닌가」를 답한다: 0은 남은 blocker가 없거나
모두 `who: user`이고, 1은 세션 몫 행(`step` 미완, 실패한 verify, 사용자가 `here`/`issue`로 남긴
followup)이 남았다. `plan/store.summarize()`의 `waiting`은 사용자 행만 세므로 이 둘을 구별하지
못한다. 남은 것이 전부 사용자 몫이면 계획 패널이 이미 그 사람에게 묻고 있어, pause/skip/reject
질문을 따로 5분 세우지 않는다. 판정 불가는 0으로 접지 않고 경주로 보낸다. 이 생략으로 그
회차에서는 pause(기한 없이 더 기다림)와 reject(계획 감사 거부)를 고를 자리가 없어지고, 대체
경로는 계획 패널의 항목 판정과 end-decision 계열(hold·new-task)이다. `require_plan_closure=true`
갈래의 `closure-watch`와 pause 뒤의 `closure-pause-wait`는 종전 판정(`--all-user` 없음)이다 —
그 둘은 사용자 몫 항목이 해소될 때까지 기다리는 것이 뜻이다.

## 10e-1. 일부만 끝난 work, 버린 PR, 손으로 연 PR (improv-worker-v2, claunch-az237.13)

착지 경로가 work 보고만 보고 판정하던 세 자리를 막는다.

- **일부만 끝난 work.** improv-work-v2가 결과 `partial`(files, summary, tried,
  remaining, waiting_on)을 낸다. implement와 slice-merge가 커밋을 남겼지만 범위를 이
  회차에 끝낼 수 없을 때 낸다. 커밋이 없으면 지금처럼 `fail`이다. 부르는 자리(item의
  `work-run`)는 partial을 `work-followup`으로 보낸다. 이 노드는 남은 범위를 회차 이슈의
  자식 이슈로 만들어 이 세션에 배정하고 `PARTIAL:` 코멘트를 남긴다(사용자 결정 d1 ①).
  그다음 test-decision부터 정상 경로를 지난다.
- **커밋을 남긴 fail.** work 직전에 `work-base` 대기가
  `claunch gate abandoned-pr --record-head`로 HEAD를 기록한다(출력은 줄바꿈 없는 SHA다.
  대기는 stdout을 그대로 보관한다). work가 fail로 끝나면 `work-salvage`가
  `<그 SHA>..HEAD`만 센다. 1 이상이면 work_report 모양의 값으로 `work-followup`과 같은
  경로를 탄다. 0이면 `empty`이고 fail이 지금처럼 올라간다. merge-base..HEAD는 세지 않는다.
  앞 회차가 남긴 커밋(tests-pending의 draft PR, rebase 뒤 아직 착지하지 않은 커밋)을
  이번 work의 커밋으로 세게 되기 때문이다. HEAD를 기록하지 못했으면(판정 불가 3회)
  work를 막지 않는다. 그때 salvage는 셀 기준이 없으므로 empty로 보고한다.
- **버린 PR.** batch 안 `land` 바로 앞의 `abandoned-gate`가 PR 착지
  (`$data.landing.medium == 'pr'`)에서만 `claunch gate abandoned-pr`를 잰다
  (`src/claude_launcher/gates/abandoned_pr.py`). 판정은 커밋 집합 규칙이다. 머지 없이
  닫힌 PR의 head가 merge-base..HEAD 안에 있는지 본다.
  - head가 tip이면 `verdict: skip`이다. `abandoned-skip`이 `HOLD: abandoned PR` 코멘트를
    남기고 batch를 끝낸다.
  - head가 범위 안이고 그 위에 커밋이 있으면 `verdict: confirm`이다. 새로 연 PR이 그 head
    위에 있어도, revert 커밋을 얹었어도 같다(revert는 원 커밋을 범위에서 빼지 않는다).
    판정은 `abandoned-confirm`에서 사람이 한다. 거절하면 skip과 같다.
  - 그 밖은 `verdict: land`이다. rebase로 닫힌 커밋을 뺀 경우도 여기에 든다.
  - 모든 판정은 exit 0이고 첫 줄에 판정을 적는다. 대기는 exit 1을 「아직」으로 읽으므로
    exit 1은 쓰지 않는다. gh를 읽지 못하면 exit 2이고, 30초 간격으로 세 번 잰 뒤
    `abandoned-unclear`가 다른 문구로 묻는다.
- **손으로 연 PR.** settle-check의 둘째 예외(`PR SUBMITTED @` 마커가 있는 in_review
  이슈)에 조건을 하나 더한다. 그 마커의 PR이 이 런의 `prs` 컬렉션에 있어야 한다. 착지
  절차의 pr-open이 연 PR만 `prs`에 실린다. 착지 절차 밖에서 손으로 연 PR(사례 PR #1380)과
  이전 런의 PR은 미정산으로 남는다.

## 10f. 라우팅 slot (claunch-cvife.1)

워크플로가 자식 세션을 세우는 자리를 최상위 `routing_slots:`에 선언하면, 그 자리의
profile을 설정 페이지에서 정하고 런 시작 입력으로 덮을 수 있다. slot id는
`<workflow>/<slot>`이다. 선언된 slot:

| slot | 사용처 | 시작 입력 | 내장 기본값 |
|---|---|---|---|
| `improv-worker-v2/delegate` | `route-delegate` → `delegate-work` 위임 fork | `delegate_route` | `ds4@small` |
| `improv-worker-v2/reviewer` | `reviewer-ensure`의 자식 리뷰어 | `reviewer_route` | 워커의 profile `@large` |
| `improv-worker-v2/design` | 워커가 세우는 하위 워커 — 정말 어려운 설계·Decision 일감(10g, claunch-day9l) | 없음 | 워커의 profile `@large` |
| `improv-worker-v2/hard` | 워커가 세우는 하위 워커 — 다소 어려운 과제(10g, claunch-day9l) | 없음 | 워커의 profile `@medium` |
| `improv-worker-v2/easy` | 워커가 세우는 하위 워커 — 쉬운 과제(10g, claunch-day9l) | 없음 | 워커의 profile `@small` |

`improv-worker-v2`의 `design`·`hard`·`easy`는 `improv-coordinator-v2`의 같은 이름 slot과 id가
다르다(`<workflow>/<slot>`의 앞부분이 다르다). 설정 페이지 Routing slots에는 두 벌이 따로
보이고 따로 저장된다 — 조율자가 세우는 멤버 워커와 워커가 세우는 하위 워커는 다른 자리다.

`improv-worker-v2/report`(회차 보고서의 session 자식, claunch-h6qjq)는 claunch-1uvx5.6에서
없어졌다. 회차 보고서는 forkable procedure `improv-round-report-v2`를 엔진이 `invoke`로
부르고, 드라이버의 quick-fork가 드라이버의 대화와 모델로 쓴다(2.17). 그 slot에 남은
설정 값은 읽히지 않는다.

선언(`cflow2/frontend._routing_slots`):

```yaml
routing_slots:
  delegate:
    label: 위임 자식            # 필수
    help: ...                   # 선택
    input: delegate_route       # 선택. 선언된 string 입력이어야 한다
    model: true                 # 선택(기본 true). false면 카드의 profile 모드에 모델 칸이 없다
    default: {profile: ds4, model: small}   # 'session'(기본) 또는 {profile?, model?, harness?}
```

- 태스크 키 `routing_slot: <slot>`(claunch-h6qjq): `executor: session`인 태스크에만 쓸 수 있고,
  이름은 같은 파일의 `routing_slots:`에 선언돼 있어야 한다(컴파일 오류). 데몬이 그
  태스크의 자식을 세울 때 slot을 해석해(`daemon/cflow2_exec.slot_route`) profile과
  model을 스폰 바디에 싣는다. 해석이 실패하면 세션을 세우지 않고 위임을 reroute하며
  저널 `fallback` 이벤트의 `cause`에 사유를 남긴다.
- 순서: 런 시작 입력 → 설정 페이지 slot 설정 → 선언의 `default`. `default: session`은
  profile을 넘기지 않는다(세우는 세션의 profile).
- `default` 매핑에서 `profile`은 생략할 수 있다(claunch-diyqv). 그러면 세우는 세션의
  profile을 그대로 쓰고 적힌 `model` 등급만 얹는다 — improv-worker-v2의 reviewer가
  `{model: large}`로 그 형태를 쓴다. `resolve`는 그 형태를 `mode: session`,
  `profile: ""`, `model: <등급>`으로 답하므로, 소비자는 `selector`가 비어도 `model`을
  스폰에 실어야 한다. `profile`도 `model`도 없는 매핑(`{}`)과 `profile` 없이
  `harness`만 적은 매핑은 거절한다 — 전자는 아무것도 말하지 않고 후자는 profile의
  성질을 profile 없이 지정한다.
- 설정(최상위 `routing_slots:` 블록, `{version, slots, cursors}`)의 모드:
  - `profile`: 엔트리 하나(`{profile, model?, harness?}`).
  - `session`(claunch-zys4q): `{mode: session, model: <역할 단어>}`. 세우는 세션의
    profile을 그대로 쓰고 모델 역할 하나만 고정한다 — 선언의 `default: {model: large}`
    (claunch-diyqv)와 같은 형태를 설정으로도 쓸 수 있게 한 것이다. 해석은
    `source=setting`, `mode=session`, `selector=""`, `model=<단어>`로 답하므로
    소비자는 `selector`가 비어도 `model`을 스폰에 실어야 한다. profile을 이름하지
    않으므로 저장 시 검사하는 것은 단어가 `provider_spec.MODEL_ROLES`인지뿐이고,
    실제 id는 자식 스폰이 자식 profile의 표로 해석한다(`spawn._resolve_model_preset`)
    — 그 profile이 선언하지 않은 역할이면 스폰 때 거절된다(claunch-61vj3).
    `profile`·`harness`를 함께 주면 거절하고, 저장된 단어가 역할이 아니면 해석이
    사유와 함께 실패한다. 카드는 `model: false`로 선언된 slot에 이 선택지를 내지
    않는다(그 선언은 모델을 정하지 않는 자리다).
  - `tier`(수동 티어): slot이 자기 엔트리 목록과 `active`, 전략을 갖는다.
  - `inherit`(티어 상속): 전역 `model_tiers`의 티어 id 하나와 전략만 갖는다. 엔트리와
    `active`는 그 티어의 것을 읽으므로 전역 티어를 고치면 slot이 따라간다.
- 전략: `manual`(active 엔트리), `rotation`(커서부터 차례로, 커서는 `cursors`에
  `<slot>` 또는 `<slot>|tier:<id>` 키로 저장), `random`. usage-min·usage-max는 없다.
- 필터: 모든 전략이 먼저 쓸 수 없는 엔트리를 뺀다. 쓸 수 없는 엔트리는 (1)
  `model_tiers._check_entry`가 거절하는 엔트리, (2) quota 리더가 있고
  `profile_usage.peek`(캐시만 읽는다, provider 호출 없음)의 마지막 측정에 소진된
  창(`usage._window_spent`: 100% 이상, 소진 상태, 남은 금액 0 이하)이 있는 엔트리다.
  `resets_at`이 이미 지난 창은 소진으로 보지 않는다. quota를 읽을 수 없는 엔트리는
  쓸 수 있는 것으로 본다. `manual`에서 active 엔트리가 쓸 수 없으면 실패한다(다른
  엔트리로 넘어가지 않는다). 남은 엔트리가 없으면 실패하고 엔트리별 사유를 `skipped`와
  `error`에 남긴다.
- 시작 입력 `tier:<id>`는 그 전역 티어를 slot 설정의 전략으로(설정이 없거나 profile
  모드면 `manual`) 고른다. `PROFILE[:HARNESS][@MODEL]`은 그 조합 하나이고, 띄울 수
  있는지만 검사한다. profile 모드도 같다(고를 엔트리가 하나라 quota 필터를 쓰지 않는다).
- 티어 이름 변경: 모델 티어 카드의 PUT이 `renames: {old: new}`를 싣고
  `model_tiers.save(renames=)`가 같은 저장에서 inherit slot의 티어와 커서 키를 옮긴다.
  `model_tiers.references()`는 inherit slot마다 `{kind: 'slot', name: <slot id>, where:
  <전략>}` 행을 더하고, 카드는 이름 변경에 "따라간다", 삭제에 "아무것도 풀리지 않는다"고
  경고한다.
- API·UI: `GET /api/routing-slots`(선언된 slot마다 설정과 지금 해석 결과 `preview`,
  선언이 없어진 설정은 `undeclared: true`로), `PUT /api/routing-slots`(`{slots: {id:
  setting|null}}`, 전체 교체, 거절은 400과 slot·사유). Settings의 Routing slots 카드가
  이것을 쓴다.
- CLI: `claunch route-slot list [--json]`, `claunch route-slot resolve SLOT [--input V]
  [--json] [--dry-run]`. resolve의 종료 코드는 0(해석됨), 1(쓸 엔트리 없음·잘못된 값),
  2(선언되지 않은 slot)다. `--dry-run`은 rotation 커서를 옮기지 않는다.
- 옛 설정의 이전: `daemon.delegate_profile`·`daemon.delegate_model`이 저장 파일에
  남아 있으면 `GET /api/routing-slots`나 `claunch route-slot`이 처음 읽을 때 한 번
  (`routing_slots.migrate_once`) `improv-worker-v2/delegate`의 profile 모드 설정으로
  옮기고 옛 키를 지운다. model만 있으면 profile은 `ds4`로 채운다. slot에 이미 설정이
  있으면 그 설정을 두고 옛 키만 지운다. 값은 검증 없이 옮기므로, 없어진 profile은
  카드의 preview 오류로 보인다.

## 10g. 난이도별 자식 생성 — improv-coordinator-v2·improv-coordinator-picker-v2·improv-worker-v2 (claunch-az237.17, claunch-day9l)

자식 워커를 세우는 자리가 셋으로 갈린다. 일감마다 부르는 쪽이 난이도를 고르고, 그
이름의 slot이 자식의 profile·모델을 정한다. 세 slot은 10f의 선언·설정·API를 그대로
쓰므로 설정 페이지 Routing slots에 추가 UI 없이 나타난다. 절차 `improv-child-spawn-v2`
하나가 조율자 둘과 워커, 마일스톤 스케줄러(claunch-zcimd)가 쓴다 — 어느 워크플로의 slot인지는 `slot_owner`
파라미터가 정한다.

| slot | 뜻 | 내장 기본값 |
|---|---|---|
| `improv-coordinator-v2/design` | 정말 어려운 설계·Decision 과제 | 조율자의 profile `@large` |
| `improv-coordinator-v2/hard` | 다소 어려운 과제 | 조율자의 profile `@medium` |
| `improv-coordinator-v2/easy` | 쉬운 과제 | 조율자의 profile `@small` |
| `improv-worker-v2/design` | 정말 어려운 설계·Decision 과제 | 워커의 profile `@large` |
| `improv-worker-v2/hard` | 다소 어려운 과제 | 워커의 profile `@medium` |
| `improv-worker-v2/easy` | 쉬운 과제 | 워커의 profile `@small` |
| `improv-coordinator-picker-v2/design` | 정말 어려운 설계·Decision 과제 | 조율자의 profile `@large` |
| `improv-coordinator-picker-v2/hard` | 다소 어려운 과제 | 조율자의 profile `@medium` |
| `improv-coordinator-picker-v2/easy` | 쉬운 과제 | 조율자의 profile `@small` |
| `milestone-scheduler-v2/design` | 일회성 조사 자식 — 정말 어려운 설계·Decision 조사(claunch-zcimd) | 스케줄러의 profile `@large` |
| `milestone-scheduler-v2/hard` | 일회성 조사 자식 — 다소 어려운 조사 | 스케줄러의 profile `@medium` |
| `milestone-scheduler-v2/easy` | 일회성 조사 자식 — 쉬운 조사 | 스케줄러의 profile `@small` |

- 선언은 각 워크플로 yaml의 `routing_slots:`다(`improv-coordinator-v2.yaml`,
  `improv-worker-v2.yaml`, `improv-coordinator-picker-v2.yaml`). 시작 입력은 두지 않는다 —
  어느 slot을 쓸지는 런 시작
  입력이 아니라 일감마다의 난이도 판정이 정한다. 세 워크플로의 같은 이름 slot은 id가
  다르므로 설정 값이 공유되지 않는다.
- 자식 생성은 sub procedure **`improv-child-spawn-v2`**(`kind: procedure`) 하나에 있다.
  `forkable`은 두지 않는다 — 이 절차가 세운 자식의 부모는 부르는 세션이어야 하고,
  quick-fork 사본이 부르면 자식의 부모가 사본이 되어 callee가 끝날 때 자식의 게이트
  (parent-plan-accept·end-decision·peer-review)가 부모에게 오지 않는다. 그래서 부르는
  쪽도 `fork_calls`를 두지 않고 inline으로 진행한다. spawn 지시 산문은 부르는 노드에
  두지 않는다.
- procedure의 파라미터: `board`·`issue`·`difficulty`·`relation`(필수)와
  `slot_owner`(기본 `improv-coordinator-v2`)·`stack`(기본 `""`)·`round_mode`(기본 `auto`).
  - `slot_owner` — 난이도 slot을 소유한 워크플로. resolve는 `<slot_owner>/<difficulty>`로
    부른다. 값을 넘기지 않는 호출자(`improv-coordinator-v2`의 `assign`)는 조율자 slot을
    쓴다. `improv-coordinator-picker-v2`의 `assign`은 자기 이름을 넘긴다(claunch-day9l.1).
  - `stack` — 워커가 stacked 하위 워커를 세울 때만 주는 스택 브랜치 이름. 비어 있으면
    independent 자식(체크아웃이 트렁크에서 잘리고 착지 요청이 리더 착지 큐로 간다).
    주면 spawn에 `rebase_onto: <stack>`을 실어 스택 위에서 자르고, task에 기준 브랜치
    세 줄(기준 브랜치 `@ <tip>`, 통합 대상, 완료 보고·착지 요청 수신자 = 나)을 적는다.
  - `round_mode` — 자식 런의 시작 입력 `round_mode`. `auto`면 싣지 않고(자식 런이 목표
    수립 뒤 정한다), 그 밖의 값이면 `cflow_inputs`에 함께 싣는다. 마일스톤 스케줄러의
    일회성 자식은 `investigation`을 준다 — 첫 회차가 브랜치·커밋·착지 없이 ANSWER
    코멘트로 끝나는 조사 회차로 고정된다(claunch-zcimd).
- procedure의 노드 둘:
  - `route` — `claunch route-slot resolve <slot_owner>/<난이도> --json`을 실행해
    `selector`(profile)·`model`·`source`·`skipped`를 보고한다. 값은 프롬프트가
    `${data.child_route.*}`로 다음 노드에 넘기므로 에이전트가 모델 이름을 기억해
    붙이지 않는다.
  - `spawn` — 그 값으로 MCP `spawn`을 부르고(`profile`·`model`, `workflow:
    improv-worker-v2`, `role: worker`, `cflow_inputs: {issue, relation}`(`round_mode`가 auto가 아니면 그 값도), `stack`이
    있으면 `rebase_onto`와 기준 세 줄 task, 세션 접두사 worktree), ASSIGN 코멘트에
    `난이도 → slot(<slot_owner>/<난이도>) → profile·model → relation → 근거`를
    남기고, `[claunch spawn-request <id>]` 승인 대기와 착지 간선 확인을 마친다.
- 부르는 쪽:
  - **improv-coordinator-v2** — `coordinate-issue`의 `assign` 작업은 판단만 한다:
    재사용/신규, 난이도(design|hard|easy), relation(independent|stacked). 새 자식이면
    `flow_call {board, issue, difficulty, relation}`로 procedure를 부르고(`slot_owner`
    생략 → 조율자 slot) 그 `owner`·`evidence`를 자기 보고로 옮긴다.
  - **improv-coordinator-picker-v2** (claunch-day9l.1) — `assign`은 판단이
    `improv-coordinator-v2`와 같고, procedure를 부를 때
    `slot_owner: improv-coordinator-picker-v2`를 함께 넘긴다. 이 워크플로도
    `routing_slots:`에 design·hard·easy를 자기 이름으로 선언하므로, 자식의 profile·모델은
    `improv-coordinator-picker-v2/<난이도>`가 정한다. 이 값을 넘기지 않으면 procedure가
    기본값인 조율자 slot을 읽어 이 워크플로의 slot 설정은 적용되지 않는다.
  - **improv-worker-v2** (claunch-day9l) — 워커가 하위 워커를 세우는 두 지점이 같은
    procedure를 `slot_owner: improv-worker-v2`로 부른다.
    1. `improv-work-v2`의 `implement` — 회차 도중 네 조건(브랜치·영역 불겹침, 규격
       확정, 컨텍스트 불필요, 착지 전 완료 크기)을 만족하는 위임. 관계는 그 노드의
       기준대로 정하고(아직 master에 없는 코드가 필요하면 stacked), stacked면
       `stack: "<세션>-stack"`을 함께 준다(stack side 런을 먼저 세운 뒤).
    2. `improv-worker-v2`의 `wrapup` — 생성 이슈 정산의 **spawn** 갈래에서 살아 있는
       자식에게 넘길 수 없고 위임 조건을 만족하는 이슈. `relation: independent`.
    두 노드 모두 `calls: [improv-child-spawn-v2]`이고 `fork_calls`는 두지 않는다.
    돌아온 `owner`를 자식으로 쓰고, fail이면 그 이슈는 wrapup의 self/pool 갈래로 간다.
    난이도는 호출하는 쪽이 이슈 규격을 보고 셋 중 하나 고르고 근거를 한 줄 남긴다.
  - **milestone-scheduler-v2** (claunch-zcimd) — 범위에 속하지 않는 조사 일감마다
    group `one-off`의 멤버 procedure **`improv-child-tend-v2`**를 연다. 그 `spawn-child`
    작업이 이 procedure를 `slot_owner: milestone-scheduler-v2`, `relation: independent`,
    `round_mode: investigation`으로 부르고, `tend` 작업이 자식의 계획 승인·종료 질문에
    답한다(종료 질문의 end는 이슈에 ANSWER 코멘트가 있을 때만). 세부는
    docs/milestone.md 14절.
- 해석 실패(종료 1·2, 명령 없음)의 처리: **profile은 빼고 model은 그 난이도의 기본
  등급**(design=large, hard=medium, easy=small)으로 세운다. model을 비운 spawn은
  데몬이 사람 승인 대기로 보내고 무응답이면 취소하므로(`daemon/spawn_gate.expire`가
  `permission_reason`이 있으면 `EXPIRED`로 끝낸다) 비우는 것이 곧 실패다. 이슈에는
  `ROUTED: <slot_owner>/<난이도> 해석 실패 → 기본 등급 <tier>: <이유>`를
  남긴다. 같은 태도가 10c의 `route-delegate`(해석 실패 → direct)에 이미 있다.
- 모델 등급: `daemon/api._spawn_model_permission`은 `small`·`medium`·`large`를 명시
  프리셋으로 승인 없이 통과시킨다. MCP `spawn` 도구 설명·`spawn.model_rule`·
  `spawn_gate.model_retry_hint`·설치되는 메시 스킬·`child-agents` 팩의 예시도 세 등급을
  모두 말한다(claunch-az237.17.1).
- 재사용 경로는 바뀌지 않는다. 조율자 쪽에서는 살아 있는 자식의 end-decision·
  release-decision에 new-task로 답하는 것(`assign`이 `relation:` 줄을 답에 넣을 뿐
  profile은 바꾸지 않는다), 워커 쪽에서는 wrapup 정산의 **spawn** 갈래가 살아 있는
  자식에게 `--assignee`로 넘기는 것이다. 둘 다 procedure를 부르지 않는다.
- 워커가 이 procedure를 부르지 않는 자리 둘: `route-delegate`의 fork 위임
  (10c — `oneshot-job-v2`를 도는 fork 자식, `improv-worker-v2/delegate` slot)과
  `reviewer-ensure`의 자식 리뷰어(10b — role reviewer). `found-issue`의
  `found-handoff`(범위 밖 발견을 quick-fork 멤버가 넘기는 경로)도 그대로다 — 멤버는
  quick-fork 사본이라 위의 부모 문제에 해당한다.

## 11. 단계

| 단계 | 내용 |
|---|---|
| 1 | IR, 표면 문법 컴파일러, 식 해석기, 정적 명세 검사, capability 합성과 fallback 계획 |
| 2 | 런타임(상태, advance, 저널), MCP 툴, CLI |
| 3 | 실행 주체: inline, subagent, session (headless는 claunch-xjbrh에서 제거) |
| 4 | 데몬 연동(대기 probe, timer, 실행 시간 모니터, session 자식), API, 웹 화면 |
| 5 | `improv-worker-v2` 정의, v1 deprecated 표시 |


### 리더의 로컬 master 앞섬 처리 (`improv-leader-v2`, claunch-0qg16)

다른 세션이 착지 요청 없이 로컬 master에 커밋하면 `master...origin/master`가
`N 0`(로컬만 앞섬)이 된다. 2026-11-12 라운드 704에서 이 상태(22커밋)가 착지 3건을 약
9시간 보류시켰다. 이제 `standby`의 `integrate`를 고르면 `integrate-preflight` 앞에서
다음이 돈다.

| 단계 | 내용 |
|---|---|
| `ahead-check` | `tools/sync_local_master.py --check`가 fetch 뒤 `master...<remote>/master`를 잰다. push하지 않는다. `0 0`은 무동작, `0 M`은 `git fetch <remote> master:master`로 로컬 master만 따라간다(체크아웃 전환 없음). 결과 state는 `level` 또는 `ahead` |
| `ahead-approval` | `ahead`일 때만 선다. `chooser: [user, parent]`, 감싸는 `timeout`(300초). 게이트가 서면 리더가 `flow_nudge`를 1회 보낸다. 300초 안에 응답이 없으면 승인으로 간주한다 |
| `ahead-push` | `--push`가 다시 재고 `git push <remote> master:refs/heads/master`를 fast-forward만 실행한다(`--force` 금지). 앞선 커밋 목록과 `Claunch-Session`별 건수를 첫 후보 이슈에 `AHEAD-PUSH:` 코멘트로 남긴다 |

- 승인 후에는 같은 회차에서 `integrate-preflight`가 이어진다. `reject`를 고르면 push하지
  않고 관제 대기로 돌아간다.
- 갈라짐(`N M`), PR-only 관리 대상(`pr_only=true`), 정책 조회 실패, git 실패는 타임아웃
  승인 대상이 아니다. 스크립트가 push 없이 종료 코드 1·2·3으로 끝나고 `ahead-check`가
  결과 `hold`로 보고하며 리더가 `emergency_nudge`로 사용자에게 알린다. PR-only 정책이 직접
  push보다 우선한다.
- push가 거절되면(`push-rejected`) `ahead-push`는 결과 `stopped`로 끝난다. 강제하지
  않고 사용자에게 알린다.
- 기한 300초는 정의의 `timeout.seconds` 상수 하나다(사람 게이트를 감싸는 `timeout`
  노드 배치, 2.13). 입력으로 바꾸는 경로는 없다.

### 리더의 비상 병합 (`improv-leader-v2`, claunch-fg985)

사용자가 정규 절차(트레인 접두·스윕 admission·영수증) 없이 요청 PR을 바로 병합하게 하는
스위치다. 2026-11-30 r203 abort 뒤 PR 13건을 런 밖에서 병합하자 착지 큐 행이 `requested`로
남았고(런이 aborted라 데몬 watch가 그 큐를 재지 않는다), 이 절차는 런을 끝내지 않고 같은 일을
한다.

- 스위치는 시작 입력 `emergency_merge`(bool, `set_by: [user]`)다. 옵션 단위 `chooser`가
  없고 `standby`는 `integrate`의 `interval` 때문에 `chooser: agent`여야 하므로, 「사용자만
  고른다」를 이 입력이 정한다. 에이전트는 이 값을 쓸 수 없다(MCP 경로 없음).
  - 켜기: 런 페이지 inputs의 「비상 병합」, 또는 사용자 셸에서
    `claunch cflow2 input emergency_merge true --user -t <리더 세션>`
  - 끄기: 같은 체크박스, 또는 `claunch cflow2 input emergency_merge false --user -t <리더 세션>`

| 단계 | 내용 |
|---|---|
| `standby`의 `emergency-merge` | `when: $data.inputs.emergency_merge == true`. 켜져 있으면 리더가 다른 옵션보다 먼저 고른다 |
| `emergency-loop` | `while: $data.inputs.emergency_merge == true`. 끄면 루프가 끝나고 `standby`로 돌아간다. 런은 계속된다 |
| `emergency-merge` | 한 회전: requested·deferred 행과 열린 PR(1700번 이상) 대조, `headRefOid == tip`이고 MERGEABLE일 때만 `gh pr merge --merge --match-head-commit <tip>`, 어긋나면 deferred와 요청자 통지, 충돌은 `--force-with-lease=<branch>:<tip>` rebase 또는 반송, 양 부모·트리 검증, `git merge --ff-only origin/master`, `claunch delayed-sweep enqueue`, landed 확인, `landing: landed`·`LANDED:` 코멘트 |
| `emergency-idle` | `wait until`: 스위치가 꺼지거나 requested 행이 생기면 끝난다. 아니면 600초 뒤 다음 회전 |

- `landed`를 쓰는 것은 데몬 둘뿐이다(`landing-queue`의 `set.landed: [daemon]`): 데몬의 watch가
  tip이 base에 들어갔는지 재서 쓰고, landing_audit 클록(`daemon/landing_audit_clock.py`)이
  자기 PR이 이미 병합된 행을 쓴다 — 감사 보고의 `row_stale_closed` 가운데 `label: merged`인
  행만 `landed`로 옮기고, `closed`·`cannot_tell`·`row_stale_base`는 보고만 한다. 회전은 병합 뒤
  그 전이를 확인하고 손으로 쓰지 않는다.
- landing_audit 클록은 300초마다 이 데몬이 구동하는 리더 런(`improv-leader-v2`)마다
  `landing_audit.audit()`을 in-process로 돌린다. 행이 없는 열린 PR(`row_missing`, 읽는 스코프가
  전부 읽혔을 때만)은 `pr-<번호>` 키의 requested 행으로 넣는다 — `pr_number`·`branch`(headRefName)·
  `tip`(headRefOid)·`base`를 싣고, 같은 `pr_number`를 이미 이름하는 행이 있으면 넣지 않는다.
  행 삽입은 `daemon.landing_audit_enqueue`(기본 **off**)로 게이트하고, 스윕 창이 잡혀 있으면
  패스를 건너뛴다. 판정과 머지는 하지 않는다 — 감사의 보고 전용 성질 그대로다.
- 머지 트레인: landed가 된 행은 트레인 후보에서 빠지고 그 행이 실린 진행 중 트레인은 취소된다
  (`merge_train.Store.reconcile`). 움직인 base는 advance 판정이나 stale로 처리된다. 비상 모드
  동안 아직 병합하지 않은 행은 트레인이 계속 측정한다 — 데몬에서 제외하는 일은 claunch-m8yfr다.
- 스크립트 출력은 JSON 한 줄이다: `action`(`none`, `ahead`, `pushed`, `updated`,
  `diverged`, `managed`, `policy-unknown`, `push-rejected`, `error`), `ahead`, `behind`,
  `commits`(해시·작성자·제목, 최대 50건과 `truncated`), `sessions`(트레일러 없는 커밋은
  `(no trailer)`).
- 검사 범위의 한계: 엔진에는 옵션 조건으로 외부 명령을 실행하는 경로가 없다
  (`choose.options.*.when`은 데이터 식이다). 그래서 갈라진 상태를 `integrate` 옵션의
  `unavailable` 사유로 노출하지 못하고, 갈라짐은 `integrate`를 고른 뒤 `ahead-check`가
  `hold`로 가린다. 심사하지 않은 커밋이 origin에 올라간다는 위험은 사용자가 이 처리를
  선택했으므로 허용 범위다(th-7397df, th-b6e126).

### 리더의 원격 동기화 입력 `remote_sync` (`improv-leader-v2`, claunch-z4yqk)

리더가 로컬 master와 원격을 맞추는 범위는 입력 하나로 정한다. `set_by: [user]`라서
런 도중에 사람이 바꾼다(런 페이지 inputs 편집기, `claunch cflow2 input remote_sync
<값> --user`, `POST /api/cflow2/input`). 에이전트(`flow_input`)는 바꾸지 못한다.

```yaml
remote_sync: {type: enum, choices: [off, pr, all], default: pr, set_by: [user]}
```

| 값 | 스크립트 옵션 | 동작 |
|---|---|---|
| `off` | 없음 | 위 절(claunch-0qg16)의 측정·승인 게이트·ff-only push만 돈다. 회차 시작 pull, 갈라짐 재생, 배치 뒤 push는 하지 않는다 |
| `pr` | `--rebase --remotes pr` | PR 대상 원격(`--remote`를 주지 않으면 `claunch cflow2 pr-preflight`의 `remote`, 읽지 못하면 origin)과 맞춘다 |
| `all` | `--rebase --remotes all` | `pr`에 더해 나머지 원격(미러)도 fast-forward 관계일 때만 맞춘다 |

그래프는 바뀌지 않는다. 값을 읽는 노드는 `intake`, `ahead-check`, `ahead-push`,
`integrate`이고(`claunch cflow2 validate`의 입력 의존 표), 값이 바뀐 뒤 렌더링되는
프롬프트가 새 값을 따른다.

| 자리 | 명령 | 비고 |
|---|---|---|
| 회차 시작(`intake`) | `--check <옵션>` | PR 원격에 push하지 않는다. 앞선 커밋은 다음 통합 창의 승인 게이트가 push한다 |
| 통합 창 앞(`ahead-check`) | `--check <옵션>` | 갈라짐은 재생한 뒤 `ahead`면 기존 게이트로 간다 |
| 승인 뒤(`ahead-push`) | `--push <옵션>` | |
| 배치 뒤(`integrate`) | `--push-only --remotes <pr\|all>` | 리더가 심사한 머지만 push하므로 게이트가 없다. 당겨 오거나 다시 쓰지 않는다. 원격이 그사이 움직였으면 `remote-moved`로 멈추고 알린다 |

- PR 원격이 `git remote`에 없는 저장소(원격 없는 로컬 저장소)는 네 자리 모두
  `no-remote`, 종료 코드 0이다. fetch·push를 하지 않고 미러도 보지 않는다(claunch-286d5).
  설정된 원격에 닿지 못하는 경우는 종료 코드 3이다.
- 재생(`--rebase`)은 `git pull --rebase=merges`에 해당한다. `git rebase
  --rebase-merges`는 --no-ff로 착지한 워커 커밋까지 다시 만들어 착지 tip이 master의
  조상에서 빠진다(`tests/test_sync_local_master.py::test_git_rebase_merges_would_drop_the_landed_tip`).
  그러면 착지 큐의 landed 판정과 워커의 `merged <hash>` 근거가 성립하지 않는다.
  스크립트는 임시 detached 워크트리에서 `<remote>/master` 위에 first-parent 줄을
  차례로 적용한다. 머지는 같은 둘째 부모로 `--no-ff` 머지(원래 메시지·작성자)하고
  일반 커밋은 cherry-pick한다. master는 그 뒤에 `update-ref <new> <old>`로, master가
  체크아웃된 워크트리가 있으면 깨끗한 트리에서만 `reset --keep`으로 옮긴다.
- 재생을 거절하는 경우(종료 코드 1, 아무것도 옮기지 않음): 다시 쓸 커밋이 지연 스윕에
  기록된 머지(`refs/heads/delayed-sweep/*`, 큐가 그 SHA로 묶인다)이면
  `recorded`, 적용이 충돌하면 `replay-conflict`, 머지된 tip이 빠지면 `tips-lost`.
  PR-only 관리 대상과 정책 조회 실패는 다시 쓰지 않는다(`managed`·`policy-unknown`,
  종료 코드 2).
- 미러(`all`): 로컬보다 fast-forward로 앞선 미러는 로컬로 당겨 온다. 그 커밋은 PR
  원격에 대해 앞섬으로 세어져 승인 게이트를 지난다. 뒤처진 미러에는 PR 원격이 공개한
  tip만 push한다. 갈라진 미러와 master가 없는 미러는 건너뛰고 출력의 `mirrors`
  (`remote`, `action`: `none`·`pulled`·`pushed`·`diverged`·`no-base`·`skipped`·
  `push-rejected`·`error`)에 남긴다. 미러는 종료 코드를 바꾸지 않는다.
- PR 동작과의 관계: PR 후보의 머지는 원격에서 일어나고 로컬 master는 PR 머지 절차
  6의 ff-only로 따라간다. 동기화는 그 ff를 대신하지 않고, 배치 전에 로컬과 원격을
  같게 만들어 둔다. 재생과 push는 master만 다루며 워커의 PR 브랜치와 head를 바꾸지
  않는다.
- 출력 JSON에 더해지는 키: `remotes`, `mode`(`check`·`push`·`push-only`),
  `rebased`(`from`, `onto`, `to`, `replayed`, `tips`), `mirrors`.

### 리더의 머지 목록은 트레인에서 온다 (claunch-ary2g.1.3, P2)

`improv-leader-v2`의 `integrate-preflight`는 후보를 하나씩 다시 재지 않는다.
데몬의 그림자 `MergeTrainClock`이 대기열 앞부분을 누적 접두(`base+A`,
`base+A+B`, …)로 쌓아 잰 결과를 `claunch merge-train ready --repo <저장소>
--json`으로 읽어, 대상의 지금 tip 위에서 green인 접두를 **대기열 순서대로**
머지 목록으로 삼는다. 각 행은 `{issue, tip, train_ref, tree, base}`이고
`train_ref`가 그 접두의 머지 결과, `tree`가 측정된 트리다. 후보별
`merge_ready.py --branch` 심사와 `preview_land --branch` 재측정,
`--auto-narrow` 묶음은 이 자리에서 쓰지 않는다.

- **한 저장소의 트레인은 그 저장소의 모든 리더 행을 모은다.** 그래서 리더는
  green 접두 가운데 자기 `landing` 컬렉션에 있는 행만 머지 목록으로 삼고,
  나머지는 deferred로 두고 note에 사유를 적는다. 다른 리더에 배정된 요청을
  대신 머지하지 않는다. 리더가 둘인 저장소에서는 두 리더의 요청이 한 트레인에서
  서로 묶인다(누적 접두라 앞사람의 행이 green이어야 뒷사람의 접두가 선다).
  트레인을 리더별로 가르지 않는 것은 측정 창 grant를 하나로 유지하기 위해서다
  (DESIGN C2, 사용자 결정 2026-11-28).
- **green 접두가 없으면 배치를 열지 않는다.** `empty`로 돌아가고 reason에
  `merge train: no green prefix @ master <sha>`와 `claunch merge-train status`의
  repos note를 적는다. 개별 심사로 폴백하지 않는다(사용자 결정 d-mismatch).
- **머지 직전 대조 넷.** 행의 `tree`는 **그 행까지 접두를 순서대로 머지한
  결과의 트리**이므로 비교 기준도 행마다 다르다. 아래의 `p`는 배치 순번이
  아니라 **그 행의 접두 위치**다(1부터). `integrate-preflight`가 접두의
  앞쪽 행을 뺄 수 있으므로(리더 `landing` 밖 행, tip 불일치, `admit` 거절,
  PR 확인) 둘은 다르다. 정본 워크플로(`improv-leader-v2.yaml`)의 integrate도
  같은 넷을 같은 번호로 적는다 — 한 문서만 고칠 때 다른 쪽 번호도 확인한다.
  (1) **머지 목록은 접두의 1행부터 연속이어야 한다.** 배치의 첫 후보가
  `p > 1`이면 아무것도 머지하지 않고 배치 전체를 deferred로 두고 note를
  `r<회차>: merge train: prefix not contiguous from row 1 @ master <master>`로
  적는다. 접두의 꼬리를 빼는 것은 이 규칙에 걸리지 않는다.
  (2) `p == 1`인 후보 직전에 `git rev-parse master`가 트레인의 `base`와
  같아야 한다. 다르면 아무것도 머지하지 않고 배치 전체를 deferred로 두고
  `r<회차>: merge train: base moved <base> -> <master> @ master <master>`
  note를 남긴다.
  (3) `p > 1`인 후보 직전에 `git rev-parse master^{tree}`가 **`p-1`번째 행의
  `tree`**(그 행의 `train_ref`)와 같아야 한다. 다르면 배치 중간에 master가
  움직인 것이므로 이미 머지한 것은 두고 남은 후보만 deferred로 둔다. master를
  트레인 `base`와 다시 비교하지 않는다 — `p == 1`을 머지한 순간 master는 이미
  `base`가 아니고, 그것을 기준으로 삼으면 길이 2 이상인 접두가 한 번에
  하나씩만 머지된다(claunch-ary2g.1.3.1).
  (4) 머지 뒤 `git rev-parse master^{tree}`가 그 트레인 행의 `tree`와 같아야
  한다. 다르면 그 자리에서 멈추고 `fail`로 보고하며 master는 되돌리지 않는다.
- **`master^{tree}` 대조가 어긋나는 두 갈래.** (a) 한 저장소에 리더가 둘이면
  트레인이 두 리더의 행을 함께 쌓으므로, 자기 `landing` 컬렉션 밖의 행을 뺀
  이 배치의 머지 집합은 트레인의 누적 접두와 다르고 대조가 실패한다.
  (b) 리더가 접두의 한 행을 착지 심사에서 보류해 건너뛰고 뒤 행부터 머지해도
  같다 — 멈출 자리는 건너뛴 행 앞이고, 첫 행이 빠진 배치는 대조 1이
  먼저 막으며, 중간 행이 빠진 배치는 대조 3이 그 행의 누적 `tree`와
  어긋나는 것으로 드러난다. 둘 다 그 자리에서 `fail`로 멈추고 **master를
  되돌리지 않는다.** 리더별로 트레인을 가르는 대안은 측정 창 grant를 리더
  수만큼 쓰게 되므로 2026-11-28 사용자 결정으로 채택하지 않았다.
- 트레인에 없는 `requested` 행은 이번 배치에서 deferred이고 note는
  `r<회차>: merge train: not in the green prefix @ master <sha>` 꼴이다. 제외
  사유는 이번 회차가 실제로 읽거나 실행한 판정(트레인 판정, `delayed-sweep
  admit`, PR 확인)의 첫 줄로만 적고, 실행되지 않은 `merge_ready`의 문구를 쓰지
  않는다. 큐의
  tip과 트레인 행의 tip이 다르면 그 후보를 빼고 워커에게 tip 불일치를 알린다.
- 이후 절차(관리 대상 정책 우선, PR 머지, 머지 SHA당 한 행,
  `delayed-sweep enqueue`, `checkpoint-check`)는 종전과 같다.

### 트레인 측정의 스위치: `use_preview_test` (claunch-q3fvj)

위 절은 리더 런의 입력 `use_preview_test`가 true(기본값)일 때의 동작이다. 이 입력은
`set_by: [user]`인 `bool`이라 사람이 런 도중에 바꾼다: 리더 런 페이지 inputs 블록의
「착지 전 트레인 측정(preview test)」 체크박스, 또는 사용자 셸의
`claunch cflow2 input use_preview_test false --user -t <리더 세션>`. 사용자가 정한 이름은
`use-preview-test`이고, 입력 이름 규칙(`[A-Za-z_][A-Za-z0-9_]*`)이 `-`를 받지 않아
밑줄로 쓴다. 리더 런 단위 값이라 저장소마다(리더마다) 다르게 둔다.

- **리더.** 통합 창이 열릴 때 body의 `preview-gate` cond가 값을 한 번 읽는다.
  false이면 그 창은 `integrate-preflight-direct` → sync 재확인 → `integrate-direct`로
  간다. 착지 조건은 후보마다 셋이다: 머지 충돌 검사(`git merge-tree --write-tree
  master <tip>`), 워커의 표적 테스트 영수증(`LANDING REQUEST @ <tip>` 증거 묶음의
  수치), 동료 리뷰(`claunch gate review-marker`). 리더는 재측정하지 않고 접두 연속
  규칙과 트레인 `base`·`tree` 대조도 없다. 두 브랜치를 합쳤을 때만 깨지는 경우는
  착지 후 지연 스윕과 `handle-regression`이 맡는다. 심사·재확인·머지가 cond의 한
  갈래에 들어 있으므로 창 도중에 값을 바꾸면 다음 창부터 적용된다. 조건부 규칙
  `preview-test-off`가 그동안 `intake`와 `reflect`에 붙어 reflect의 선행 심사가 트레인을
  읽지 않게 한다. true의 프롬프트는 이 입력 전과 같은 글자다(두 경로가 같은
  fragment를 쓴다).
- **데몬.** `MergeTrainClock`(`daemon/merge_train.collect_requests`)이 리더 런마다 같은
  값을 읽어(`daemon/merge_status.preview_test_on`) false인 런의 착지 행을 트레인
  후보에서 뺀다. 이미 그 행으로 돌던 트레인은 멈춘다. 그 결과 저장소에 후보 행이
  하나도 없으면 repos note를 `use_preview_test=false on the improv-leader-v2 run of
  <세션>: no pre-landing train; …`로 적고, `claunch merge-train status`가 그 note를
  보인다 — `ready`가 빈 것이 측정 대기가 아니라는 표시다.
- **값이 없을 때.** 이 입력 전에 시작한 런은 값을 갖지 않는다. 정의 갱신이 기본값
  true를 채우고(`_fill_new_inputs`), 채우기 전에도 리더의 cond(`== false`는 null에
  거짓)와 데몬(명시적 `false`만 끔)이 모두 true로 읽는다.
- **워커의 착지 전 측정 면제 (claunch-cevpi).** 면제는 리더만의 일이 아니다 —
  `improv-worker-v2`의 `tests-measure`도 그 값을 읽어, 면제된 런에서는 착지 트리
  측정(`tools/preview_land.py`, `measure=preview`)을 하지 않고 자기 트리 측정으로
  곧장 간다(`measure=targeted`). 판정은 이 회차 진입에서 잰 게이트 답
  `claunch gate landing-target --json`의 `data.landing_target`에서 읽는다:
  `use_preview_test=false` 또는 `emergency_merge=true`이면 뒤처졌어도 `targeted`다.
  데몬은 `GET /api/cflow2/landing-target`의 답에 수신 런의 두 값을 싣고
  (`use_preview_test`·`emergency_merge`·`preview_read_at`), 그 값을 데몬의 트레인
  편성과 같은 리더(`daemon/merge_status.preview_test_on`·`emergency_merge_on`)로
  읽으므로 워커와 데몬의 판정이 갈리지 않는다. 게이트가 exit 1·2이거나 답에 그 키가
  없으면(구 데몬) 면제로 보지 않고 지금대로 측정한다 — 모르면 측정한다. 면제로
  생략한 회차는 `LANDING REQUEST` 증거 묶음에 그 근거(`preview skip:` — 수신 세션,
  입력 이름·값, 읽은 시각, 게이트 exit)를 남기고, 착지 단계에서 같은 게이트 답을
  한 번 더 읽어 진입 값과 다르면 재측정하지 않고 그 사실만 적는다. 리더의 값이
  착지 창 시점에 바뀌어도 트레인·되돌림 경로가 최종 판단을 한다.
  **착지 구간의 같은 갈래 (claunch-6h3qc).** `request-cycle`의
  `integration-gate-route`도 면제를 읽는다. `merge-ready`가 1(기준선 이동, 병합
  깨끗)이면 라우팅 직전에 `claunch gate landing-target --json`을 한 번 더 재고
  (`data.landing_target_now`, 진입 값이 아니다), 그 지금 값이 exit 0이고
  `use_preview_test=false` 또는 `emergency_merge=true`일 때만 `integration-validation`
  (프리뷰 머지 위 재측정)을 세우지 않고 곧바로 `integration-request`로 간다 —
  요청은 게이트의 0을 기다리지 않는다. 값이 바뀌었거나(면제 해제) 게이트가 판정
  불가면 종전대로 검증이 서고, `merge-ready` 2(판정 불가)도 종전대로다. 감사
  근거는 증거 묶음의 `preview skip:` 줄이고, 그 줄이 `use_preview_test`·
  `emergency_merge`·`read_at`·`merge-ready exit`을 실어 「재측정 누락」과
  구별된다(`integration-request` 프롬프트).
  **대가.** 면제된 런은 기준선이 움직여도 착지 트리에서 다시 재지 않으므로, 그
  위험을 리더가 비상 병합 또는 측정 면제로 이미 받아들인 상태라는 뜻이다 —
  합친 트리에서만 드러나는 의미 충돌은 그 런의 착지 전 측정이 잡지 못하고, 착지 후
  지연 스윕과 `handle-regression`이 진다. 리더가 회차 도중 면제를 끄면 다음
  라우팅 재조회가 그 사실을 싣고 검증이 다시 선다.
- **한 저장소에 리더가 둘일 때.** 각 런이 자기 값을 따른다. 트레인은 true인 리더들의
  행으로만 서고, false인 리더는 자기 행을 트레인 없이 머지한다. false인 리더의 머지가
  master를 옮기면 true인 리더의 트레인은 기존 base 이동 규칙(advance 판정 또는
  stale)으로 다시 잰다. 두 리더의 행이 서로를 기다리지 않으므로 true인 리더의 접두
  측정은 false인 리더의 행을 포함하지 않는다.

### 리더의 단계별 사후 검증 (claunch-61xvf)

`improv-leader-v2`는 각 성공한 PR/로컬 머지 직후 그 누적 결과를
`claunch delayed-sweep enqueue`로 기록한다. 예를 들어 A, B, C를 순서대로
머지하면 A, A+B, A+B+C의 SHA마다 고정 브랜치가 생긴다. 브랜치는
`delayed-sweep/<리더>/<40자 SHA>`이며 이후 머지로 이동하지 않는다.
`merges` 반환값은 `{issue, tip, merge_sha}` 행들의 목록이다. 동일 SHA를
다시 enqueue해도 작업이 추가되지 않는다. `checkpoint-check`는 성공한
모든 머지의 고정 브랜치와 큐 기록을 확인한다. 전체 스윕은 비동기로
실행되어 다음 머지 회차를 지연시키지 않는다. 라이브 반영은 아래 입력이 제어한다.

머지 보고는 **머지 SHA당 한 행**이다. 같은 브랜치·tip을 공유하는 다른 이슈는
행의 `also: [...]`에 적는다(`claunch delayed-sweep check-merges`가 형태를
읽기 전용으로 확인한다). 검증 작업의 issue는 소유 귀속이라 한 SHA를 다른
이슈로 다시 등록하지 못하고, 강한 관문(`check-enqueued --env`)은 이 불변식을
그대로 지킨다. 그래서 한 SHA를 두 이슈의 행으로 나눠 보고하면 관문을 통과할 수
없다. 이전에는 이때 사람의 승인 말고 풀 길이 없었다(claunch-rvi59). 이제
`checkpoint-check`는 읽기 전용 판정(`check-enqueued --classify`, 큐에 아무것도 쓰지
않는다)에 따라 결과를 `ok`/`mismatch`/`blocked`로 보고한다.

- `mismatch`(보고 행만 틀림): `checkpoint-repair`가 행을 머지당 하나로 바로잡아
  `data.merged` 전체(repo, merges, master)를 대체하고 `checkpoint-check`로
  돌아간다. 바로잡았다는 것은 통과가 아니다 — 같은 검사와 verify를 다시 거쳐야
  reflect·landed-notice로 간다. 최대 3회, 소진되면 보류로.
- `blocked`(작업의 issue가 보고에 없음, tip 불일치, 고정 ref 이동): 바로
  `checkpoint-hold`. 보류의 verify는 예전과 같은 강한 관문이며 사람이 큐 쪽 원인을
  풀거나 승인한다. 새 작업·ref·머지를 만들거나 작업의 issue를 덮지 않는다.
- `bind`는 결과와 상관없이 값을 통째로 대입하므로 `checkpoint-repair`는 blocked에도
  원래 기록을 싣는다.

검증 작업은 `<base_home>/daemon/delayed-sweeps.sqlite3`에 보존된다. 같은
base home을 사용하는 데몬 인스턴스들이 큐와 저장소별 중단 상태를 공유한다.
다른 인스턴스가 작업을 실행해도 등록 당시의 인스턴스·런처 홈·scratch를
사용하며, 결과 알림은 등록한 인스턴스의 세션에만 전달한다. 데몬의 실행
프로세스는 고정 SHA의 깨끗한 detached worktree에서 저장소의 `tools/sweep.py`를
실행하고(없거나 쓸 수 없으면 `skipped`, 아래 「저장소별 스윕 스크립트」) SHA별 영수증을 남긴다. 작업 공간과 로그는 해당 리더의 세션별
scratch 경로에 둔다. 실행 중인 PID가 살아 있으면 재시작한 데몬은 같은
작업을 중복 실행하지 않는다. 실행 중단·창 대기 실패는 `retry`로 남고,
실제 테스트 실패는 `failed`로 남는다. 미완료 작업과 고정 브랜치는 리더의
회차 종료나 교대 종료 때 삭제하지 않고 다음 리더에게 인계한다.

일반 사후 스윕의 테스트 윈도우 우선순위는 -1, 기존 표적 테스트와 필수
스윕의 기본값은 0이다. 데몬은 윈도우가 유휴일 때 일반 사후 작업을 시작한다.
음수 우선순위의 대기 스윕은 새 우선순위 0 표적 테스트를 막지 않는다.
음수 우선순위 스윕(background)은 윈도우가 비어 있을 때만 시작하고, 실행 중에도
lane B만 받는다. 표적 테스트는 그 옆에서 lane A와 C를 계속 받는다. 대기가 길어져도
우선순위 0으로 강제 시작하지 않는다(claunch-xavjh.2가 claunch-6oxg6의
`delayed_sweep_starve` 승격을 없앴다. `promoted` 컬럼은 예전 행을 위해 남는다).
수정 스윕(priority 0 이상)은 종전대로 lane B와 C를 쓴다. 실행 중인 스윕은
운영자가 소유자와 무관하게 멈출 수 있다: Window 페이지의 Delayed sweeps 구역,
`claunch delayed-sweep stop --job <id> --reason ... [--requeue]`,
`POST /api/delayed-sweep/<job>/stop`. `--requeue`는 작업을 다시 대기열에 넣어 다음
유휴 윈도우에서 실행하게 한다. 대기 작업 목록은 `claunch delayed-sweep list`와
`GET /api/delayed-sweep`, 대기 작업 취소는 `cancel`이다. 음수 우선순위 작업은 데몬이 없거나 연결이 끊겼을 때
OS 잠금 fallback으로 실행하지 않고 재시도한다. 에이전트는 우선순위를
낮출 수 있으며 양수 우선순위·force는 운영자 권한을 유지한다.

#### 배치 스윕과 데몬 결과 통지 (claunch-yfkt2, claunch-4s5l6)

리더의 머지 관문은 워커의 표적 단위 테스트와 `merge_ready` 심사까지다. 전체 스윕은 머지 뒤
큐가 맡고 리더는 기다리지 않는다. 머지마다 enqueue하는 규칙은 그대로이고, 큐가 스윕 횟수를
줄인다.

- 묶기(`Queue.dispatch`): 같은 git common directory의 대기 중 일반 작업(priority<0,
  `queued`)을 `delayed_sweep_batch_size`(기본 5)건 또는 가장 오래된 작업이
  `delayed_sweep_batch_settle`(기본 300초) 대기했을 때 한 묶음으로 만든다. 체크포인트는
  누적(A, A+B, A+B+C)이므로 묶음의 가장 새 작업이 tip이고, tip이 포함하는 앞선 작업은
  `covered`(`covered_by`=tip)가 된다. 스윕은 tip 스냅샷(detached 워크트리) 하나만 돈다.
  수정 머지(priority 0)와 재시도는 묶지 않는다. size 0이면 묶지 않는다(머지마다 따로).
- 판정 전파: tip이 `passed`면 covered 작업은 같은 영수증으로 `passed`(통지 없음)가 된다.
  tip이 실패하면 covered 작업은 그대로 두고, `unbatch --job <tip>`이 그것들을 개별
  `queued` 작업으로 풀어(`bisect_of`=tip) 개별 스윕으로 원인 머지를 좁힌다. `unbatch`는
  기본값에서 리더가 필요할 때만 수동으로 실행한다(claunch-xavjh.4).
  `delayed_sweep_auto_unbatch`(기본 `false`)를 켜면 데몬 Clock이 `failed`·`stuck` tip의
  covered 작업을 틱마다 자동으로 풀고, 그 수를 결과 통지 블록에 적는다. 켜져 있지 않으면
  통지 블록은 수동 `unbatch --job <tip>` 명령만 싣는다.
  tip을 `cancel`하면 covered 작업은 묶기 풀로 돌아간다.
- 결과 통지: 데몬 Clock이 `NOTIFIED` 상태(`passed`·`failed`·`stuck`·`skipped`)가 된 작업의
  `claunch delayed-sweep: result` 블록을 소유 리더에게 한 번 전달하고 `notified`를 표시한다.
  리더 세션이 idle hold(`held_at`) 상태면 전달이 `notice`로 세션을 깨워 결과를 전한다.
  그래서 배치 스윕을 지켜보는 자식 세션이 없어도 대기 중인 소유 리더가 idle hold에 머물지
  않는다. 전달에 성공하지 못하면 다음 틱에 다시 시도한다.
- 감시 세션 제거: claunch-4s5l6에서 `sweep-job-v2` 런을 띄우는 감시 자식 세션, 주기 알림,
  대기 상한(알림 8회, 약 2시간), `retry-watcher`·`nudge` 명령, `improv-leader-v2/sweep-watch`
  라우팅 slot을 제거했다. 같은 스윕 결과가 데몬 결과 블록과 감시 세션 메시지로 두 번
  통지되던 경로도 없어졌다.
- 우선순위: 스윕은 priority -1이라 대기 중 단위 테스트(0)를 막지 않는다. 창의 lane B에 빈
  자리가 있을 때 시작하며, 실행 중에도 lane B만 써서 표적 실행이 lane A와 C를 받는다
  (claunch-xavjh.2, 그리고 창이 통째로 비어야 한다는 조건을 lane B 여유로 바꾼
  claunch-flg0f.2 — 표적 실행이 끊이지 않는 머신에서는 그 조건이 영영 서지 않아 50시간
  동안 스윕이 하나도 시작되지 않았다). 어느 문에서 멈췄는지는 데몬 로그에 남는다.
- 큐 상한: 대기 중인 스윕은 저장소마다 `delayed_sweep_queue_max`(기본 20)건까지만 남기고,
  `delayed_sweep_max_age`(기본 24시간)를 넘긴 것은 실행하지 않고 취소한다. 잘린 job과 그
  job이 덮던(covered) 머지는 함께 `cancelled`가 되며 사유가 `detail`에 남는다(운영자 요청
  job인 priority >= 0 행은 두 상한에서 제외, `0`은 그 상한을 끈다). `claunch delayed-sweep
  bounds`가 지금의 상한, 저장소별 대기 수, 최근에 잘린 행과 사유를 보여 준다
  (claunch-flg0f.2). 스윕 runner는 창을 `SWEEP_WAIT`(120초)만 기다린다 — 데몬이 여유를 본
  뒤에야 claim하므로 그보다 긴 대기는 경합에 시도 횟수를 태운다.

스윕 실패는 머지를 멈추지 않는다(claunch-xavjh.4). runner가 실패를 보면 같은 SHA를
한 번 다시 측정한다(`AUTO_REMEASURE_LIMIT`=1). 재측정이 통과하면 job은 `passed`이고
`detail`이 「remeasure passed; intermittent — the first failure is in history」다. 다시
실패하면 job은 `failed`로 남고 리더에게 통지된다. 리더는 관제 대기의 `handle-regression`에서
수정 이슈가 아직 없는 failed job마다 P1 수정 이슈를 원래 머지 이슈의 자식으로 만들고
(본문: 실패 SHA, 실패 테스트, 영수증 경로, 배치 머지, 원인 머지를 모르면 「원인 미상」)
별도 워크트리의 `improv-worker-v2` 워커를 spawn한다. 워커는 다른 일감과 같이 수정·표적/
프리뷰 테스트·착지 요청을 거치고, 그동안 다른 머지는 계속된다.

이전에는 실패가 저장소를 pause하고 `repair`로 등록한 수정 이슈만 머지할 수 있었다. 그
경로는 없어졌다: `admit`은 스윕 실패로 거절하지 않고(거절 사유는 sync 정지 하나다),
`check-pause`는 언제나 exit 0이며, `repair`·`release`는 제거 사실을 알리는 오류로 끝난다.
`pauses` 테이블은 읽기 전용으로 남아 `status`가 옛 행을 보여 주지만 어떤 판정에도 쓰이지
않는다. 자동 bisect(실패한 tip의 covered 작업을 자동으로 푸는 것)도 없어졌다.
스윕 runner는 데몬과 다른 세션(`start_new_session`)으로 시작한다. 그래서 데몬이
재기동해도 runner와 pytest 트리는 계속 돈다. 재기동한 데몬은 runner pid가 사라졌어도 그
프로세스 그룹이 살아 있으면 작업을 `running`으로 두고, 같은 스윕을 다시 시작하지 않는다.
수정 워커 슬롯이 없으면 수정 이슈를 남기고 `handle-regression`을 blocked(thread 포함)로
보고한다. 어느 경우든 머지는 계속된다.

라이브 반영은 bool 시작 입력 `restart_live`가 제어한다(claunch-61xvf.2).
기본값은 `true`이며 배치의 `checkpoint-check` 뒤 기존 `reflect`의
`restart:` 경로와 `deployed-wait` 확인을 수행한다. 데몬이 기존 승인 게이트를
거쳐 `restart_live.*`를 실행하며, 이미 같은 코드를 서빙하면 재기동을 생략한다.
restart 명령이 실패(exit≠0)·중단·미지원이면 `reflect`를 `restart_failed`(reason 필수)로
보고해 `deployed-wait`의 600초를 건너뛰고 바로 `reflect-pregate`로 간다. 재시도는
`reflect`의 새 방문이라 데몬이 restart를 다시 실행하고 승인 게이트를 다시 거친다.
시도는 `deployed-wait` 만료와 합쳐 5회다.
실패/판정 불가는 `reflect-pregate`에서 원인을 확인하고 최대 5회 재시도하거나
`reflect-closed`에 미반영 근거를 기록한다. 실제 반영 확인까지는 다음 회차가
기다리지만 전체 스윕 완료는 선행 조건이 아니다. 따라서 아직 전체 검증이
끝나지 않은 코드가 라이브에 올라갈 수 있다. 반영 성공은 사후 검증 통과의
근거가 아니다.

`refs/heads/master`가 포함하지 않는 SHA(enqueue 뒤 master에서 버려진 머지)의 실패는
자동 재측정하지 않는다. 그 SHA에 수정이 착지할 수 없기 때문이다.

리더는 failed job을 `remeasure`로 같은 SHA에서 한 번 더 측정할 수 있다(사유 필수,
자동 재측정과 합쳐 `remeasures` 2회까지). job은 우선순위 0으로 대기 중인 일반 작업보다 먼저
실행되고, 이전 판정은 `history`에 남는다. `requeue`는 failed job을 계속 거절한다.

`restart_live=false`이면 배치 뒤 재기동과 반영 확인을 모두 생략한다.
착지 통지는 머지/사후 검증 상태와 라이브 반영 완료·생략·실패 상태를 구분한다.
입력은 새 run에서 정하고 자동 recur 시 유지된다. 이미 실행 중인 run의
IR은 변경되지 않으므로 기존 run에는 정의 재로드가 확인된 다음 run부터
적용된다(이전 정의에 입력이 없었다면 기본 true가 적용된다).

관제 대기의 `reflect-pending`은 `restart_live=true`일 때만 제공한다.
이미 머지된 수정이 미반영이면 새 일반 머지 없이 이 경로를 선택한다.
진행 중 사후 검증 프로세스는 재기동으로
종료하지 않는다. 새 Clock은 저장된 runner pid를 확인해 같은 작업을 중복
실행하지 않고, 종료된 runner만 재시도한다.

조회와 수동 복구 명령:

```sh
claunch delayed-sweep status --repo <repo>
claunch delayed-sweep admit --repo <repo> --issue <issue>   # 0 열림, 2 거절(sync 정지)
claunch delayed-sweep admit --repo <repo>   # 읽기 전용: sync 정지 상태와 "open"·"paused" 출력. 이 모드의 exit 0은 열림을 뜻하지 않는다
claunch delayed-sweep enqueue --repo <repo> --merge <sha> --issue <issue> --owner <leader>
claunch delayed-sweep remeasure --repo <repo> --job <failed-job> --reason <why>
claunch delayed-sweep unbatch --job <failed-tip>   # 수동 원인 좁히기
claunch delayed-sweep job-state --job <job>   # 0 판정 있음, 1 대기
claunch delayed-sweep nudge --job <job>
```

큐 도구는 패키지에 들어 있다(`claunch delayed-sweep`, claunch-sr6ex) — 저장소마다 사본을 두지 않는다. 체크아웃의 `tools/delayed_sweep.py`는 같은 동작의 위임 wrapper이고, `enqueue`가 기록하는 스윕 모듈은 검증 대상 저장소의 `tools/sweep.py`다(`--tool`로 지정할 수도 있다).

#### 저장소별 스윕 스크립트 (claunch-jkrxm)

저장소의 지연 스윕은 그 저장소의 `tools/sweep.py`가 정한다. 러너가 그 파일에서
읽는 이름은 `cmd_run`, `receipt_path`, `is_green`이고, `--command` 없이 등록한
작업이면 `default_command`도 읽는다(`delayed_sweep.tool_names`). 이름은 모듈
최상위에 정의해도 되고 모듈 `__getattr__`로 내놓아도 된다.

| 스크립트 상태 | enqueue | 작업 | 리더 세션 웹 UI |
|---|---|---|---|
| 없음 | exit 0, 작업과 고정 ref를 기록 | 즉시 `skipped`, detail `sweep script missing: <경로>` | 노란 막대(스크립트 없음, 경로) |
| 있으나 쓸 수 없음 | exit 0, 등록을 받는다. 소스 검사(AST)가 이름 누락을 찾으면 `tool_warning`과 stderr 경고만 낸다 | 러너가 첫 시도에서 import한다. import가 예외(`SystemExit` 포함)를 내거나 이름이 없으면 `skipped`, detail `sweep script unusable: <경로>: <오류>` | 노란 막대(사용 불가, 경로, 오류) |
| 쓸 수 있음 | exit 0 | 스윕 실행 | 없음 |

- 두 `skipped`는 다른 `skipped`(사람의 skip 판정 등)와 detail의 앞부분으로 구별한다
  (`delayed_sweep.script_skip`). 새 상태는 없다.
- `skipped`는 통과로 센다. 배치 tip이면 덮인 머지도 같은 판정을 받는다.
  `check-enqueued --classify`는 ok, `job-state`는 exit 0(`done: true`)이다.
  재시도·`stuck`·세션 통지가 없다(`notified=1`). 스크립트를 고친 뒤의 다음 머지
  작업은 그대로 실행되므로 requeue가 필요 없다.
- `--tool <경로>`로 지정한 파일이 없으면 오류(exit 2)다. 운영자가 파일을 지정했기
  때문이다.
- PR 페이지의 머지(`pr_actions.sweep_after_merge`)도 같은 큐 등록을 거친다. 스크립트가
  없으면 답의 `state`는 `skipped`이고 `job`과 `why`가 함께 온다.
- 경고 막대: `improv-leader-v2`를 실행하는 세션의 화면에서 헤더 바 아래 줄에
  표시한다(`#term-sweep-warn`, provider 경고와 같은 막대). 데몬이
  `GET /api/cflow2/rail`의 그 세션 행에 `sweep_warning`(`kind`, `path`, 사용 불가면
  `error`와 `job`)을 싣는다(`daemon/sweep_warning.py`). 판정: 세션 디렉터리가 속한
  체크아웃의 `tools/sweep.py`가 없으면 `missing`이다. 있으면 그 저장소에서 마지막으로
  끝난 작업(`passed`/`failed`/`skipped`/`stuck` 중 `created`가 가장 늦은 것)이 사용
  불가로 skip된 작업일 때 `unusable`이다. 그 뒤 다른 결과로 끝난 작업이 생기면
  막대가 사라진다. 비용은 디렉터리당 git 호출 한 번(데몬 수명 동안 캐시)과 저장소당
  `stat` 한 번·큐 조회 한 번(15초 캐시)이다. 워커 세션에는 표시하지 않는다.

다른 저장소는 enqueue의 `--command`에 해당 저장소의 전체 스윕 명령을 준다.
`--command`가 없으면 명령은 저장소 스크립트의 `default_command`가 정한다.
enqueue의 Python은 큐 실행기를 시작하는 데 사용한다. 고정 checkout에
`pyproject.toml`이 있으면 러너가 `uv sync --extra test`로 전용 venv를 준비하고
`default_command`의 `uv run --no-sync pytest`를 그 venv의 `python -m pytest`로
바꾼다. `pyproject.toml`이 없으면 환경 준비를 하지 않고 `default_command`를 그대로
실행한다 — 환경 준비는 그 명령의 몫이다(gds6-mb87). 환경 준비 실패는 회귀 판정 없이 재시도한다. 다른 저장소의
전용 환경이 필요하면 `--command`에 정확한 환경의 실행 파일과 명령을 지정한다.
일반 검증 runner가 창을 기다리고 있어도 수정 검증은 별도로 제출할 수 있다.
수정 검증의 priority=0이 대기 중 priority=-1보다 먼저 부여되며, 이미 시작한
스윕은 완료까지 유지한다.
워크플로 정본은 다음 recur 회차 경계에서 다시 로드된다. 새 큐 실행 코드는
데몬에 설치·반영되어야 동작한다. 에이전트가 데몬을 직접 재기동하지 않는다.
