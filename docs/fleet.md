# Fleet 프리셋

Fleet 은 에이전트 트리 하나를 프리셋으로 정의해 두고, 대시보드 `#/fleet` 에서 몇 가지 입력만
받아 한 번에 띄우는 기능이다. 프리셋은 실행 시점에 work spec(`docs/work-spec.md`)으로 전개되고,
Fleet 의 「명세 import」 모달(7c절)·`claunch spec import` 와 같은 실행기(`workspec_import.execute`)로
import 된다.
그래서 Fleet 페이지가 그리는 트리와 plan 은 실제 import 가 실행하는 action 과 같다.

| 구성 요소 | 위치 |
|---|---|
| 형식·검증·전개·저장 | `src/claude_launcher/fleet.py`, `tests/test_fleet.py` |
| HTTP 경로 | `src/claude_launcher/daemon/fleet_api.py`, `tests/test_fleet_api.py` |
| 페이지 | `src/claude_launcher/web/static/fleet-page.js`, `tests/web/fleetpage_check.js` |
| 명세 쪽 확장 | `leader: none`, `parent: none`, kind `coordinator`, `inputs`, `start_issue`, `project` (`docs/work-spec.md` 3절 「리더 없는 트리」) |

## 1. 내장 프리셋 `coordinator-leads-workers`

```
coord (coordinator, improv-coordinator-v2)            ← 루트 epic: 오프닝 태스크
├─ lead1 (sub-lead, improv-worker-v2, independent)    ← lane epic (루트 epic 의 자식)
│  ├─ lead1-w1 (worker, improv-worker-v2, stacked)    ← 시작 이슈 대기
│  └─ lead1-w2
└─ lead2 …
```

리드 수(`leads`, 기본 2, 1–6)와 리드당 워커 수(`workers`, 기본 2, 0–6)는 실행 시 고른다.

## 1a. 내장 프리셋 `milestone`

import 한 마일스톤 명세 하나를 진행하는 스케줄러 1 과, 스케줄러가 필요할 때 만드는 워커
(상한 `workers`, 기본 3, 1–6)다. launch 는 스케줄러만 만든다(claunch-rlta1). 워커 그룹은
`spawn: lazy` 그룹이라(4절) 시작 승인이 「스케줄러는 milestone-worker-v2 워커를 상한까지 승인
카드 없이 자식으로 만들고, 일을 쥐지 않은 워커는 카드 없이 정리할 수 있다」는 위임을 포함한다.
실행 폼의 미리보기와 확인 창이 그 문장을 보여 준다. 스케줄러는 배정할 범위가 있고 받을 수 있는
워커(idle)가 없을 때 위임 안에서 워커를 만들고, 배정할 범위가 없으면 idle 워커를 정리한다
(`docs/milestone.md` 6절). 워커를 손으로 더하는 버튼은 없다.
검증 세션(verifier, `milestone-verify-v2`, 상한 1)도 같은 위임 안의 `spawn: lazy` 그룹 `v`다.
스케줄러가 엔진 빌드가 통과한 뒤 만들고, 확정 요청 뒤와 정지 경로에서 정리한다
(`docs/milestone.md` 13절 verifier, claunch-hj97k.3).

워커 상한은 스케줄러의 `concurrency`(동시 진행 범위 수)와 따로 둔다(사용자 결정 D1, th-cfea91
m-5cbb8540, A안). 결정 대기·hold 범위를 쥔 워커는 concurrency 자리를 차지하지 않지만 세션으로
남으므로, 상한이 concurrency 와 같으면 그런 워커가 새 워커를 막는다(sz-m1). 기본값은
concurrency + 2 이고, param 기본값은 런 입력에서 계산할 수 없어 3(concurrency 기본 1 + 2)으로
둔다. 최대 6.

경계(claunch-dwwyx): **spec 은 보드에 기록되는 일감 정의만 담고, Fleet 은 보드의 에픽 1개를
가리켜 실행 자원만 정한다.** 일반 작업 명세의 import 가 아직 세션을 직접 만드는 경로는 후속
이슈 claunch-3qj6c 가 옮긴다(7a절).

- Fleet 에서 정하는 값은 에픽, 워커 상한(`workers`), 프로필 세 가지다. 에픽은 선언된 입력
  `epic` 으로 받는다 — 고른 workspace 보드의 열린 마일스톤 에픽이 후보다. 값은 명세 이름이고
  에픽 id(예: `sz-371`)를 주면 그 후보의 이름으로 바뀐다(7절).
- 병합 후보 시험 명령(`candidate_test`), planner 연결(`command`·`server`), 저장소(`repo` 행: 고른
  workspace 의 등록 경로이며 명세 값이 아니다, claunch-2qae0), 시작
  브랜치(`base_branch`)와 통합 브랜치(`integration_branch`), master 반영 모드(`landing`)와
  엔진 빌드 명령(`build_command`)은 에픽의 planner 블록에서 읽어
  **표시만 한다.** 실행 폼에 이 값을 고치는 칸이 없다. 에픽을 고르면 그 아래 「에픽에서 읽은
  값」 상자에 나오고, 기록이 없는 키는 「기록 없음」으로 나온다. `landing` 이 없으면 「local
  (기본값)」으로 나온다(`docs/milestone.md` 8절, claunch-mrfkg).
  마일스톤 크기도 같은 상자에 나온다: 범위 수(`scope_count`)와 구현할 규칙 수
  (`rule_count`, 범위들이 구현하는 규칙의 합집합 수). 두 값은 gds6 가 import 때 셈해
  planner 블록에 적는다(gds6-szil.24.18). 두 키가 생기기 전에 가져온 에픽에는 키가 없어
  「기록 없음」으로 나오고, 범위가 0개인 마일스톤은 0 으로 나온다(claunch-ih80s).
- 병합 후보 시험 명령의 기본은 저장소 `.claunch/pool.yaml` 의 `test` 블록이다(`docs/milestone.md`
  3절). 에픽의 `candidate_test` 는 그것을 덮어쓰는 값이다.
- 이번 한 번만 다른 시험 명령을 쓰는 Fleet 쪽 덮어쓰기는 없다. 다른 명령이 필요하면 보드의
  에픽을 고친다: `claunch milestone planner --spec <명세> --set candidate_test='<명령>'`.
  이 명령은 에픽 본문의 planner 블록을 바꾸고 에픽에 `PLANNER CHANGED by <세션>: ...` 코멘트를
  남긴다. 같은 명세를 다시 import 하면 기록된 planner 와 명세의 planner 가 달라 import 가
  거절하므로, 보드에서 고친 값은 명세 파일에도 옮겨야 한다(`docs/milestone.md` 2절).
- 시작 입력의 이름: 스케줄러 런(`milestone-scheduler-v2`)의 시작 입력은 이전과 같이 `spec`
  이다. 입력 선언의 `as: spec` 이 Fleet 입력 `epic` 의 값을 그 이름으로 넘긴다(4a절). 이전
  기록과 제안의 `inputs.spec` 값은 `fleet.normalize_inputs` 가 `epic` 으로 읽는다.
- 시작 전에 4a절의 사전 점검 다섯 개를 통과해야 한다. 루트는 이슈를 만들지 않는다. 동작은
  `docs/milestone.md`.

## 2. 실행 탭의 입력

| 입력 | 의미 |
|---|---|
| 프리셋 | 카드에서 고른다. 오류가 있는 프리셋은 고를 수 없다 |
| Project | 루트 세션의 프로젝트. 고르면 그 프로젝트의 `default_workspace`·`default_mesh` 가 채워진다 |
| Workspace | 보드와 세션 cwd 가 있는 등록 워크스페이스. 없으면 시작 버튼이 비활성이다 |
| Mesh | 비우면 `spec-<이름>` 새 메시. 이미 있는 메시 이름이면 그 메시에 합류(`mesh.mode: attach`)하고, independent 리드는 그 메시 리더의 착지 큐로 착지한다 |
| 프리셋 입력 | 프리셋이 `inputs` 로 선언한 값(4a절). `choice` 는 보드에서 읽은 후보의 select, `text` 는 입력칸이다. 필수 값이 비면 「필수 입력」으로 표시되고 시작 버튼이 비활성이다 |
| 오프닝 태스크 | 루트의 태스크. 첫 줄이 루트 epic 의 제목이다. 입력을 선언한 프리셋에서는 선택 사항이고, 비우면 `<프리셋 제목> — <첫 입력 값>` 줄과 입력 목록으로 만든다 |
| 개수 | 프리셋의 `params` |
| 프로필 | 기본 프로필(루트에 필요), 그룹(레벨)별 프로필, 「멤버별 프로필」을 켜면 트리 카드마다 하나 |
| 고급 | spec 이름(기본 `fleet-<프리셋>-<MMDDHHMM>`), 핸들 접두사 |

프로필 결정 순서는 멤버 지정 → 그룹 지정 → 프리셋 노드의 `profile` → 노드의 `tier`
(`model_tiers.resolve` 로 profile·model) → (루트만) 기본 프로필이다. 아무것도 없는 자식은
부모 프로필을 상속한다. 기존 메시에 합류할 때는 다른 세션의 핸들과 겹치지 않도록 모든 멤버의
핸들에 접두사(기본 `f<MMDDHHMM>`)를 붙인다 — import 는 같은 핸들을 가진 기존 세션을
재사용하기 때문이다. 시작 버튼은 미리보기에서 정해진 이름과 접두사를 그대로 보내므로, 중간에
멈춘 import 를 같은 버튼으로 이어서 실행할 수 있다.

「명세 import로 열기」는 전개된 work spec 을 「명세 import」 모달(7c절)의 편집기로 넘긴다(`SpecPage.load`).

사전 점검을 선언한 프리셋은 전개가 끝날 때마다 `POST /api/fleet/preflight` 로 점검하고, 트리 옆
「사전 점검」 패널에 항목별 통과(✓)·실패(✗)와 세부 내용을 적는다. 한 항목이라도 실패하면 시작
버튼이 비활성이다. 같은 폼을 쓰는 실행 제안 모달(7절)도 같다.

## 2a. 시작한 뒤의 화면

시작이 끝나면 오른쪽 패널은 「시작할 fleet」 미리보기에서 **시작한 fleet** 으로 바뀌고,
트리 위에 시작 결과 패널(`fl-started`)이 선다. 이 패널은 import 의 `log`(action 한 줄에
하나)를 그대로 읽어, 미리보기의 재진술이 아니라 실제로 무엇이 섰는지를 보여 준다.

| 줄 | 내용 |
|---|---|
| 머리 | `fleet 시작됨`(또는 중간 정지면 `fleet 시작 중단`), 시작 시각 |
| spec | 시작한 spec 이름 |
| 세션 | 세션 수와 새로 만듦·기존 재사용 수 |
| 보드 이슈 | 이슈 수와 새로 만듦·기존 수 |
| 메시·보드 | 메시 이름(합류/새로 만듦), 핸들 접두사, 보드 경로 |
| 세션 표 | 핸들·종류·프로필·세션 이름·보드 이슈. 세션 이름은 `#/s/<이름>`, 이슈 id 는 `#/beads/<id>` 로 간다. 리뷰어는 이슈가 없다 |
| action 로그 | 접힌 표. 결과 낱말은 `생성`·`기존`·`완료`·`채택`·`건너뜀`·`보류` 로 읽는다 |

시작이 끝나면 주 버튼은 「새 fleet 시작」(패널을 닫고 다시 시작할 수 있게 한다)이고,
중간에 멈춘 시작은 「이어서 실행」으로 같은 이름·접두사로 이어진다. 폼 입력이 하나라도
움직이면 시작 패널은 사라진다 — 그 입력은 더 이상 그 fleet 을 가리키지 않는다.

## 3. beads 정렬

| 멤버 | 보드 |
|---|---|
| 루트 | epic 하나(`root`). 제목은 오프닝 태스크 첫 줄, 목표는 태스크 전체. 루트가 assignee. 루트에 `issue: none` 이면 만들지 않는다(`milestone` 프리셋) |
| `issue: lane` 그룹(내장의 리드) | 인스턴스마다 epic `lane-<id>` 를 부모 이슈 아래 만들고 assignee 로 둔다 |
| `issue: pending` 그룹(내장의 워커) | 이슈 없이 시작한다(`beads: "existing-pending"`). 부모가 자기 이슈 아래 일감 이슈를 만들어 id 를 알려 주면 `flow_input` 으로 시작 입력을 채운다 |
| `issue: none` | 이슈 없이 시작하고 보드를 뒤지지 않는다(`beads: false`) |

부모의 오프닝 태스크에는 미리 띄운 자식 목록(핸들, relation, 이슈 또는 「시작 이슈 대기」)이
실린다.

## 4. 프리셋 형식(`fleet: 1`)

```yaml
fleet: 1
name: <slug>              # 파일 이름이 된다
title: <한 줄>
description: <여러 줄>
params:                   # 실행 시 고르는 개수
  <이름>: {label, default, min, max}
root:                     # 그룹 노드
  id: <slug>              # 그룹 id. 프로필 지정의 키
  kind: coordinator | sub-lead | worker | reviewer
  label: <표시 이름>
  count: <정수 0-12> | <param 이름>      # 루트는 1
  spawn: lazy                           # 루트 바로 아래 그룹만. count 대신 max
  max: <정수 1-12> | <param 이름>        # lazy 그룹: 루트가 만들 수 있는 최대 수
  handle: "<템플릿>"      # {n} 인스턴스 번호, {parent} 부모 핸들, {id} 그룹 id
  workflow: <이름>
  inputs: {relation: independent | stacked, ...}   # v2 시작 입력
  issue: lane | pending | none          # 루트는 lane(기본, epic) | none(이슈 없음)
  task_input: <입력 이름>               # 루트만. 오프닝 태스크 첫 줄을 루트 런의 시작 입력으로
  profile / tier / model: <값>
  prompt_packs: [<팩 id>...]            # 오프닝에 더할 배포 팩(on-demand 제외, claunch-po8mi)
  task: <오프닝에 덧붙일 문장>
  children: [<그룹 노드>...]
```

검증 규칙: 루트는 reviewer 가 될 수 없다. 자식을 가지는 것은 루트, sub-lead, coordinator 다.
깊이는 `spawn.max_depth`(3) 이하다. `lane` 은 부모가 이슈를 가질 때만 쓸 수 있다(`issue: none`
인 루트의 자식은 `lane` 을 쓸 수 없다). `task_input` 은 루트에만 둔다. 인스턴스
핸들이 겹치면 거절한다. `prompt_packs` 는 claunch 가 배포하는 팩 가운데 오프닝에 실을 수 있는
것(`GET /api/prompt-packs` 의 catalog 에서 on_demand_packs 를 뺀 것)만 받고, 모르는 id·중복은
거절한다. 그 목록은 멤버의 spawn 바디(`prompt_packs`)로 가고, lazy 그룹이면 위임 행에 남아
루트가 나중에 만드는 자식의 바디로 간다(이 키가 생기기 전에 기록된 위임 행에는 없다). 내장
`milestone` 프리셋의 스케줄러·워커 노드는 `[beads]` 다. 여러 호스트로 도는 마일스톤에서 다른 호스트의
sub-lead(milestone-host-v2)가 만드는 워커는 위임 행을 거치지 않으므로, 그 정본의 relay 지시가 spawn
바디에 `prompt_packs: [beads]` 를 직접 싣는다. 기본 개수로 전개한 멤버(lazy 그룹은 `max`)가 40개를 넘으면 거절한다.

### `spawn: lazy` 그룹 — 시작 승인에 든 spawn 위임 (claunch-rlta1)

`spawn: lazy` 그룹은 launch 가 멤버를 하나도 만들지 않는다. 대신 루트 세션이 **spawn 위임**을
갖는다: 그 그룹의 `workflow` 로, launch 가 고른 프로필·모델·메시·workspace 로 최대 `max` 개까지
자식을 승인 카드 없이 만들 수 있다(사용자 결정 th-cfea91, 선택지 b). 시작 승인이 그 위임의
승인이다. 규칙(`src/claude_launcher/daemon/spawn_delegation.py`):

- 저장: launch 가 성공하면 그룹마다 `<런처 홈>/fleet/delegations.json` 에 한 행(launch 기록 id,
  holder = 루트 세션, workflow, max, 배치 값, 만든 멤버 목록)이 남는다. `GET
  /api/sessions/<루트>/children` 의 `delegations` 가 `max`·`live`(살아 있는 멤버 수)를 보여 준다.
- spawn: 루트 에이전트의 child spawn 이 그 위임 안이면(같은 workflow, 상한 안, 루트 런이 살아
  있음) 즉시 만들어지고 생성자는 launch 한 사람이다. 본문은 `workflow`·`cflow_inputs`·`name`·
  `task`·`issue_pending` 만 받는다 — workspace·worktree·role·mesh·profile·model 은 위임 행이 채우고,
  그 밖의 필드(`root`, `fork`, `connect`, `prompt_packs` …)가 오면 위임 밖이다. 위임 밖은 지금처럼
  승인 카드로 간다.
- kill: 루트가 위임으로 만든 멤버 가운데 열린 보드 이슈를 쥐지 않은 것(열린 범위의 assignee 가
  아니고 진행 중 이슈도 없음)은 카드 없이 끝난다. 결정 대기·hold 범위를 쥔 멤버나 보드가 답하지
  못하는 경우는 kill 카드로 간다.
- 해지: holder 세션이 끝났거나 루트 런(루트 그룹의 workflow)이 done/aborted 면, 다음 spawn 확인
  때 그 행이 `revoked` 가 되고 이후 spawn 은 카드로 간다.

## 4a. 프리셋이 선언하는 입력과 사전 점검 (claunch-85vet)

공통 실행 입력(2절) 밖의 값과 시작 전 확인할 조건은 프리셋 파일에 선언한다. 형식은
`fleet.py` 의 `_declaration_errors` 가 검증한다.

```yaml
inputs:
  - name: <slug>                 # 루트 런의 시작 입력 이름이 된다
    label: <표시 이름>
    kind: text | choice
    required: true | false
    candidates: milestone-epics  # choice 만. 후보를 읽는 곳
    default: <문자열> | {from: planner, key: <planner 필드>}
    help: <한 줄>
    as: <slug>                   # 선택. 루트 런의 시작 입력 이름이 입력 이름과 다를 때
preflight:
  - id: <slug>
    label: <표시 문장>
    check: epic | which | http | path | candidate-test | planner | scopes | excluded-globs
    severity: error | warning    # 선택. 기본 error. warning 은 실패해도 시작을 막지 않는다
    input: <입력 이름>           # epic 만. 명세 이름을 가진 입력
    value: "<값>"                # which·http·path. {inputs.X}, {planner.K} 치환
    cwd: "<디렉터리>"            # which 만. 상대 경로 명령의 기준
    help: <한 줄>
```

- 선언된 입력의 값은 실행 본문의 `launch.inputs`(`{이름: 문자열}`)로 온다. 선언에 없는 이름,
  비어 있는 필수 값은 `check_launch` 가 거절한다. 값은 루트 노드의 `inputs` 에 들어가 루트 런의
  시작 입력이 된다(`task_input` 보다 우선한다).
- `milestone-epics` 후보는 고른 workspace 보드의 닫히지 않은 에픽 중 `external_ref` 가
  `spec:<이름>:milestone` 인 것이다. 각 후보는 에픽 본문의 planner 블록을 읽어
  `{from: planner, key}` 기본값을 싣고(`defaults`), 화면은 후보를 고를 때 빈 칸과 이전 후보가
  채운 칸만 그 값으로 채운다. 사람이 입력한 값은 덮지 않는다.
- 점검 종류는 여덟 가지이고 모두 데몬이 직접 잰다. 프리셋에 쓴 셸 명령을 실행하는 점검은 없다 —
  프리셋 파일은 누구나 쓸 수 있고, 데몬은 그 명령을 사람의 권한으로 실행하게 되기 때문이다.

| check | 통과 조건 |
|---|---|
| `epic` | `input` 의 명세 이름으로 보드에서 마일스톤 에픽이 정확히 하나 찾아진다(`milestone.find_epic`) |
| `which` | `value` 의 첫 낱말이 실행 파일이다. 경로 구분자가 있으면 `cwd`(없으면 보드 디렉터리) 기준의 실행 가능한 파일, 없으면 `PATH` 에서 찾는다 |
| `http` | `value` URL 이 3초 안에 HTTP 응답을 준다. 401·404 도 응답으로 친다 |
| `path` | `value` 경로가 있다 |
| `candidate-test` | 마일스톤의 병합 후보 시험 명령이 있다(아래) |
| `scopes` | 지금 배정할 수 있는 범위(`milestone.state` 의 ready)가 1건 이상이다. 상세에 ready 수, 서기 확인 대기 수와 그 사유별 수(4f절), 진행 중·결정 대기·hold·미룸·선행 대기 수를 적는다(claunch-rlta1) |
| `excluded-globs` | 에픽 planner 에 `excluded_globs` 키가 있다(`none` 도 기록으로 친다). 없으면 허용 파일 밖 수정이 처음 필요한 범위에서 `milestone outside` 가 경고만 내고 고치지 않는 파일(excluded)을 가려내지 못하므로, 상세가 `claunch milestone planner --spec <명세> --set excluded_globs=<globs\|none> --by <사람>` 을 안내한다(claunch-rlta1, 사용자 사례 th-6d7a4d) |
| `planner` | 에픽 planner 의 `server`·`workspace` 로 `GET /w/<workspace>/api/health` 를 planner 토큰(`planner_token.resolve`, 스케줄러가 보내는 것과 같은 값)을 실어 부르고, 15초(`PLANNER_TIMEOUT`) 안에 JSON 2xx 를 받는다(claunch-571cs). milestone-progress 는 첫 호출이 25–90초 걸려 검사 경로로 쓰지 않는다(claunch-ck617). 토큰 없이 JSON 을 받으면(같은 호스트의 gds6) 통과한다 |

- 치환할 값이 비면(에픽이 없어 planner 가 없음 등) 그 점검은 무엇이 비었는지와 함께 실패한다.
  빈 값으로 통과하는 점검은 없다. 에픽은 찾았는데 planner 블록에 그 키가 없으면 실패 문장에
  점검의 `help` 를 붙인다. `milestone` 의 시험 명령 점검(`candidate-test`)은 에픽의 `candidate_test` 도 저장소
  `.claunch/pool.yaml` 의 `test` 블록도 없을 때만 실패하고, 실패 문장이 `pool.yaml` 을 먼저,
  이어서 에픽 명령(`claunch milestone planner --spec <명세> --set candidate_test='<명령>'`)을 적는다.
  저장소는 고른 workspace 의 등록 경로(보드 디렉터리)다. 에픽에 기록된 `planner.repo` 는 읽지 않는다
  (claunch-2qae0). 내장 `milestone` 프리셋은 이 점검을 `severity: warning` 으로 선언한다: 실패하면
  화면이 그 행을 경고(`!`)로 그리고 「경고 n건 — 시작할 수 있다」를 보이며, 시작은 막지 않는다. 시험
  명령은 첫 병합 후보에서야 필요하기 때문이다.
- `planner` 점검의 실패 문장은 사유로 시작한다(claunch-571cs): `planner 토큰 미설정`(토큰 없이 relay
  로그인 페이지나 401 이 돌아옴. claunch Settings 의 planner 토큰을 안내), `planner 토큰을 읽을 수 없다`,
  `relay 로그인 관문`(토큰을 실었는데도 HTML 또는 `X-Relay-Auth`), `gds6 가 planner 토큰을 거절했다`
  (401 JSON), `응답 지연(시간 초과 15s)`, `연결 불가`, `TLS`, `JSON 이 아닌 응답`, 그 밖의 `HTTP <코드>`.
  토큰 값은 문장에 넣지 않는다. 내장 `milestone` 프리셋의 `planner-server` 행이 이 점검이고 `severity` 는
  기본값(`error`)이라 실패하면 시작을 막는다.
- 내장 `milestone` 프리셋은 `scopes`·`excluded-globs` 를 `severity: warning` 으로 선언한다. ready 가
  0 이어도 스케줄러는 시작해서 기다리고, `excluded_globs` 가 없어도 첫 범위는 시작할 수 있기 때문이다.
  `scopes` 가 보드를 읽지 못하면 그 행만 실패로 그리고 이유를 적는다.
- `as` 를 준 입력은 실행 본문에서 그 이름으로 와도 받는다(`fleet.normalize_inputs`). 값은 입력
  이름으로 옮겨 검사하고, 루트 런에는 `as` 이름으로 넘긴다(`fleet.run_input`).
- `milestone-epics` 후보는 planner 블록의 표시용 값 `summary`(`[{key, label, value}]`,
  `fleet_preflight.summary_of`)를 싣는다. 화면은 이 값을 고른 후보 아래에 읽기 전용으로 보인다.
- `POST /api/fleet/launch` 는 같은 점검을 다시 돌리고, `warning` 이 아닌 점검이 하나라도 실패하면
  아무것도 만들지 않고 400 `{preflight_error: true, preflight: [...]}` 로 답한다
  (`fleet_preflight.blocking`). 응답의 `ok` 는 「막는 행이 없다」이고, 각 행은 `severity` 를 싣는다.

## 4b. 실행 기록

import 까지 간 launch 는 끝까지 갔든(`ok: true`), 중간에 멈췄든(`ok: false` + 만들어진 세션),
사전 점검에서 거절됐든 `<런처 홈>/fleet/launches.jsonl` 에 한 줄을 남긴다
(`daemon/fleet_launches.py`). 한 줄은 `id`(`fl-…`), `at`, `by`, `preset`, `launch`, `inputs`,
`spec`(work spec 이름), `mesh`, `workspace`, `board`, `sessions`, `ok` 와 해당할 때
`error`·`proposal`·`preflight` 를 싣는다. `GET /api/fleet/launches?limit=N` 이 최신순으로
읽는다(최대 200).

## 4c. 현황 화면 — 선언된 `status`·`actions` (claunch-n5fvj)

Fleet 페이지의 **현황** 탭(`#/fleet/status`)은 왼쪽에 실행 기록(4b절)을, 오른쪽에 고른 기록의
현황을 그린다. 현황은 `GET /api/fleet/launches/{id}/status` 이고 탭이 보이는 동안 30초마다 다시
읽는다. 무엇을 그릴지는 그 기록의 프리셋이 선언한다.

데몬은 launch 마다 마지막 답을 둔다(`fleet_status.STATUS_TTL`, 10초). 그보다 젊은 답은 그대로
돌려주고, 오래된 답도 즉시 돌려주면서 뒤에서 새 답을 하나만 만든다. 답이 아직 없을 때만 계산을
기다린다. 응답의 `cache: {age_s, refreshing}` 가 그 답의 나이와 새 답을 만드는 중인지를 적는다.
계산이 실패하면 지난 답을 유지한다(claunch-nczcp). 범위 표는 보드를 export 한 번으로 읽는다
(`milestone._Snapshot.load_board`). export 에 빠진 이슈(message)에 의존하는 범위 행은 `show` 로
다시 읽고, 라벨 목록은 `list --all` 이 내지 않는 gate 를 뺀다.

응답의 `timings` 는 그 답을 만든 계산의 단계별 시간(초)과 합계 `total` 이다(claunch-hu9f6).
단계 이름은 `sessions`, `root_run`, `board_export`, `planner_of`, `scope_rows`, `state`,
`human_steps`, `progress`, `planner_panel`, `threads`, `actions` 이고, 그 기록이 선언하지 않은
단계는 빠진다. 합계가 `fleet_status.SLOW_BUILD_LOG_S`(5초) 이상인 계산만 daemon.log 에
`slow fleet status build <id>: ...` 한 줄을 남긴다. 탭이 열려 있는 동안 계산이 10초마다 돌기
때문에 모든 계산을 기록하면 로그가 계속 늘어난다. gds6 진행률과 clerk 기록 읽기는 planner 블록만
있으면 되므로, planner 를 읽은 직후 별도 스레드에서 시작하고 그동안 보드를 읽는다. 두 읽기는
`planner_http` 의 키별 락과 캐시를 그대로 쓰고, 보드 snapshot 은 계산하는 스레드 하나만 읽는다.
먼저 시작한 진행률 읽기가 예외를 내면 진행률의 gds6 두 칸만 `gds6 응답 오류` 로 그린다.

beads.remote 가 다른 머신으로 보내는 보드도 export 한 번으로 읽는다(claunch-xd5bn). 요청 쪽
`claunch beads export -o <파일>` 은 로컬 export 와 같은 호출 정책 검사를 통과한 뒤 relay 연산
`export.rows` 한 번으로 보관 쪽에 간다. 보관 쪽 데몬은 `bd serve` 를 거치지 않고 자기 `bd` 로
자기 임시 파일에 export 한 뒤 그 파일의 바이트를 응답에 담는다(`file_carry.pack`: 내용, 바이트 수,
sha256). 요청 쪽은 바이트 수와 sha256 을 확인한 뒤 `-o` 경로에 쓴다. `-o` 경로는 relay 를 건너가지
않고, 보관 쪽은 호출자에게서 인자를 받지 않는다. 한 응답의 상한은 64 MiB(`file_carry.MAX_BYTES`)
이고, 시간 상한은 보관 쪽 `bd` 20 s 와 relay 왕복 30 s 다. 이 응답은 `peer_file` 과 같은 공용
전송 형식(형식 버전 `format`)이며, 형식과 분할 전송 규칙은
[mesh-design.md의 「Moving a whole file」](mesh-design.md#moving-a-whole-file-across-the-relay-claunch-xd5bn1)
에 있다. `export.rows` 는 분할하지 않고 한 응답으로 둔다.

다음 경우에는 export 를 쓰지 않고 종전의 `show` 묶음 읽기로 돌아간다(`load_board` 가 False).
상태 계산은 실패하지 않는다.

- 보관 쪽 데몬이 이 변경 전의 코드라서 `export.rows` 를 모른다.
- 응답이 시간 상한이나 relay 서버의 크기 상한에 걸렸다. relay 서버(저장소 밖)의 크기 상한 값은
  확인되지 않았다.
- 받은 내용이 바이트 수나 sha256 과 맞지 않는다.

**반영 경로.** 효과는 보관 쪽 데몬이 이 코드를 돌릴 때만 난다. 이 변경이 master 에 착지한 뒤
사람이 보관 쪽(shelter-zero-2 보드는 D06, shared-daemon-main) 체크아웃을 갱신하고 그 데몬을
재기동한다. 에이전트는 데몬을 재기동하지 않는다. 그 전까지는 위의 첫 번째 경우에 해당하므로
속도가 종전과 같다. claunch 보드 규모(export 24.9 MB, 2096행)를 원격 보드로 쓰는 경우는 측정하지
않았다.

```yaml
status:
  - id: <slug>
    label: <표시 이름>
    run: milestone | planner | workers   # 데몬이 그리는 내장 보기의 이름
    help: <한 줄>
actions:
  - id: <slug>
    label: <버튼 이름>
    run: "report <task>" | "select <option>" | "input <런 입력>" | "reap <lazy 그룹>"
       | "cap <lazy 그룹>" | "attach <lazy 그룹 | all>"
    help: <한 줄>
```

- `run` 은 명령이 아니라 내장 종류의 이름이다. 4a절의 점검과 같은 이유로, 프리셋에 쓴 셸
  명령을 데몬이 실행하는 경로는 없다. `status.run` 은 `fleet.STATUS_KINDS` 중 하나이고
  `milestone`·`planner` 는 `candidates: milestone-epics` 입력이 있어야 한다(명세 이름을 그
  입력에서 읽는다). `workers` 는 `spawn: lazy` 그룹이 있어야 한다. `actions.run` 은
  `report <task 이름>`, `select <선택지 이름>`, `input <런 입력 이름>`, `reap <lazy 그룹 id>`,
  `cap <lazy 그룹 id>`, `attach <lazy 그룹 id | all>` 이고, `reap`·`cap`·`attach` 가 가리키는 그룹은
  루트 아래의 `spawn: lazy` 그룹이어야 한다(claunch-rlta1, claunch-q2f9b). `attach all` 은 모든
  lazy 그룹이다.
- `milestone`: 범위별 상태 표(`milestone.scope_rows`). 상태는 대기·진행·결정 대기·병합 후보·
  통합됨·실패(미룸) 여섯이고, 담당 워커, 브랜치, 설계 기준 SHA, 설계 run 을 싣는다. 결정 대기
  범위가 있으면 표 위에 배너가 서고, 표 아래에 워커별 배정(`state` 의 `assignments`)이 나온다.
  보류(hold) 중인 범위 아래에는 보류 사유(마지막 `HOLD:` 코멘트의 사유를 쓴 그대로)와, 루트
  세션의 열린 스레드 가운데 제목에 그 범위 id 가 든 것(스케줄러가 사용자에게 연 질문)의 링크가
  붙는다(`fleet_status.attach_threads`). 링크는 그 스레드를 세션 화면에서 연다.
- `planner`: 에픽의 `planner.kind` 가 `gds6` 이면 진행 중인 범위마다 설계 run 의 id·단계·
  phase·질문 수를 보여 준다(`planner_http.gds6_panel`). gds6 접근은 `GET` 만이고 엔드포인트는
  planner HTTP 계약 v2(claunch-n73rk)의 `/w/<ws>/api/delivery/<run>` 과, 보드에 run id 가
  아직 없는 결정 대기 구간을 위한 `/w/<ws>/api/delivery?frame_id=<frame>` 두 개뿐이다. 프레임의
  run 중 그 범위의 것(root 가 `…/scope-<id>` 이거나 branch 가 같은 것)만 고른다. phase 가
  `reviewing` 이고 질문이 있으면 결정 대기로 강조하고 설계 진행 화면 링크를 단다.
- 링크 주소는 `daemon.fleet_planner_public`(`{planner.server: 공개 주소}`, 예:
  `{"http://127.0.0.1:8888": "https://relay.example/t/gds6"}`)의 공개 주소로 만든다. 표에 그
  서버가 없고 `planner.server` 자체가 https 이며 루프백·사설·link-local 주소가 아니면 그 주소를
  공개 주소로 쓴다(`planner_http.server_public`, 사용자 결정 ①, claunch-9xahu). 둘 다 아니면 링크
  대신 「공개 주소 미설정」을 보이고 서버의 내부 주소를 내지 않는다. 토큰·자격 증명은
  어느 주소에도 싣지 않는다 — 사용자·암호가 들어간 주소는 거절한다.
- 링크(claunch-9xahu): 범위 행의 이슈 id 는 `#/beads/<id>`, 공개 주소가 있으면 그 옆에 gds6
  frame 화면(`/w/<ws>/plane/#/frames/<frame>`)을 단다. 막힌 이유 줄은 그 이유가 가리키는 범위마다
  같은 두 링크를 단다(`blocker.scopes`). 설계 패널의 run 행은 결정 대기가 아니어도 frame 링크를
  단다. 세션 목록의 세션 이름은 `#/s/<세션>` 이다.
- planner 가 응답하지 않으면 패널만 「닿지 않음」이고 범위 표·세션·동작은 그대로 그려진다.
- 세션 목록은 기록의 세션마다 상태와 지금 서 있는 런의 노드를 보여 준다. 루트는 부모가 fleet
  밖인 세션이다. 기록의 세션 뒤에는 fleet 이 나중에 만든 세션(스케줄러가 띄운 워커 등)을
  「나중에 생성」으로 붙인다: 기록 세션의 자손 중 종료되지 않았고 프리셋이 선언한(또는 기록
  세션이 돌리는) workflow 의 런을 가진 세션이다. 리뷰어나 일회성 자식처럼 그런 런이 없는 세션은
  넣지 않는다(`fleet_status.fleet_sessions`, claunch-9xahu). 워커 블록은 위임으로 만들지 않은
  그 워커도 한 행으로 보이고(그 행에 `delegated: false` 가 온다), 여기서 정리하지 않는다.
- 「동시 진행」은 루트 런의 `concurrency` 입력이다. 상태 빌드는 루트 런을 마일스톤 상태보다 먼저
  한 번 읽고(`fleet_status.read_root_run`), 그 입력으로 `milestone.state(concurrency=…)`를 계산한다 —
  그래서 `next`(배정 여부)와 표시된 동시 진행이 같은 값을 쓴다. 같은 런을 동작 목록에 넘기므로 런을
  다시 읽지 않는다. 런이 없거나 읽지 못하면 기본값 1(`milestone.DEFAULT_CONCURRENCY`)로 계산한다.
  스케줄러 자신의 `milestone.state` 호출은 이 경로와 관계없다.
- 동작은 사람의 것이다. 버튼은 확인 창을 거쳐 `POST /api/fleet/launches/{id}/actions/{aid}`
  를 보내고, 데몬은 루트 런(scope 에 `~`·`+` 가 없는 런)의 열린 task 를 사람으로 보고하거나
  열린 선택지를 사람으로 고른 뒤 그 세션을 깨운다. 열려 있지 않은 동작은 비활성 버튼과 이유로
  보인다. 에이전트 호출자는 403, 열려 있지 않으면 409.
- 누름은 현황 전체를 다시 계산하지 않는다(claunch-3gvfu). 데몬은 요청 본문을 먼저 읽고,
  `fleet_status.action_view` 로 판정에 필요한 사실(세션, 루트 런, 위임; `reap`·`cap` 이면 범위
  현황)만 캐시 없이 새로 읽는다. 버튼을 그리는 현황과 누름은 같은 판정 함수(`actions_of`)를 쓴다.
  화면은 이 요청을 180초까지 기다리고, 시간이 초과되면 「데몬이 이미 반영했을 수 있다」는 안내와
  함께 현황을 다시 읽는다. 어느 경우든 버튼의 진행 표시는 풀린다.
- `workers`(claunch-rlta1): 이 launch 의 위임(`spawn_delegation.of_launch`, 해지되지 않은 것)이
  만든 워커 가운데 아직 세션인 것마다 class(`milestone.workers`: idle·active·parked), 쥔 범위,
  정리 가능 여부(`reapable`, idle 일 때만)와 이유를 싣고(`fleet_status.workers_status`), 위임마다
  상한·살아 있는 수, 전체 여유(`room`)를 싣는다. 범위 현황을 읽지 못하면 어느 워커도 정리 가능으로
  표시하지 않는다. 화면은 워커 표를 그리고, 범위를 쥔 워커의 정리 버튼은 비활성 + 이유
  (「범위를 쥐고 있다: s2(진행 중)」)로 보인다. 워커를 더하는 버튼은 없다 — 워커는 스케줄러가 위임
  상한까지 만든다(사용자 결정 th-cfea91).
  쥔 범위가 전부 candidate 이면(작업자의 `SCOPE REPORT` 가 마지막 배정·후보 실패보다 새로워
  스케줄러가 병합할 결과가 있다) 그 워커의 class 는 `merging` 이고 칩은 「병합 대기」다
  (claunch-einu7 항목 2a, `fleet_status.WORKER_MERGING`). 판정 함수 `milestone.workers` 의 class 는
  그대로 idle·active·parked 이고 `merging` 은 화면의 말이다 — 정리 가능 여부를 바꾸지 않는다.
  candidate 와 진행 중 범위를 함께 쥔 워커는 `active` 다.
  워커 블록의 첫 줄은 상한 줄이고 늘 그린다(claunch-q2f9b): 위임이 있으면 「워커 상한 N · 살아
  있음 n · 여유 k」, 상한을 살아 있는 워커 수보다 낮춘 경우는 「여유 0(초과 n)」(`workers.over`)이다.
  위임이 없으면 「워커 상한: 없음(위임 없음) — <이유>」이고 이유는 `workers.why` 다(위임이 없으면 「이 launch
  에는 위임이 없어 새 워커는 모두 승인 카드」, 해지됐으면 그 해지 사유). 동시 진행
  (`concurrency`)은 그다음 줄이다. 행마다의 「위임 없음」 칩은 그 블록에 위임이 하나도 없을 때
  그리지 않는다 — 상한 줄이 이미 같은 말을 한다(claunch-einu7 항목 2c). 위임은 있는데 그 위임이
  만들지 않은 워커일 때만 칩이 선다.
- `input <이름>`: 사람이 루트 런의 시작 입력을 바꾼다(`runtime.set_input`, caller user — 엔진이
  `set_by`·형식을 검사한다). 본문은 `{value}` 이고, 화면은 지금 값을 채운 입력 창을 띄운다. 루트
  런에 그 입력이 없으면 비활성이다. `concurrency`(`fleet_status.CAPPED_INPUT`)를 위임 상한보다 크게
  바꾸면 409 `{needs_cap: {max, wanted, ceiling, delegation, group}}` 로 답하고 아무것도 쓰지 않는다.
  화면이 「워커 상한도 함께 올릴까」를 물어 같은 요청을 `cap: true` 로 다시 보내면 입력을 쓴 뒤
  위임 행의 `max` 를 올리고(`spawn_delegation.set_max`, 행의 `max_changes` 에 기록) 응답에
  `cap: {delegation, max}` 를 싣는다. 상한은 프리셋 param 의 `max`(`ceiling`, 내장 `milestone` 은 6)를
  넘지 못한다 — 넘는 값은 확인해도 409 다(사용자 결정 D1, th-cfea91 m-5cbb8540). 프리셋이 그
  최대값을 선언하지 않으면 상한을 올리지 않고 409 로 거절한다(#2265 리뷰). 입력을 쓰면
  루트 세션에 `NUDGE_CFLOW2_INPUT_SET` 을 보낸다.
- `cap <그룹>`(claunch-q2f9b): 사람이 그 그룹 위임 행의 `max` 를 정한다. 본문 `{value}`, 범위는 1
  이상 프리셋 param 의 `max`(`cap_ceiling`) 이하이고 벗어나면 409, 최대값을 선언하지 않은 프리셋도
  409 다. 값이 루트 런의 `concurrency` 보다 낮으면 409 `{needs_confirm: {kind: "below_concurrency",
  value, concurrency, max, live, ceiling}}` 로 답하고 아무것도 쓰지 않는다. 화면이 확인을 받아
  `confirm: true` 로 다시 보내면 `spawn_delegation.set_max` 로 기록한다(`max_changes`). 응답은
  `cap: {delegation, max, live, over}` 다. 살아 있는 워커보다 낮춰도 워커를 끝내지 않는다 — 다음
  spawn 만 `spawn_delegation.match` 가 상한에 걸려 승인 카드로 간다. 그룹에 위임이 없으면 비활성이고
  이유는 「먼저 「워커 위임 붙이기」로 위임을 붙인다」이다.
- `attach <그룹 | all>`(claunch-q2f9b): 위임 없이 launch 된 기록(claunch-rlta1 이전)에 위임을
  붙인다. 해지되지 않은 위임이 이미 있는 그룹은 대상이 아니고, 대상이 없으면 비활성이다. 위임 행은
  실행 기록에 남은 launch 값(`name`·`prefix`·`params` 포함)을 **지금 프리셋**으로 다시 펼친
  `fleet.expand` 의 행이다(`fleet_status.attach_plan`, launch 경로의 `fleet_api.delegate` 와 같은
  행에 worktree 템플릿을 붙인다). 그 위임의 holder 는 이 launch 의 루트이고, 다시 펼친 루트 이름이
  기록의 루트와 다르면 409 로 거절한다. 기록의 세션 가운데 이름이 그룹의 handle 규칙
  (`<mesh>-<prefix>-w<n>`)에 맞고 **부모가 루트인** 세션만 `created` 로 편입하고, 다른 세션은
  `skipped` 와 이유로 보인다. 끝난 세션도 편입하지만 살아 있는 수에는 들지 않는다. 첫 요청은 쓰지
  않고 409 `{needs_confirm: {kind: "attach", holder, rows}}` 로 생길 행(그룹·워크플로·상한·편입할
  워커·제외한 세션) 전부를 돌려주며, 화면이 그 목록을 확인 창에 나열하고 확인을 받은 뒤
  `confirm: true` 로 보내야 쓴다(`fleet_status.apply_attach` — `record` 뒤 `add_created`).
  부착은 사람의 동작이다: 에이전트가 스스로 위임을 만드는 경로는 없다.
- `cap`·`attach` 는 대시보드 로그인 쿠키로 들어온 요청만 받는다(`person_refusal`). 토큰 요청(셸,
  MCP 서버, 에이전트 세션)과 에이전트·cflow 를 밝힌 요청은 403 이다.
- `reap <그룹>`: 본문 `{session}`. 그 세션이 이 launch 의 그 그룹 워커이고 `workers` 가
  `reapable` 로 표시한 경우에만 사람의 kill 로 끝낸다(활성 이슈를 쥔 세션은 데몬의 정리 요청 뒤
  종료 — `_winding_down`). 아니면 409 와 이유. 에이전트가 스스로 워커를 끝내는 경로는 스케줄러의
  `kill`(위임 안이면 카드 없음, 4절 `spawn: lazy`)이고 이 동작과 별개다.
- 내장 `milestone` 프리셋은 `scopes`(milestone)·`planner`·`workers` 현황과 `wake`(스케줄러 깨우기,
  `report woke`)·`stop`(스케줄러 정지, `select stop`)·`concurrency`(`input concurrency`)·
  `fail-limit`(`input fail_limit`)·`reap`(`reap w`)·`cap`(「워커 상한」, `cap w`)·`attach`(「워커 위임
  붙이기」, `attach all`) 동작을 선언한다. `reap` 은 동작 줄이 아니라 워커 표의 행마다 그린다.

### 4d. 세션 화면의 Fleet 창 (claunch-zjbjs)

마일스톤 fleet 실행의 스케줄러나 워커 세션의 머리줄에는 **⚑ fleet** 버튼이 있다. 누르면 그
세션이 속한 실행의 현황(4c절)이 분할 창으로 열린다. 띄우기·전체 화면은 다른 창과 같다.

- 창을 그리는 함수는 현황 탭과 같다(`FleetPage.statusView`, 동작은 `FleetPage.pressAction`).
  범위 표·planner 패널·세션·동작과 동작의 확인 단계, 공개 주소 미설정이면 링크를 내지 않는
  규칙이 두 곳에서 같다.
- 어느 세션에 버튼을 낼지는 `GET /api/fleet/members`(`fleet_status.members`)가 정한다. 실행
  기록(4b절)의 `sessions` 에 이름이 있고 그 프리셋이 `milestone` 현황을 선언한 세션만 답에
  든다. 한 세션이 두 기록에 있으면 최신 기록이다. 역할은 루트(부모가 그 실행 밖)가
  `scheduler`, 나머지가 `worker` 다. 기록에 없는 세션에는 버튼이 없다.
- 워커 세션의 창에서는 `milestone.state` 의 `assignments` 가 그 세션에 준 범위가 표의 맨 위로
  오고 강조되며, 표 위에 「<세션> 이 맡은 범위」 줄이 선다.

### 4e. 진행률 막대·막힌 이유·누를 것 (claunch-t9sda)

현황의 `progress`(`fleet_status.progress`)가 마일스톤 하나의 진행을 네 칸으로 싣고, 창이 그것을
막대로 그린다. 모두 읽기 전용이다. 승인은 각 카드의 사람 경로 그대로다(docs/milestone.md 「사람
단계」).

| 칸 | 수 | 출처·링크 |
|---|---|---|
| 설계 | `design.counts` 의 (covered + excluded) / features, 보조 줄 「남음 N · 제외 N」 | gds6 `GET /w/<ws>/api/milestone-progress`, 링크는 공개 주소 아래 규칙 목록 |
| 구현 | `implementation.runs` 의 done / 전체, 보조 줄 「규칙 구현 I · 진행 중 P / R」(gds6 응답에 `implementation.status.in_progress` 가 없으면 「규칙 구현 I/R」, 그 뒤에 master 밖, 원장 읽기 실패) | 같은 gds6 응답 |
| 착지 | 에픽 범위 닫힘 / 전체, 보조 줄 「에픽 E · 진행 N」 | 보드, 링크 `#/beads/<에픽>` |
| 확인 | 「한 판 확인」 승인·병합 두 단계 | 같은 화면의 확인 카드 |

- gds6 응답 모양은 gds6-8mndu 의 CONTRACT v1 이다. `planner_http.milestone_progress` 가 읽고
  timeout 은 20초(`PROGRESS_TIMEOUT`; 2026-12-14 실측 4.2/4.2/11.7초에서 3초 제한이 응답하는 gds6
  를 닿지 않음으로 셌다, claunch-9xahu), (server, workspace)마다 30초 캐시한다(오류 결과도 캐시). 캐시가 빈 때 여러
  build 가 함께 들어와도 키별 lock 으로 gds6 요청은 한 번이다. 창이 다시 그려질 때마다 gds6 를
  부르지 않는다.
- gds6 가 답하지 않으면 설계·구현 칸만 비우고 사유를 적는다: 「gds6 응답 느림(시간 초과 20s)」
  (제한 안에 답이 없음, 칸 상태 `slow`), 「gds6 응답 없음」(닿지 않음),
  「gds6 인증 거절」(401·토큰 오류), 「gds6 응답 오류」, 「gds6 에 이 마일스톤 없음」. 착지·확인
  칸은 그대로 그린다.
- 막힌 이유 한 줄은 앞에서부터 하나다: gds6 의 blocker(no_scopes, all_excluded, unassigned_rules,
  run_failed, decision_wait, landing_wait) → 범위 결정 대기·실패·보류·착지 대기 → 확인 대기·LAND
  FAILED·병합 대기·확인 요청. 차례(사람·에이전트)와 그 일을 하는 자리의 링크가 함께 선다.
  에이전트 차례의 병합·확인 요청에는 스케줄러 세션 이름이 붙는다.
- 앞의 하나가 뒤의 것을 가리지 않는다(claunch-einu7 항목 2b): gds6 의 blocker 가 서면 그 줄이
  `progress.blocker` 이고(필드는 그대로다), 그 뒤에 서 있던 범위 차단 줄이 `progress.blocker.also`
  배열에 함께 온다. 화면은 그것을 「뒤에 막힌 것」 줄로 하나 더 그린다. 지금은 gds6 줄 하나만
  서고 뒤가 비면 `also` 키가 없다.
- gds6 의 blocker 가 `run_failed` 이면 그 줄에 `scopes` 가 실린다(claunch-einu7 항목 1): 패널이 읽은
  전달 실행 가운데 실패한 것(`phase: failed` 또는 `status: stopped`)마다 `{id, link, frame_link}` 로,
  id 는 실행의 범위, `link` 는 그 프레임의 배달 탭, `frame_link` 는 프레임 화면이다. `count` 는 그
  목록의 길이로, 목록과 같은 읽기에서 세어 줄과 링크가 어긋나지 않는다. 패널이 답하지 않았으면
  `scopes` 는 빈 목록이고 `count` 는 gds6 가 준 값을 그대로 쓴다.
- 창 맨 위 「누를 것 N건」은 이 실행 세션(기록의 `sessions` 와 현황의 세션)의 대기 중 spawn·kill
  요청과 런 게이트(답, 선택, 연장, 이동 요청 등), 그리고 사람을 기다리는 「한 판 확인」
  (`awaiting`, `closed-unapproved`, `land-failed`)을 모은다. 항목을 누르면 게이트는 알림 패널의
  그 행으로(`gateGoTo`), 확인은 같은 화면의 카드로 이동한다. 여기서 승인하지 않는다.
- 시험: `tests/test_fleet_status.py` 의 progress 절, `tests/web/fleetprogress_browser.cjs`(다크·라이트).

### 4f. 서기 확인 기록의 카드 줄 (claunch-bf53p)

스케줄러는 gds6 서기의 범위별 정합성 확인 기록을 읽기만 해서 배정을 막고(규칙은
docs/milestone.md 「서기 확인 기록이 배정을 막는다」), Fleet 은 그 판정을 두 자리에 그린다.

- **범위 카드 사유 줄**: `milestone.scope_rows` 의 행마다 `clerk`(`kind`, `text`, `wait`,
  `stale_wait`, `unchecked`, `unlock`)가 실리고, 표의 그 범위 아래 줄에 「서기: <문구> — 해제:
  <무엇이 푸는가>」로 그린다. 보류 사유와 같은 자리다. 서버에 닿지 못한 실행은
  「GDS6 UNREACHABLE — 확인 기록을 읽지 못했다(범위 실패 아님)」, 그 창 안에서 배정된 범위는
  「확인 못 한 채 배정됨 — …」으로 시작한다(`CLERK UNCHECKED` 코멘트가 근거다).
- **기다리는 사유**(claunch-rlta1, D2 s6451 m-3646f70f): 기록과 함께 서기 대기열
  `GET /w/<ws>/api/clerk/pending?milestone=<M>` 을 읽어(`planner_http.clerk_pending`) 기다리는 범위마다
  `reason` 을 단다. 프레임이 `blocked[]`(`{frame_id, error}`)에 있으면 `server_blocked`(서버 막힘,
  `server_error` 에 그 오류), `harvest[]`·`recheck[]`(프레임 id 문자열 목록, 2026-12-09 shelter-zero M1
  실측)에 있으면 `clerk_pending`(서기 대기), 둘 다 아니고 기록이 통과가 아니면 `design_stopped`(설계
  단계에서 멈춤 — 설계가 움직여야 서기가 기록할 것이 생긴다), 대기열을 읽지 못하면 `unknown`(추정하지
  않는다). `state` 의 `clerk` 가 `reasons`(범위별)·`reason_counts`·`errors`·`queue_state` 를 싣는다.
- **막힌 이유 한 줄**(4e절): 기다리는 범위가 있으면 `clerk_wait` 이 서고, 메시지가 범위 id 와
  종류를 싣고(`s1(open_flags_now)`) 뒤에 「사유: 서버 막힘 n, 설계 단계에서 멈춤 n」과 첫 서버 오류를
  붙인다. 사유에 `server_blocked`·`design_stopped` 가 있으면 차례는 사람이다. 사유가 그 둘뿐이면 문구는
  「서기 확인 대기」 대신 「확인 기록 대기 — 서기가 기록할 차례가 아니다」다. 하루 넘게 재확인 없는 열린 짚기가 있거나 서기가
  stopped·absent·unknown 이라 스스로 다시 기록할 수 없으면 차례가 사람으로 바뀐다 — unknown 은
  행(세대)은 있는데 라이브 상태를 읽지 못한 경우라 문구가 「서기 상태를 읽지 못했다(사람이 확인)」다.
  확인 없이 배정된 범위만 남았으면 `clerk_unchecked`(사람 차례)다.
- **설계 전 통과**(claunch-rlta1, gds6-0qw1.9.1): 설계 잡이 하나도 적용되지 않은 범위의 기록 행은
  `pass_markers: [{line, reason}]` 를 싣는다(표식이 있을 때만 키가 있다. 2026-12-09 shelter-zero M1 실측
  224행 중 218행, `artifact_unprocessed`). 판정은 그대로 통과이고 배정도 바뀌지 않는다. 범위 행의
  `clerk.pass_markers` 가 그 목록이고, 사유 줄은 「설계 전 통과 (판 rN) — <reason>」, 표의 상태 칸에
  「설계 전 통과」 칩(점선, 툴팁에 reason)이 붙는다.
- **「한 판 확인」 카드**: `check_request` 의 `clerk`(판 번호·서기 세션·닫힌 범위별 문구)를 카드가
  「서기 확인 기록」 목록으로 그리고, 기록을 읽지 못했으면 「기록 없이 승인하게 된다」를 적는다.
- 읽기는 `planner_http` 의 세 GET(기록·세션·대기열, 30초 캐시)이고, 창이 다시 그려질 때마다 gds6 를 부르지 않는다.
- 시험: `tests/test_milestone_clerk.py`.


## 5. 저장 위치와 HTTP

사용자 프리셋은 `<런처 홈>/fleet-presets/<name>.yaml` 에 저장된다. 내장 프리셋과 같은 이름으로
저장하면 그 파일이 내장을 대신하고, 지우면 내장이 다시 보인다.

| 경로 | 동작 |
|---|---|
| `GET /api/fleet/presets` | 프리셋 목록(그룹·기본 개수의 멤버 포함), kind·issue 모드·tier 목록 |
| `PUT /api/fleet/presets/{name}` | `{yaml}` 또는 `{doc}` 저장. 이름이 주소와 다르면 400 |
| `DELETE /api/fleet/presets/{name}` | 사용자 프리셋 삭제 |
| `POST /api/fleet/check` | 편집기의 실시간 검증. 읽을 수 없는 텍스트만 400 |
| `POST /api/fleet/expand` | `{preset|yaml|doc, launch}` → work spec, 멤버, plan, 보드 |
| `POST /api/fleet/inputs` | `{preset, workspace}` → 선언된 입력과 `choice` 입력의 후보(`choices`, `error`) |
| `POST /api/fleet/preflight` | `{preset, launch}` → `{checks: [{id, label, check, ok, detail}], ok}` (4a절) |
| `POST /api/fleet/launch` | 같은 입력으로 import. 에이전트 호출자는 기본값에서 403(`permissions.fleet.launch`). 사전 점검 실패는 400 + `preflight_error`. 중간 정지는 409 + `log`, `resumable` |
| `GET /api/fleet/launches` | 실행 기록(4b절), 최신순 |
| `GET /api/fleet/members` | 세션별 소속 마일스톤 실행 `{members: {<세션>: {launch, preset, role, root, at}}}`(4d절) |
| `GET /api/fleet/launches/{id}/status` | 그 기록의 현황: 범위 표·planner 패널·세션·동작(4c절), 사람 단계(`human_steps`), 진행률(`progress`, 4e절). 없는 기록은 404 |
| `POST /api/fleet/launches/{id}/actions/{aid}` | 선언된 동작. 에이전트 호출자는 403, 없는 동작 404, 열려 있지 않으면 409(4c절) |
| `POST /api/fleet/proposals` | 에이전트의 실행 제안 `{session, preset, launch, reason}`. launch 와 같은 검사를 거친다(7절) |
| `GET /api/fleet/proposals[/{id}]` | 제안 목록(`?status=pending`)·한 건 |
| `POST /api/fleet/proposals/{id}/decline` | 사람의 거절 `{reason}`. 에이전트 호출자는 403 |
| `POST /api/fleet/proposals/{id}/withdraw` | 제안한 세션의 철회 `{session}` |
| `POST /api/fleet/import-proposal` | `{name, workspace, project, profile}` → import 한 마일스톤 명세의 실행 제안. `{status: filed\|skipped\|refused, why, epic, ...}`(7a절). `claunch spec import` 가 부른다 |
| `GET /api/fleet/milestone-queue` | 마일스톤 대기열 `{rows, wait}`(7b절). 행에는 명세 원문이 없고 `size` 만 있다 |
| `POST /api/fleet/milestone-queue` | `{yaml, workspace?, profile?, filename?}` → 대기열 끝에 넣는다. 마일스톤 명세가 아니거나 검사 실패거나 세션을 세우는 명세(agents, leader.mode ≠ none)면 400, 같은 이름이 대기·실행 중이거나 그 에픽의 스케줄러가 돌면 409, 에이전트는 403(`permissions.spec.import`) |
| `POST /api/fleet/milestone-queue/{id}/move` | `{to: up\|down\|<index>}` 대기 중인 행끼리 순서를 바꾼다. 시작한 행은 409 |
| `DELETE /api/fleet/milestone-queue/{id}` | 행을 뺀다. `starting`·`running` 은 409. 보드에는 아무것도 쓰지 않는다 |
| `POST /api/fleet/milestone-queue/next` | 「다음 시작」: 실행 중인 행을 끝남으로 두고 다음 행을 시작한다 |
| `GET /api/fleet/epics?workspace=<이름>` | 에픽 관리(7c절): 그 workspace 보드의 열린 마일스톤 에픽 `{epics: [{spec, issue, title, status, planner, planner_error, children, open_children}], editable, board_dir}`. workspace 가 없거나 등록되지 않았으면 400 |
| `POST /api/fleet/epics/{spec}/planner` | `{workspace, set: {<키>: <값>}}` → `milestone.set_planner`(`claunch milestone planner --set` 과 같은 함수). `{ok, epic, changed}`. 고칠 수 없는 키·빈 값·없는 에픽은 400, 에이전트는 403(`permissions.spec.import`) |
| `POST /api/fleet/epics/{spec}/close` | `{workspace, reason?}` → 에픽을 닫는다. 그 에픽의 스케줄러가 살아 있으면 409(`running`), 이미 닫혔거나 없는 에픽은 400, 에이전트는 403 |
| `POST /api/fleet/epics/{spec}/delete-preview` | `{workspace, allow_outside?}` → 에픽 삭제(7c절)의 미리보기 `{preview: {spec, epic, count, ids, by_status, dependencies, outside, issues, refusals, ok, dry_run, fleet}}`. 보드에 쓰지 않는다 |
| `POST /api/fleet/epics/{spec}/delete` | `{workspace, confirm, allow_outside?}` → `confirm` 이 명세 이름과 같을 때만 그 명세의 이슈를 삭제한다. `{ok, spec, epic, deleted, count, record, remaining, fleet: {declined, queue_ended}}`. 확인 불일치·거절 사유·빈 세트는 400(`preview` 동봉), 스케줄러 실행 중·제안 실행 중·대기열 import 중은 409(`fleet`), 에이전트는 403 |

launch 는 사람의 동작이다. 자식은 데몬 안에서 `api.spawn_child_as_person` 으로 만들어지고,
`spawn.check(person_fields=True)` 로 사람이 고른 profile·model·effort 가 `spawn.allow_profile`
설정과 무관하게 적용된다. 그 밖의 spawn 정책(args, 깊이 한도 등)은 그대로다. 에이전트가
fleet 을 원하면 work spec 을 써서 사용자에게 import 를 요청하거나, 7절의 실행 제안을 낸다.

## 6. launch 권한 — `permissions` 표

launch 가 agent 에게 거절되는지 여부는 코드에 박혀 있지 않고 설정 표가 정한다
(`claude_launcher.permissions`, claunch-e6iew 2절). 같은 표가 spec import·workspace 등록도
판정하므로, 입구 세 곳의 답이 한 자리에 있다.

```yaml
# ~/.claude-launcher/.claunch.yaml
permissions:
  fleet.launch: {agent: deny}     # 기본값. allow 로 바꾸면 agent 도 launch 할 수 있다
```

- 표에 없는 동작은 `deny` 다(`permissions.UNLISTED`).
- 사람은 표와 무관하게 통과한다 — 판정 대상은 `agent` 축 하나다.
- `permissions.fleet.launch.agent` 를 `allow` 로 두면 agent 호출자도 이 라우트를 지난다.
  그때도 `spawn` 정책의 나머지 제한(깊이, args 등)은 그대로 적용된다.

### 이건 보안이 아니라 정책이다

**이 표는 보안 경계가 아니다.** actor 는 요청이 `X-Claunch-Actor` 헤더로 스스로 밝히는
값이다(`daemon/actors.py:25-30` — "a declaration, not proof"). HTTP 계층은 토큰 하나를
공유하므로 헤더를 `user` 로 적는 호출자는 사람으로 읽힌다.

이 표가 막는 것은 **정직한 agent 의 실수**이고, 속이려는 호출자는 막지 못한다. 진짜
차단(토큰 분리·호출자 인증)은 이 범위 밖이며 별도 이슈로 다룬다(claunch-e6iew 「범위
(포함·제외)」). 이 문서는 그 문제를 푼다고 주장하지 않는다. `docs/work-spec.md` 6절에
같은 구분과 표 전체가 있다.

## 7. 에이전트의 실행 제안 (claunch-9t953)

에이전트는 fleet 을 직접 띄우지 못한다(6절). 대신 MCP 도구 `fleet_propose` 로 **실행 제안**을
낸다. 제안은 프리셋 이름, 실행 탭이 보내는 것과 같은 `launch` 값(task·workspace·project·mesh·
name·prefix·params·profiles·models·default_profile), 이유(`reason`)로 이루어진다.

- 입력 정의는 `fleet.launch_inputs(doc)` 한 곳이다. `GET /api/fleet/presets` 의 각 프리셋 행이
  `inputs` 로 싣고, `fleet.check_launch(doc, launch)` 가 제안·실행 양쪽의 값을 같은 규칙으로
  검사한다. 잘못된 값은 필드 이름과 함께 400 으로 돌아가고 제안은 만들어지지 않는다.
- 제안 시점에 실행 버튼과 같은 판정을 한다(claunch-ijzb9). 필수 입력 누락과 미선언 입력은
  `check_launch` 가 거절한다. 후보를 가진 choice 입력(`candidates: milestone-epics`)은 고른
  workspace 보드의 후보와 대조한다(`fleet_preflight.resolve_choices`). 값이 후보의 `value`
  (명세 이름)이면 그대로 둔다. 후보의 `issue`(마일스톤 에픽 id, 예: `sz-371`)이면 그 후보의
  `value` 로 바꿔 저장하고 응답의 `resolved` 에 `{input, given, value}` 로 적는다. 둘 다
  아니면 후보 목록을 붙여 400 으로 거절한다. 보드를 읽을 수 없어도 거절한다. 그다음 프리셋의
  사전 점검(4b절)을 돌려 하나라도 실패하면 `preflight_error` 와 점검 행을 실어 400 으로
  거절한다. 그래서 사람이 모달의 **Fleet 시작** 앞에서 처음 실패를 보는 일이 없다.
- 제안의 `launch.inputs` 도 다른 필드처럼 모달 폼을 채운다(MCP `fleet_propose` 설명에 적혀 있다).
- 대시보드가 열린 채 데몬이 재기동되면 페이지는 새 데몬의 데이터를 `boot()` 로 다시 읽지만
  스크립트는 처음 불러온 것을 계속 쓴다. 정적 파일의 HTTP 캐시는 이미 매번 재검증된다
  (`revalidate_middleware`). 그래서 `/api/health` 와 제어 소켓 `init` 이 정적 파일 지문
  `assets`(`daemon/api.static_fingerprint`, 기동 시 한 번 잰다)를 싣는다. 페이지는 처음 읽은
  값과 다른 값을 받으면 「dashboard code changed — reload」 고정 카드를 한 번 띄운다. 카드를
  누르면 새로고침한다. 입력 중인 폼을 지우지 않도록 자동 새로고침은 하지 않는다.
- 제안은 데몬의 `fleet-proposals.json`(`daemon/fleet_proposals.py`)에 저장된다. **시한이 없고
  자동 실행이 없다.** 그 모듈에는 타이머가 없으며, 사람이 실행하거나 거절하기 전까지, 또는
  제안한 세션이 철회하거나 새 제안으로 교체하기 전까지 `pending` 으로 남는다. 데몬 재기동 뒤에도
  같다(`tests/test_fleet_proposals.py`).
- 사용자에게는 두 곳에 같은 id 로 보인다: 알림 카드(알림 종류 `fleet`)와, 제안한 세션의 스레드
  메시지. 둘 다 **열기**(실행 폼을 제안 값으로 채운 모달)와 **거절**을 제공한다. 상태는 데몬
  저장소 한 곳에만 있고 스레드 메시지의 `data.status` 는 그 사본이다. 한쪽에서 처리하면 카드는
  다음 갱신에서 사라지고 스레드 메시지의 버튼은 닫히며 결과 줄이 붙는다. 이미 처리된 제안에
  다시 실행·거절을 보내면 409 이고 아무것도 바뀌지 않는다.
- 모달은 실행 탭과 같은 폼 렌더러(`fleet-page.js` 의 `launchForm`)를 별도 상태로 쓴다. 프리셋은
  제안의 것으로 고정되고, 사람이 값을 고친 뒤 **Fleet 시작**을 누르면 `POST /api/fleet/launch` 에
  `proposal: <id>` 가 실려 간다. 실행은 사람의 동작이므로 6절의 403 은 그대로다.
- 상태 전이: `pending → launching → launched`, `pending → declined | withdrawn | superseded`.
  `launching` 은 실행 중 두 번째 실행을 막는 상태이며, 실행이 세션을 하나도 만들지 못하고 멈추면
  `pending` 으로 돌아가고(`last_error`), 데몬이 그 사이 내려가면 다시 읽을 때 `pending` 이 된다.
- 같은 세션이 같은 프리셋으로 다시 제안하면 대기 중인 이전 제안은 `superseded`(`superseded_by`)가
  되고, 새 제안은 같은 스레드에 이어진다. 이전 id 로 실행하면 409 와 함께 새 id 가 돌아온다.
- 결과는 제안한 세션의 터미널에 `[claunch fleet-proposal <id>]` 블록으로 입력된다: 실행됐으면
  만든 세션 이름과 메시, 사람이 값을 고쳤는지 여부를, 거절됐으면 이유를 싣는다.
- `fleet_proposal_withdraw` 는 제안한 세션이 자기 대기 중 제안을 거둔다. 한 세션의 대기 중 제안은
  최대 5건이다.

## 7b. 마일스톤 대기열 (claunch-ptgkg)

현황 탭 맨 위의 「마일스톤 대기열」 블록에서 gds6 가 내보낸 마일스톤 명세 파일을 올려 차례를
세운다. 결정 셋은 th-dbcdf0 m-d3d9b866 에서 사용자가 승인했다.

- 저장: `<런처 홈>/fleet/milestone-queue.json`(`daemon/milestone_queue.py`). 올릴 때는
  `/api/spec/check` 와 같은 검사만 하고 보드에 쓰지 않는다. 순서 변경·빼기도 보드에 흔적이 없다.
- 받는 명세: `planner` 블록이 있고 `leader.mode: none` 이며 `agents` 가 없는 명세만 받는다
  (그 밖은 400). 차례는 사람 없이 시작되므로, import 가 세션을 만들거나(agents, `own` 리더)
  리더를 고르게 하는(`ask`, `shared`) 명세는 사람이 고르지 않은 시각에 사람의 권한으로 세션을
  세우게 된다. 그런 명세는 「명세 import」 모달(7c절)에서 직접 import 한다.
- 차례: 데몬이 60초마다(그리고 넣기·「다음 시작」 직후) 맨 앞을 본다. 실행 중인 행의 마일스톤이
  `milestone.state` 의 `next == done`(모든 범위와 「한 판 확인」 닫힘)이면 그 행을 `done` 으로
  두고 다음 `queued` 행을 시작한다. 대기열 밖에서 시작한 마일스톤 스케줄러가 살아 있으면 맨 앞은
  기다리고, 블록의 「대기:」 줄이 그 이유를 적는다.
- 시작: 그 명세를 「명세 import」 모달의 import 와 같은 실행기로 import 하고, 7a절의 실행 제안을 올린다.
  **launch 는 하지 않는다** — 사람이 제안 카드에서 워커 수·프로필을 확인하고 시작한다.
  import 나 제안이 거절되면 그 행은 `failed` 와 이유를 남기고 다음 행으로 넘어간다. 제안이
  거절(declined)·철회되면 실행 중이던 행도 `failed` 가 된다.
- 「다음 시작」은 스케줄러가 에픽을 닫지 못하고 멈췄을 때 쓴다. 실행 중인 행을 `done` 으로
  두기만 하고 그 스케줄러를 멈추지 않는다.

## 7a. spec import 뒤의 자동 실행 제안 (claunch-dwwyx)

planner 블록을 가진 마일스톤 명세를 import 하면 끝에 그 에픽의 `milestone` 실행 제안이 하나
만들어진다. 사람은 알림 카드(알림 종류 `fleet`)의 **열기**로 워커 수와 프로필을 확인하고
시작한다. import 자신은 스케줄러나 워커를 만들지 않는다.

- 경로는 둘이고 같은 함수(`fleet_api.import_proposal`)를 부른다. 「명세 import」 모달의 import 버튼은
  `POST /api/spec/import` 응답의 `fleet_proposal` 에, `claunch spec import` 는
  `POST /api/fleet/import-proposal` 을 불러 `fleet proposal: <status> — <이유>` 한 줄로 결과를
  받는다. 결과 `status` 는 `filed`·`skipped`·`refused` 셋이다.
- 모달의 import 는 job 으로 실행된다(`POST /api/spec/import-jobs`, `docs/work-spec.md`).
  제안은 job 이 모든 action 을 마친 뒤에 내고 job 의 `fleet_proposal` 에 싣는다. 사람이 취소한
  job 은 마지막 action 까지 실행되었더라도 제안을 내지 않는다. 같은 명세를 다시 import 하면 그
  import 가 제안을 낸다(claunch-9rjap). 페이지는 그 결과(`status`·`why`·`preflight` 행)를 job
  결과 화면에 보여 주고, `filed` 이면 「제안 열기」로 제안 창을 연다.
- 제안의 `launch` 는 `{workspace, inputs: {epic: <명세 이름>}, project?, default_profile?}` 이다.
  import 에 프로필을 주었으면 그 값이 루트 프로필 기본값이 된다. 제안 시점의 판정(7절의
  `check_launch`·후보 대조·사전 점검)이 그대로 돌고, 실패하면 `refused` 와 점검 행을 돌려준다.
  import 자체는 성공으로 남는다.
- 제안을 내지 않는 경우(`skipped`, 이유를 함께 돌려준다):
  - 그 에픽이 닫혔거나 열린 범위 이슈가 0건이다(`milestone.state`).
  - 같은 에픽의 `milestone` 제안이 이미 `pending`·`launching` 이다.
  - 같은 에픽의 스케줄러가 이미 돌고 있다(`milestone` 실행 기록의 루트 세션이 살아 있음).
    응답의 `running` 에 그 실행 기록과 루트 세션을 싣고, 실행 중인 Fleet 을 보라고 적는다.
- 제안한 세션은 import 한 에이전트 세션이고, 사람의 import 이면 `spec-import`
  (`fleet_proposals.SPEC_IMPORT`)이다. `spec-import` 제안에는 스레드 메시지와 터미널 결과 블록이
  없고(받을 세션이 없다), 세션당 대기 제안 5건 한도와 같은 프리셋 재제안의 `superseded` 처리를
  받지 않는다 — 에픽마다 제안이 하나씩 서야 한다. 같은 에픽의 중복은 위의 `skipped` 가 막는다.
- 일반 작업 명세(`spec: 1`)의 `mesh`·`leader`·`agents` 는 Fleet 실행 제안의 기본값으로 해석한다
  (`docs/work-spec.md`). 세션을 만드는 경로는 Fleet 하나로 정한다. 지금 import 가 그 명세의
  세션을 직접 띄우는 동작은 후속 이슈 claunch-3qj6c 가 Fleet 제안으로 옮긴다.

## 7c. 「명세 import」·「에픽 관리」 모달 (claunch-ej2vw)

Fleet 머리의 탭 옆 두 버튼이 모달 하나를 연다. 모달 안의 두 칸(「명세 import」·「에픽 관리」)은
같은 모달에서 오간다. 사용자 결정은 th-a2a9ab(m-b7f27ea0 제안, m-d0106325 범위, m-0b3a4334 승인)이다.

- 「명세 import」: 예전의 `#/spec` 페이지(`web/static/spec-page.js`)를 모달에 그린다. 편집기·자동
  검증·미리보기·보드와 리더 선택·plan·import job 진행·결과(7a절의 Fleet 실행 제안 블록 포함)가
  그대로이고, 서버 경로(`/api/spec/*`, `docs/work-spec.md`)도 같다. 마일스톤 명세와 일반 작업
  명세(`spec: 1`)를 모두 받는다. 일반 작업 명세의 import 는 지금처럼 명세의 세션을 바로 만든다.
  모달을 닫으면 job 을 더 읽지 않고, 다시 열면 실행 중인 job 을 찾아 이어서 보여 준다.
  결과의 「제안 열기」는 이 모달을 닫고 제안 모달을 연다(모달은 한 번에 하나).
- 옛 주소 `#/spec` 은 `#/fleet` 으로 바뀌면서 이 모달을 연다(`app.js`). 사이드바의 Spec 링크는 없다.
- 「에픽 관리」: workspace 를 고르면 그 보드의 열린 마일스톤 에픽(외부 참조 `spec:<이름>:milestone`)을
  카드로 보여 준다(`GET /api/fleet/epics`). 카드에는 이슈 id·상태·하위 이슈 수와 planner 의 고칠 수
  있는 값(`milestone.PLANNER_EDITABLE`)이 입력 칸으로 있다.
  - 「planner 저장」은 바뀐 칸만 `POST /api/fleet/epics/<명세>/planner` 로 보낸다. 서버는
    `claunch milestone planner --set` 과 같은 `milestone.set_planner` 를 부르므로 에픽 본문의 planner
    블록이 다시 쓰이고 `PLANNER CHANGED by <사람>` 코멘트가 남는다(`docs/milestone.md` 2절). 빈 값과
    고칠 수 없는 키는 그 함수가 거절하고, 페이지는 그 이유를 적는다.
  - 「에픽 닫기」는 확인 창(열린 하위 이슈 수를 적는다)을 거쳐 `POST .../close` 로 에픽만 닫는다.
    하위 이슈는 닫지 않는다. 그 에픽의 스케줄러가 살아 있으면 서버가 409 로 거절한다. 닫힌 에픽은
    목록과 실행 탭의 에픽 후보에서 빠진다.
  - 「에픽 삭제」(claunch-0h6d4)는 외부 참조가 `spec:<이름>:` 으로 시작하는 이슈 전부(에픽 포함)를
    보드에서 영구 삭제한다. 닫기만으로는 같은 이름을 다시 import 할 수 없다: import 실행기는
    `list --all` 로 닫힌 이슈까지 외부 참조로 찾아 재사용한다(`workspec_import.DaemonBackend.find_issues`).
    절차는 `src/claude_launcher/spec_delete.py` 에 있다.
    - 버튼을 누르면 먼저 `POST .../delete-preview` 를 부른다. 카드 아래에 삭제될 이슈 수, 상태별 수
      (open·in_progress·closed), 의존성 수, 세트 밖에서 이 이슈들에 의존하는 이슈 목록, bd 의
      `delete --dry-run` 결과(세트 밖 의존이 없고 id 목록이 명령 줄 하나에 들어갈 때만 묻는다)가 나온다.
    - 거절 사유: 세트에 `in_progress` 이슈가 있음, 살아 있는 세션이 assignee 인 열린 이슈가 있음,
      세트 밖 이슈가 세트 안 이슈에 의존함. 마지막 사유는 「세트 밖 이슈의 의존을 끊고 삭제한다」를
      체크하면(`allow_outside`) 풀린다 — bd 가 그 의존을 지우고 그 이슈 본문의 참조를 `[deleted:<id>]` 로
      바꾼다. 그 에픽의 스케줄러가 살아 있거나, 그 에픽의 실행 제안이 실행되는 중이거나, 대기열이 그
      명세를 import 하는 중이면 서버가 409 로 거절한다.
    - 확인: 명세 이름을 입력 칸에 그대로 쳐야 「삭제 실행」이 켜지고, 서버도 `confirm` 을 다시 비교한다.
    - 실행: 서버가 미리보기를 다시 계산해 같은 사유로 거절하고, 삭제할 이슈 전부의 전체 기록
      (`show <ids> --include-comments`)을 `<데몬 디렉터리>/spec-deletions/<workspace>-<명세>-<UTC 시각>.json`
      에 쓴 뒤 `delete <ids> --force` 로 지운다. 기록을 쓰지 못하면 지우지 않는다. `--cascade` 는 쓰지
      않는다 — 지우는 것은 id 목록뿐이다. 끝나면 보드를 다시 읽어 남은 이슈(`remaining`)를 알린다.
    - Fleet 정리: 그 에픽을 가리키는 대기 중(pending) 실행 제안은 거절(declined) 처리되고, 그 명세의
      대기열 행 중 running 인 것은 failed(사유: 에픽 삭제)로 끝난다. queued 행은 그대로 두어 차례가
      오면 같은 명세를 새로 import 한다.
    - 보드 호출 정책(`cli_beads.BOARD_CALL_ALLOWED`)은 `delete` 를 이 호출 자리로 등록한다. 허용
      모양은 `delete <id>... --dry-run` 과 `delete <id>... --force`(+`--json`)뿐이고, `--cascade`·
      `--from-file`·id 없는 호출·두 플래그가 모두 없는 호출은 거절된다
      (`BOARD_CALL_ALLOWED_FLAGS`, `BOARD_CALL_REQUIRED_FLAGS`).
    - 허용되는 입구는 데몬의 `Board.br` 하나다(행의 `doors: ("daemon",)`, `cli_beads.DOORS`). 셸의
      `claunch beads delete ...` 는 모양이 맞아도 거절된다 — 확인 입력·기록·거절 사유·Fleet 정리는
      argv 가 아니라 `spec_delete`/`fleet_api` 에 있으므로, 셸에서 bd 를 바로 부르면 그것들을 모두
      건너뛴다. 데몬에는 요청이 준 argv 를 `Board.br` 로 그대로 넘기는 경로가 없어서, 그 입구의
      `delete` argv 는 `spec_delete` 가 만든 것뿐이다. 그래서 두 경로(삭제 미리보기의 dry-run, 삭제)는
      읽기는 `claunch beads` 로, `delete` 만 `fleet_api.DaemonDoorBoard` 를 거쳐 `Board.br` 로 보낸다.
      원격(`bd serve`) 보드는 relay 의 연산 목록에 delete 가 없으므로 지원하지 않는다.
    - CLI: `claunch spec delete <명세> --workspace <ws> [--allow-outside] [--yes] [--json]` 이 같은 두
      경로를 부른다. `--yes` 가 없으면 미리보기만 출력한다(`docs/work-spec.md` 6절).
  - 쓰기 경로(planner·닫기·삭제)의 권한은 대기열과 같은 `permissions.spec.import` 행이 정한다.
- 테스트: `tests/test_fleet_epics.py`(경로), `tests/test_spec_delete.py`(에픽 삭제: 미리보기·거절·기록·정책·경로), `tests/web/fleetepics_check.js`(모달),
  `tests/web/specpage_check.js`·`specpage_tools_check.js`(모달에 그려지는 import 화면).
