# 일감 명세(work spec)

상태: 설계와 검증기(`src/claude_launcher/workspec.py`)까지 구현됨. 실제로 세션을
띄우고 보드에 쓰는 실행기는 후속 작업이다(아래 「구현 범위」).

일감 명세는 YAML 문서 하나다. 복잡한 일감 하나에 필요한 다음 항목을 모두 담는다.

- 에이전트 계층: 리더, 2nd leader(sub-lead), 워커, 리뷰어, 서브롤 프롬프트를 가진 워커
- 사전에 정해 둔 일감 목록과 그 의존 관계
- 참고 자료
- 계약(일감 사이의 경계 규약, 일감마다의 완료 조건)

명세를 import 하면 메시 생성, 역할 어휘 업로드, beads 이슈 생성, 리더 결정, 세션
spawn, 연결이 한 번에 실행된다. 명세 하나가 메시 하나를 이루며, 리더는 import
시점에 새로 띄울 수도 있고(own) 기존 세션을 공유할 수도 있다(shared).

경계(claunch-dwwyx): **spec 은 보드에 기록되는 일감 정의만 담고, Fleet 은 보드의 에픽 1개를
가리켜 실행 자원만 정한다.** 이 기준에서 명세의 `mesh`·`leader`·`agents` 는 Fleet 실행 제안의
기본값이고, 세션을 만드는 경로는 Fleet(`docs/fleet.md`) 하나다. 마일스톤 명세의 스케줄러와
워커는 이미 Fleet 에서만 뜬다: import 는 끝에 그 에픽의 Fleet 실행 제안을 낸다(`docs/fleet.md` 7a절).
일반 명세의 import 가 위의 세션 spawn 을 아직 직접 실행하는 부분은 후속 이슈 claunch-3qj6c 가
Fleet 제안으로 옮긴다. 그때까지 아래 6절의 6–9단계는 지금 동작 그대로다.

예시: `docs/examples/work-spec.example.yaml`. 테스트: `tests/test_workspec.py`.

## 1. gds6 issue-gen 이 내는 것

명세의 일감·계약 부분은 issue-gen 의 출력 형태를 그대로 받도록 설계했다. 출처는
`~/works/gds6` 이다.

| 항목 | issue-gen 의 위치 | 명세에서의 자리 |
|---|---|---|
| frame → epic | `issue-gen/src/beads.ts:239-273` `frameIssueDrafts` | `issues[]`, `type: epic` |
| 설계 일감 `ImpactWork` | `issue-gen/src/impact.ts:47` | `issues[]`, `type: task` |
| 일감별 계약 `WorkContract` (accept·stores·seams·events·gates·allowlist·done_when·checks) | `impact.ts:31-45` | `issues[].contract`(키 그대로) |
| 선행 일감 `after` / `depends_on` | `impact.ts:47`, `impact-design.ts:405` | `issues[].blocked_by` |
| 변경 목록 `ImpactChange` | `impact.ts:18` | `issues[].changes` |
| 규칙 id | `ImpactWork.rule_ids` | `issues[].rule_ids` |
| 크기 S/M/L | `ProposedWork.size` | `issues[].size` |
| 구현 결정 `ImplDecision` / `ProposedDecision` | `impl-decisions.ts:39`, `impact-design.ts:405-453` | `decisions[]` |
| 사람 몫 단계 | `impact.ts:383` `humanSteps` | `human_steps[]` + `assignee: human` 이슈 |
| 규칙 문장·출처 인용·시나리오 | 패킷 본문(`packet.ts:107`)에 텍스트로 포함 | `references[]` (`kind: text`) |

issue-gen 이 내지 않는 항목은 다음과 같다. 명세는 이 항목들을 직접 기술한다.

- 에이전트 역할·계층. issue-gen 에 있는 「역할」은 frame 항목의 역할(target/context/
  excluded)과 결정의 owner(programmer/animation/graphics/sound)뿐이다.
- 리뷰어 배정, 서브롤 프롬프트(예: shader)
- 파일로 붙는 참고 자료
- 일감 사이의 계약. issue-gen 의 계약은 일감 하나에 속한다.

현재 `data/` 에는 실제 생성 출력이 없다. `impact_work_revisions`·`beads_issues` 테이블이
0행이다. 그래서 예시는 `issue-gen/tests/impact-design.test.ts:44-48` 의 픽스처(W1·W2)를
옮겨 만들었다.

## 2. 최상위 구조

```yaml
spec: 1                 # 형식 버전
name: <slug>            # 메시 이름·외부 참조의 접두사
title: <한 줄>
source: {...}           # 출처 기록(generator, workspace, frame, scan, origin_board) — 동작에 영향 없음
workspace: <이름>       # 세션 cwd·보드가 있는 등록 워크스페이스
workspace_path: <경로>  # workspace 가 미등록일 때만 쓰이는 후보 경로 (아래 「workspace_path」)
project: <이름>         # 최상위 세션(own 리더, parent: none 에이전트)의 프로젝트
mesh: {mode, name}
leader: {mode, own, shared}
roles: {...}            # 메시 역할 어휘 업로드 문서
subroles: {<이름>: {prompt}}
agents: [...]
references: [...]
contracts: [...]
issues: [...]
decisions: [...]
human_steps: [...]
planner: {...}          # 계획 도구 연결 — 마일스톤 명세에만 (아래 「planner」)
```

알 수 없는 키는 검증에서 거절된다(최상위·agents·issues·issues[].contract).
값의 형태(매핑이어야 할 자리, 문자열 목록이어야 할 자리)는 다른 검사보다 먼저 확인되고,
틀리면 그 오류만 돌려준다. 생성기가 만든 입력에 형식 오류가 있어도 검증기는 예외로 끝나지
않고 오류 목록을 돌려준다.

### workspace_path

`workspace:` 이름이 이 머신에 **등록돼 있는지**에 따라 두 갈래로 다르게 판정한다.
이 구분은 claunch-e6iew 1절의 결정이며, 두 번째 갈래를 「미등록이면 검증 실패」로 잘못
읽지 않도록 시험(`tests/test_workspec_workspace_path.py`)으로 고정한다.

| `workspace:` | 판정 |
|---|---|
| 등록된 이름 | 등록된 경로와 `workspace_path` 를 비교해 **다르면 검증 실패**. 등록 기록이 정본이다. 오류 줄에 두 경로가 함께 나온다 |
| 등록되지 않은 이름 | 비교할 대상이 없다. `workspace_path` 는 **허가 카드에 보여 줄 후보일 뿐**이고, 검증은 통과한다. 존재·보드 유무는 서버가 6절 4항으로 직접 확인한다 |
| `workspace_path` 없음 | 이 축에서는 실패하지 않는다. 후보는 `workspace:` 이름이 가리키는 디렉터리로 잡힌다 |

**서버는 YAML 을 믿지 않는다.** `workspace_path` 는 명세를 쓴 쪽이 넣은 값이고, 명세는
다른 곳에서 온 문서다(gds6 가 export 한다). 그래서 「그 안에 보드가 있다」는 판정은 YAML
이 그렇게 적었는지가 아니라 **서버가 그 디렉터리를 직접 열어 본 결과**다
(`daemon/workspace_gate.check_candidate`: 디렉터리 존재 + `.beads/` 아래 `beads.db` 또는
`issues.jsonl`). 보드가 없으면 허가 카드를 띄우지 않는다.

## 3. 블록별 의미

### mesh

| 키 | 값 | 의미 |
|---|---|---|
| `mode` | `new`(기본) | 이 명세 전용 메시를 만든다 |
| | `attach` | 기존 메시에 붙인다. 리더는 그 메시의 현 리더로 고정된다(5절 「attach」) |
| `name` | 문자열 | 생략하면 `spec-<name>` 이다. `attach` 에서는 필수다 |

### leader

| 키 | 의미 |
|---|---|
| `mode` | `ask`(기본) / `own` / `shared` / `none`. import 가 선택을 주지 않을 때 쓰는 값이다. `ask` 는 기본값이 없으므로 선택 없이 import 하면 거절된다. `none` 은 메시 리더를 만들거나 합류시키지 않는다 — 트리의 뿌리는 `parent: none` 에이전트다(아래 「리더 없는 트리」) |
| `own` | 새 리더 세션 정의(`name`, `profile`, `model`, `workflow` — 기본 `improv-leader`) |
| `shared.candidates` | 공유를 허용하는 기존 세션 목록. 비우면 어느 세션이든 지정할 수 있다. 하나뿐이면 `--leader shared` 만으로 그 세션이 선택된다 |
| `shared.handle` | 공유 리더가 이 메시에서 쓰는 핸들(기본 `leader`). 메시마다 다른 핸들을 쓸 수 있다 |

리더는 `agents` 에 적지 않는다. `agents[].parent` 에서 리더는 예약 id `leader` 로 가리킨다.

### roles · subroles

- `roles` 는 `claunch mesh roles --file` 이 받는 문서와 같은 형식이다. 검증기는 데몬과 같은
  파서(`daemon/mesh_roles.resolve`)로 읽는다. 따라서 명세가 통과하면 메시도 그 어휘를
  받는다. 커스텀 주 역할과 그 stance 는 여기에 둔다.
- `subroles.<이름>.prompt` 는 서브롤 프롬프트다. import 는 서브롤마다 같은 이름의 메시 역할을
  어휘에 추가한다(stance = prompt). 데몬은 어휘에 없는 서브롤을 거절하기 때문이다
  (`daemon/mesh.py` `_resolve_subroles`). 그 서브롤을 가진 에이전트는 join 브리핑에서 주 역할
  stance 뒤에 서브롤 stance 를 text id 와 함께 받는다(`MeshManager._stance_lines`,
  claunch-bwukr). 그래서 prompt 를 오프닝 태스크에 다시 붙이지 않는다.
- 서브롤 이름이 기존 역할 이름이나 별칭과 같으면 거절된다. 그 이름은 이미 다른 의미로 쓰이고
  있다.

### agents

| 키 | 의미 |
|---|---|
| `id` | 명세 안의 이름(slug). `leader` 는 예약어다 |
| `kind` | `sub-lead` / `worker`(기본) / `reviewer` / `coordinator` |
| `parent` | `leader`(기본), `sub-lead`·`coordinator` 인 에이전트의 id, 또는 `none`(최상위 세션) |
| `inputs` | 그 세션의 v2 런 시작 입력(spawn 바디 `cflow_inputs`). 예: `{relation: independent}` |
| `start_issue` | `pending` 이면 이슈 없이 시작하고 부모가 이슈 id 를 알려 줄 때까지 기다린다(바디 `beads: "existing-pending"`). 큐가 빈 에이전트에만 적용된다. 생략하면 이전 동작(`beads: false`) |
| `handle`, `profile`, `model`, `harness`, `worktree`, `task` | spawn 인자로 그대로 전달된다 |
| `role` | kind 의 기본 역할을 바꿀 때만 쓴다. exclusive 역할(leader)은 거절된다 |
| `workflow` | kind 의 기본 워크플로를 바꿀 때만 쓴다 |
| `subroles` | `subroles` 블록에 정의된 이름 |
| `prompt_packs` | 오프닝에 더할 팩 id 목록(spawn 바디 `prompt_packs`). fleet 프리셋 노드의 같은 키가 여기로 온다(claunch-po8mi) |
| `connect` | 부모·자식 외에 직접 대화할 에이전트 id |

#### 리더 없는 트리 — `leader: none` 과 `parent: none`

`coordinator` kind 는 worker 역할로 `improv-coordinator-v2` 를 돌리는 세션이다. 그 워크플로가
`filter_roles: [worker]` 이므로 메시 역할은 worker 다. `parent: none` 인 에이전트는
`POST /api/sessions` 로 만드는 최상위 세션이고 `profile`(또는 import 의 `--profile`)이
필요하다. `project` 가 있으면 그 세션의 프로젝트가 된다. reviewer 는 최상위가 될 수 없다.
`leader: none` 에서는 `parent: leader` 가 오류다. 깊이는 최상위 에이전트를 0 으로 센다.
epic 은 sub-lead 와 coordinator 가 가질 수 있다. 미리 띄운 자식이 있는 부모의 오프닝
태스크에는 그 자식 목록(핸들, 이슈 또는 「시작 이슈 대기」)이 실린다. 이 형태는 Fleet
페이지(`docs/fleet.md`)가 만든다.

에이전트 큐는 `agents` 에 적지 않는다. `issues[].assignee` 에만 적는다. 큐의 정본은 보드
하나이고, 두 자리에 적으면 서로 달라질 수 있기 때문이다.

### references

`id`, `title`, `kind` 와, kind 이름의 키에 그 값을 둔다.

| kind | 값 |
|---|---|
| `file` | 워크스페이스 기준 경로 |
| `url` | 주소 |
| `text` | 본문(규칙 문장, 출처 인용 등) |
| `issue` | 기존 beads 이슈 id |

### contracts

일감 사이에 걸친 규약이다. `id`, `kind`(seam / event / store / interface / policy),
`title`, `text`(필수), `parties`(이 계약을 지켜야 하는 에이전트), `refs` 로 구성된다.
import 는 계약마다 `--type doc` beads 이슈를 하나씩 만든다. 정본 규칙은 doc 이슈 본문에
둔다는 보드 규칙(improv-worker intake 의 「beads(br) 규칙 — 공통」)을 따른 것이다.

일감 하나에만 속하는 계약은 `issues[].contract` 에 둔다. 이 자리는 gds6 `WorkContract` 를
키 그대로 받는다.
`checks`(gds6 완료 판정기의 측정 목록)는 키만 받고 내용은 검증하지 않는다 —
import 는 다른 키와 같이 이슈 본문의 `## 명세 필드` 블록에 그대로 싣는다.

### issues

| 키 | 의미 |
|---|---|
| `key` | 명세 안의 이름. 외부 참조 `spec:<name>:<key>` 가 된다 |
| `type` | epic / task(기본) / bug / doc / chore / feature (`daemon/beads.py:214` 와 같은 목록) |
| `title`, `priority`(0-4, 기본 2) | |
| `goal`, `scope`, `done_when` | 이슈 본문의 `## 목표 / ## 범위 / ## 완료 증거 기준` 이 된다 |
| `parent` | 이 명세 안의 epic |
| `blocked_by` | 선행 이슈 key. `br dep add <me> <dep> -t blocks` 가 된다 |
| `assignee` | 에이전트 id, 또는 `human`(assignee 없이 `human` 라벨) |
| `review` | 리뷰어 에이전트 id |
| `refs`, `contracts` | references·contracts id |
| `contract`, `changes`, `rule_ids`, `size` | gds6 출력 그대로 |
| `beads` | 기존 beads 이슈 id 하나(`gds6-sdf2.1` 형태). 새로 만들지 않고 그 이슈를 채택한다 — 아래 「이슈 채택」 |
| `todos` | 문자열 목록. 구조 만들기 요구를 세션에 넘긴다(하위 구조 없음) — 아래 「todos」 |
| `fingerprint` | 범위의 지문(문자열). 생성기가 범위 내용(gds6 는 구현 대상 규칙 집합 + 프레임 판)으로 채운다. **의존은 넣지 않는다.** 본문 `## 명세 지문` 절에 기록되고, 재import 때 비교된다 — 아래 「재import 검사」. 채택 이슈(`beads:`)에는 줄 수 없다 |

#### 이슈 채택(`beads:`)

`beads:` 가 있는 이슈는 import 가 **새로 만들지 않는다**. 그 id 가 `self.ids[key]` 가 되어
뒤따르는 담당자 배정이 그 이슈를 가리킨다. 채택한 이슈의 **주인은 그 이슈를 쓴 쪽**이다
(gds6 라면 issue-gen). 그래서 import 는 그 이슈에 다음을 **쓰지 않는다**:

- **`external_ref`** — br 은 ref 를 이슈별로 유일하게 유지하고(claunch-7r1qr.1), `spec:<name>:<key>`
  로 덮으면 주인의 원장 조회가 끊긴다. 채택은 ref 문자열을 맞추는 일이 아니라 id 로 가리키는
  일이다.
- **본문** — `todos` 요구가 본문에 실려 있어야 한다면 그것은 주인이 미리 넣어 둔 것이어야
  한다. 없으면 import 는 경고만 남기고 본문을 고치지 않는다.
- **`dep`** — `blocked_by` 로 막아 둔 이슈가 있어도 채택 이슈에는 의존 행을 만들지 않는다.
  의존 그래프도 주인의 것이다.

import 가 채택 이슈에 쓰는 것은 **담당자와 메시**뿐이다. 담당자도 재실행에서 다시 쓰지
않는다 — `_do_assign` 이 `self.ids` 를 기준으로 그 이슈의 현재 담당자를 읽어 같은 세션이면
아무것도 쓰지 않는다. 그 조회를 `spec:<name>:<key>` 로 다시 하면 채택 이슈는 그 ref 가
없어 매번 못 찾고, 사람이 바꿔 둔 담당자를 덮는다.

#### todos

`todos` 는 문자열 목록이다(`prev`/`status` 같은 하위 구조 없음). 쓰는 자리가 둘로 갈린다:

| 이슈 | import 가 하는 일 |
|---|---|
| 새로 만드는 이슈 | 본문의 `## 할 일` 절에 싣는다(`workspec_import.issue_body`) |
| 채택한 이슈(`beads:`) | **쓰지 않는다.** 본문에 그 값이 있는지 읽어서 확인만 하고, 없으면 경고를 로그에 남긴다 |

시험은 채택 이슈에 `todos` 를 실은 명세로 import 를 두 번 돌려도 본문이 바뀌지 않고
코멘트가 늘지 않는지 잰다(`tests/test_workspec_adopt.py`).

epic 은 sub-lead 만 가질 수 있다. sub-lead 는 epic 을 주 이슈로 잡고 자식 결과를 stack
브랜치로 모은다. doc 은 배정하지 않는다.

### planner — 마일스톤 명세

`planner:` 가 있는 명세는 **마일스톤 명세**다. 계획 도구(gds6)의 마일스톤 하나를 에픽 하나와
그 아래 범위 일감들로 보드에 올린다. 에이전트 없이(`leader: none`, `agents` 없음) 쓰고,
일감 배정은 Fleet 실행의 마일스톤 스케줄러가 한다(`docs/milestone.md`, uegb4.2). 합의는 gds6 스레드 th-1a6429
seq 8234·8237·8239, 칸 이름의 계약은 claunch-workspec-ready-dispatcher-uegb4.1 의
`CONTRACT` 코멘트다.

```yaml
planner:
  format: 1                         # 형식 판(정수)
  kind: gds6                        # 계획 도구 종류
  server: http://127.0.0.1:4317     # 서버 주소 — user:pass@ 는 거절
  workspace: shelter-zero           # 계획 도구 쪽 워크스페이스
  project: shelter
  milestone: M1
  base_branch: master               # 기준 브랜치
  integration_branch: milestone/shelter-M1   # 통합 브랜치
```

스케줄러가 쓰는 선택 키 하나가 있다: `candidate_test` — 병합 후보에서 돌릴 시험 명령
(`docs/milestone.md` 3절). 위 여덟 칸과 달리 검사하지 않는다. 비우는 것이 기본이다: 비면 저장소
`.claunch/pool.yaml` 의 플랫폼별 `test` 블록을 쓰고(`docs/test-worker-pool.md` 11.3a), 값이 있으면
에픽 본문에 기록된 그 값이 우선한다. Fleet 실행 폼은 이 값을 표시만 하고, 다른 명령이 필요하면
`claunch milestone planner --spec <이름> --set candidate_test='<명령>'` 으로 보드의 에픽을
고친다(`docs/milestone.md` 2절 「한 번만 다른 시험 명령」). 고친 뒤 같은 명세를 다시 import
하면 아래 재import 검사가 planner 차이로 거절하므로 명세 파일도 함께 고친다.

통합 뒤 단계가 쓰는 선택 키도 같은 방식이다(`docs/milestone.md` 8절, claunch-mrfkg): `landing`
(`local`·`pr`, 없거나 다른 단어면 `local`), `build_command`(엔진 빌드 명령, 없으면 빌드하지
않는다), `remote`(pr 모드의 원격, 기본 `origin`). gds6 내보내기는 `landing`·`candidate_test`·
`command` 를 프로젝트 설정에서 채운다(gds6-4e7m CONTRACT v1) — 그래서 import 가 낸 Fleet 제안이
`no value for planner.candidate_test` 로 거절되지 않는다.

`command`(계약 v1 의 `gds6-worker` 명령)는 planner 계약 v2(claunch-n73rk)부터 필수가 아니다.
범위 워크플로는 `claunch milestone gds6` 로 `server`·`workspace`·`milestone` 의 HTTP
엔드포인트를 직접 부르고(`docs/milestone.md` 5절 「gds6 호출의 종료 코드」), Fleet 사전 점검도
그 명령을 찾지 않는다. 있으면 다른 키처럼 그대로 실어 나른다.

마일스톤 명세의 import 는 스케줄러와 워커를 만들지 않는다. 끝에 그 에픽의 Fleet `milestone` 실행 제안을
하나 내고, 사람이 알림 카드에서 워커 수와 프로필을 확인해 시작한다(`docs/fleet.md` 7a절).
에픽이 닫혔거나 열린 범위가 없거나, 같은 에픽의 제안이 대기 중이거나 스케줄러가 이미 돌고
있으면 제안을 내지 않고 그 이유를 돌려준다.

코드 저장소는 명세에 적지 않는다(claunch-2qae0): 명세의 `workspace:` 로 등록된 디렉터리, 곧 마일스톤
보드가 있는 저장소가 코드 저장소다. 예전 명세의 `repo` 는 오류 없이 받고, 읽지 않으며, 에픽에 기록하지
않고, 재import 의 planner 비교에서도 뺀다(`workspec.PLANNER_IGNORED`).

claunch 는 이 절을 **해석하지 않는다.** 위 여덟 칸이 있는지(`format` 은 정수, 나머지는 빈칸
아닌 문자열)만 검사하고, 다른 키는 그대로 실어 나른다. **인증 정보는 받지 않는다**: 키 이름의
마디(`_ - .`·대소문자 경계로 자른 것)가 `token`·`secret`·`secrets`·`password`·`passwd`·`pwd`·
`credential`·`credentials`·`auth`·`authorization`·`cookie`·`cookies`·`bearer`·`apikey` 이거나
연이은 두 마디가 `api_key`·`private_key`·`access_key` 이면 어느 깊이에 있든 검증 오류다
(`workspec._CREDENTIAL_SEGMENTS`·`_CREDENTIAL_PAIRS`, 이 목록과 같음을 시험이 잰다).
`tokens` 는 목록에 없다 — `max_tokens`·`tokens_per_run` 의 `tokens` 는 개수다. 명세는 사람 사이에 오가는 문서이고 이 절은 보드의 이슈 본문에 그대로
실리기 때문이다. 워커는 인증 정보를 자기 환경에서 얻는다.

`planner:` 가 있으면 다음이 함께 요구된다(`workspec._milestone_errors`):

- `key: milestone`, `type: epic` 인 이슈 하나 — **마일스톤 에픽**. 외부 참조는
  `spec:<name>:milestone` 이고(명세 이름은 `<프로젝트>-M<n>` 관례, 검사하지 않는다), 부모가
  없고, 채택(`beads:`)할 수 없다. 처음 만들 때 본문 `## 계획 도구 연결` 절에 planner 를
  YAML 로 기록한다 — **이 기록이 정본이다**.
- 새로 만드는 다른 이슈는 모두 `parent: milestone` 이다. 스케줄러는 에픽의 직접 자식만
  읽는다(`br ready --parent <에픽>`, 재귀 없음). 에픽은 하나뿐이다. 채택 줄(이전 마일스톤
  선행)은 이 규칙에서 빠진다.
- 범위 일감은 `type: task` 와 `fingerprint` 를 갖는다(없으면 검증 오류). 사람 몫 「한 판
  확인」은 `type: chore` + `assignee: human` 이고 **모든 범위를 `blocked_by` 로 가진다**(빠진
  범위가 있으면 검증 오류) — 보드에는 담당자 없이 `human` 라벨로 생기고, `--type task` 조회에
  걸리지 않는다. chore 는 많아야 하나이고, 범위 일부만 담은 명세에는 없어도 된다. 그 밖의
  type(bug·doc·feature)은 마일스톤 명세에 둘 수 없다. 채택 줄(`beads:`)은 이 규칙에서 빠진다.

### decisions · human_steps

`decisions[]` 는 아직 답이 없는 구현 결정이다(`key`, `owner`, `question`, `options`,
`recommended`, `gates`). `gates` 에 적힌 이슈는 그 결정에 답이 나기 전에는 착수하지
않는다. import 는 결정마다 해당 이슈에 `BLOCKED: decision <key>` 코멘트를 남기고 리더에게
넘긴다. `human_steps[]` 는 issue-gen 형식 그대로이며 `assignee: human` 이슈 본문에 실린다.

## 4. 에이전트 계층과 claunch 대응

| kind | 메시 역할 | 기본 워크플로 | 만드는 방법 |
|---|---|---|---|
| leader | `leader` (exclusive) | `improv-leader` | own: spawn / shared: 기존 세션을 `mesh join` |
| sub-lead (2nd leader) | `worker` | `improv-worker` + `stack` 서브 런 | 리더의 자식으로 spawn |
| worker | `worker` | `improv-worker` | 부모(리더 또는 sub-lead)의 자식으로 spawn |
| worker + 서브롤 | `worker` + 서브롤 | `improv-worker` | 위와 같고, `subroles` 가 붙는다(서브롤 prompt 는 브리핑의 서브롤 stance 로 전달된다) |
| reviewer | `reviewer` | 없음(ask 응답) | 리더의 자식으로 spawn. 리뷰어-워커 연결은 어휘의 `auto_link` 규칙이 만든다(`daemon/mesh_roles.py:377-397`) |

2nd leader 를 메시 역할 `leader` 로 두지 않는 이유는 다음과 같다. 메시 하나에서 `leader` 는
exclusive 역할이고 살아 있는 보유자는 한 명뿐이다(`daemon/mesh.py:4275-4299`, 서브롤로
가져도 같다 `:4301-4331`). 패키지 리더 stance 도 두 번째 지휘선은 nested worker 가 된다고
적는다(`daemon/mesh_roles.py:427-431`). 그래서 `sub-lead` 는 worker 역할로 `stack` 서브 런을
돌린다(`workflows/stack.yaml`, 스킬 `mesh-delegate`). 자식의 착지 요청은 sub-lead 가 받아
스택 브랜치로 모은다. 리더는 sub-lead 의 브랜치 하나만 통합한다.

깊이 한도는 `spawn.max_depth`(기본 3, 리더가 0)이고, 검증기가 같은 값으로 거절한다.
이 계산은 리더가 spawn 트리의 뿌리(깊이 0)라고 가정한다. own 은 항상 그렇다. shared 나
attach 의 리더가 이미 깊이 d 인 세션이면 실제 한도는 3-d 이고, 그 차이는 실행 시점의
spawn 정책이 거절한다. 부모마다
자식 수에는 한도가 없다.

## 5. 리더: own 과 shared

import 하는 사람이 `--leader own` 또는 `--leader shared:<세션>` 을 준다. 주지 않으면 명세의
`leader.mode` 를 쓰고, 그 값이 `ask` 면 import 는 거절된다(`workspec.resolve_leader`).

### shared — 한 세션이 여러 메시의 리더

`leader` 의 exclusive 판정은 메시 하나의 멤버만 본다. 그래서 한 세션이 여러 메시에 동시에
리더로 속할 수 있다(`daemon/mesh.py:1511` `meshes_for_session`). shared 는 기존 리더 세션을
새 메시에 `mesh join --role leader` 로 합류시킨다. `mesh.mode: new` 의 메시에는 리더가
없으므로 exclusive 충돌은 생기지 않는다. 이 성질은 new 에서만 성립한다(아래 attach).

shared 를 고를 때 감수하는 충돌은 다음과 같다.

| 항목 | 내용 |
|---|---|
| mesh 생략 spawn 거절 | 부모가 둘 이상의 메시에 속하면 메시를 지정하지 않은 spawn 은 거절된다(`daemon/onboard.py:182-189`). 공유 리더가 이후 자식을 만들 때마다 메시를 명시해야 한다. import 실행기는 항상 명시한다 |
| cflow 런 하나 | 세션의 주 런은 하나다. 공유 리더의 `improv-leader` 런 하나가 모든 메시의 착지 요청(landing queue)을 받는다. 메시별로 런을 나눌 수 없다 |
| 터미널 하나 | 모든 메시의 메시지가 같은 터미널에 입력되므로 리더의 컨텍스트 사용량이 메시 수에 비례해 늘어난다 |
| 보드 공유 | 같은 저장소면 보드도 하나다. 명세의 이슈는 외부 참조 `spec:<name>:` 와 라벨 `spec:<name>` 으로 구분한다 |
| 원격 보유자 | 다른 머신의 리더는 항상 살아 있는 것으로 계산된다(`daemon/mesh.py:4427-4450`). 공유 리더가 원격이면 그 메시에서 리더를 교체하려면 먼저 그 멤버를 내보내야 한다 |

통합 지점이 하나라는 점은 shared 의 장점이다. 같은 master 에 머지하는 리더가 하나이므로
명세 사이의 머지 순서를 그 리더 한 명이 정한다.

### own — 명세 전용 리더

명세 메시에서만 리더인 새 세션을 spawn 한다. 컨텍스트는 분리된다. 대신 같은 저장소의 master
를 두 리더가 각자 통합하므로 머지 경합이 생긴다. 이 경합은 각 리더의 머지 단계
(`mergecheck`, 통합 프리뷰 스윕)가 머지 시점에 처리하고, 명세 import 는 처리하지 않는다.
`mesh.mode: attach` 에서는 own 을 고를 수 없다.

### attach — 기존 메시의 리더

기존 메시에는 이미 리더가 있다. 다른 세션을 리더로 합류시키면 exclusive 검사
(`daemon/mesh.py:4275-4299`)가 거절하고, 현 리더를 합류시키면 이미 멤버이므로 중복이다.
그래서 attach 에서 리더는 선택 대상이 아니고 그 메시의 현 리더로 고정된다
(`resolve_leader` 가 `mode: existing` 을 돌려준다).

| import 선택 | 결과 |
|---|---|
| 없음 / `ask` / `shared` | `leader-check` (session 없음) — 실행기가 메시의 현 리더를 읽어 그 세션을 부모로 쓴다. 현 리더가 없으면 중단한다 |
| `shared:<세션>` | `leader-check` (session 지정) — 실행기가 그 세션이 메시의 살아 있는 리더인지 확인하고, 아니면 아무것도 만들지 않고 중단한다 |
| `own` | 거절 |

`leader-check` 는 확인만 하는 action 이고, `mesh-join` 은 attach 에서 생성되지 않는다.

## 6. import 절차

`workspec.plan(doc, leader_choice)` 가 실행 순서를 action 목록으로 돌려준다. 실행기는 이
목록을 차례로 실행한다.

1. **검증** — `validate` 오류가 하나라도 있으면 아무것도 하지 않는다.
2. **references** — `file` 은 존재를 확인하고, `text`/`url` 은 epic 본문의 참고 절에 싣는다.
3. **계약 doc 이슈** — `contracts[]` 마다 `type: doc` 하나.
4. **이슈** — epic 이 먼저 생성되고(부모 epic 이 자식 epic 보다 먼저), 그 뒤 나머지 이슈가 생성된다. 각 이슈는
   `--external-ref spec:<name>:<key>` 를 갖는다. `beads: <id>` 가 있는 이슈는 이 단계를
   건너뛰고 그 id 를 채택한다(위 「이슈 채택」).
5. **의존** — `blocked_by` 마다 blocks 의존 하나. claunch API 에 의존 생성이 없으므로
   `claunch beads` 로 실행한다.

   3~5단계는 한 단계로 묶어서 쓴다(claunch-g980s, 아래 「보드 일괄 쓰기」).
6. **메시** — `mode: new` 면 `POST /api/mesh`. 이어서 `roles` 와 서브롤 역할을
   `PUT /api/mesh/{m}/roles` 로 업로드한다.
7. **리더** — own: spawn(`role: leader`, `workflow: improv-leader`) / shared: `mesh join` /
   attach: 이 자리에는 아무것도 없다. attach 의 `leader-check` 는 plan 의 맨 앞(1단계 직후)에
   오고, 실패하면 보드 쓰기를 포함한 뒤의 action 을 하나도 실행하지 않는다.
8. **에이전트** — 부모가 먼저 생성된다. 각 spawn 은 `mesh` 를 명시하고, 큐의 첫 이슈
   (priority 오름차순)를 `issue` 로 받는다. 이슈가 이미 있으므로 데몬은 새 이슈를 만들지
   않고 take 한다(`daemon/beads.py:839-881`). 큐의 나머지는 `update --assignee` 로 배정한다.
   sub-lead 의 오프닝 태스크에는 stack 서브 런을 열라는 지시가 붙는다.
9. **연결** — `connect` 마다 `PATCH /api/mesh/{m}/members/{a}/links/{b}`.

이슈를 메시보다 먼저 만드는 이유는 spawn 이 `--issue` 로 기존 이슈를 가리키게 하기
위해서다. 반대 순서면 데몬이 오프닝 태스크에서 이슈를 새로 만든다.

재실행: 이슈의 외부 참조, 메시 이름, 메시 안의 에이전트 handle 이 고정되어 있으므로
실행기(`workspec_import.execute`)는 이미 존재하는 항목을 재사용하고 새로 만들지 않는다.
의존과 결정 코멘트는 쓰기 전에 보드에서 같은 의존·같은 문구의 코멘트가 있는지 확인한다. 그래서 중간에 멈춘 import 는 같은
명령을 다시 실행하면 이어서 진행된다. 이번 실행이 만든 이슈에는 의존도 코멘트도 아직 없으므로
그 확인을 위해 보드를 읽지 않는다.

### 보드 일괄 쓰기 — `bd create --graph` 와 `bd batch`

예전 실행기는 이슈마다 `claunch beads create`, 의존마다 `dep list`(확인)와 `dep add`(쓰기)를
각각 하위 프로세스로 실행했다. `sz-m1`(이슈 229, blocks 의존 446)에서는 이 호출이 약 1,100회였고
import 에 약 22분이 걸렸다. 쓰기마다 dolt commit 이 하나씩 생기며, `bd batch --help` 도 이런
반복 호출이 sql-server 에서 쓰기 증폭을 일으킨다고 적는다. 지금은 plan 의 `issue`·`dep` action 을
첫 `issue` action 자리에서 한꺼번에 쓴다(`Importer._write_board`).

| 단계 | 쓰는 것 | 보드 호출 |
|---|---|---|
| 1. 기존 이슈 확인 | 라벨 `spec:<name>` 목록 한 번. 행에 실린 `dependencies` 로 기존 의존도 읽는다 | `list` 1회 |
| 2. 계약 graph | 새 계약 doc 이슈. 이슈 본문이 계약 이슈 id 를 적으므로 따로 먼저 만든다. 새 계약과 새 이슈가 함께 있을 때만 별도 호출이다 | `create --graph` 1회 |
| 3. 이슈 graph | 새 이슈 전부(제목·type·priority·labels·본문·external_ref·부모)와 새 이슈에서 출발하는 blocks 의존 전부 | `create --graph` 1회 |
| 4. 의존 batch | 기존 이슈에서 출발하는 새 blocks 의존(재import). 채택·보류(`kept`·`warned`·`reconcile`)·이미 있음 판정은 예전과 같다 | `batch -f` 1회 |

- graph plan 형식(bd 1.3.4, scratch 보드에서 확인): `{"nodes": [{"key", "title", "type",
  "priority", "labels", "description", "external_ref", "parent_key"|"parent_id"}], "edges":
  [{"from_key"|"from_id", "to_key"|"to_id", "type": "blocks"}]}`. `from` 이 `to` 를 기다린다
  (`dep add from to` 와 같은 방향). 응답의 `ids` 가 key 마다 만든 id 를 돌려준다. 모르는 필드는
  경고와 함께 버려지므로(예: `from`/`to`) 필드 이름은 이 형식 그대로 쓴다.
- 원자성: `create --graph` 와 `batch` 는 각각 한 트랜잭션이다. graph 가 실패하면 이슈가 하나도
  남지 않고(존재하지 않는 id 를 가리키는 edge 로 확인), batch 의 한 줄이 실패하면 앞 줄까지
  롤백된다(확인). 두 단계는 서로 다른 트랜잭션이므로 graph 뒤 batch 에서 멈추면 이슈는 남고,
  재실행이 그 이슈를 찾아 빠진 의존을 쓴다.
- 기존 의존 읽기: `bd list --json` 행의 `dependencies` 는 parent-child 를 포함한 저장 edge 전부이고
  `dependency_count` 는 parent-child 를 뺀 수다(`sz-m1` scratch 보드 229행 모두 일치). 두 값이
  맞는 행만 믿고(`workspec_import.row_blockers`), 맞지 않거나 그 필드가 없는 행(br)은 예전처럼
  `dep list` 로 읽는다.
- 계획 파일과 batch 파일은 호출마다 `mkstemp` 로 만든 파일(`$CLAUNCH_SCRATCH` 가 있으면 그 아래)이고
  호출 뒤 지운다.
- `Backend.create_graph`·`add_deps` 의 기본 구현은 예전처럼 하나씩 쓴다. 테스트의 가짜 보드와
  다른 Backend 는 이 기본 구현을 그대로 쓴다.
- 보드 호출 정책(`cli_beads.BOARD_CALL_ALLOWED`)은 `batch` 를 `batch -f <file>` 형태로만 허용하고,
  파일의 모든 줄이 `dep add <id> <id> [blocks]` 일 때만 실행한다(`cli_beads.batch_file_reason`).
  `bd batch` 는 `close`·`update ... force=true`·`create` 도 받지만, 이 쓰기들은 개별 동사의 형태
  검사(예: 셸에서 `close --force` 거절)를 받으므로 batch 파일로 그 검사를 건너뛰지 못하게 한다.
  내용을 읽을 수 없는 stdin 형태와 읽을 수 없는 파일도 거절한다. import 는 `claunch beads` 하위
  프로세스로 부르므로 shell door 로 들어온다.
- 결정 코멘트(`comment` action)와 `RECONCILE NEEDED` 코멘트는 `bd batch` 문법에 없으므로 예전처럼
  하나씩 쓴다.

### 재import 검사 — 쓰기 전에

마일스톤 명세는 생성기가 다시 내보낼 때마다 다시 올라온다. 그래서 실행기는 첫 action 을
실행하기 전에 보드를 읽어 이 명세가 보드에 있는 것과 어긋나지 않는지 확인한다
(`Importer.preflight`, 모든 import 경로 — CLI·Fleet 의 「명세 import」 모달·Fleet 실행 — 가 거친다). 아래 「거절」은
`SpecRefused` 이고 **보드에 아무것도 쓰지 않는다**. 같은 명세를 다시 올려도 다시 거절된다
(CLI 는 `nothing was written`, API 는 409 와 `resumable: false`).

| 경우 | 동작 |
|---|---|
| 같은 key, 같은 지문 | 재사용(`exists`). 같은 명세를 두 번 올리면 새 이슈 0, 새 의존 0 |
| 새 key | 추가 |
| 같은 외부 참조인데 지문이 다름(한쪽에만 있는 것도 다름) | 거절. 범위가 바뀌었으면 새 key 로 내거나 보드 이슈를 먼저 정리한다 |
| 마일스톤 에픽에 기록된 planner 와 명세의 planner 가 다름 | 거절. 에픽 하나는 연결 하나를 갖는다 |
| `parent` 가 명세 안 key 인데 그 이슈가 아직 id 를 갖지 못함 | 거절(이슈 0). 실행기도 부모 id 없이 이슈를 만들지 않는다 — 예전에는 부모 epic 보다 앞에 적힌 자식 epic 이 부모 없이 생겼다(`workspec_import.py` `_do_issue`) |
| 추가할 의존이 보드의 기존 의존과 합쳐 순환을 만듦 | 거절. 오류에 순환의 엣지마다 출처를 적는다(claunch-8ue0a): 보드에 아직 없는 명세 엣지는 `spec: issues.<a>.blocked_by: <b> … --drop-edge <a>:<b>`, 보드에 이미 있는 엣지는 `board: <id> (<a>) blocked by <id> (<b>)`(명세에도 있으면 그 사실을 덧붙인다). CLI 는 명세 엣지를 `<file>:<줄>:` 과 함께 한 줄씩 더 적는다. 사람이 뺄 엣지를 골라 `--drop-edge` 로 다시 import 한다 — import 가 스스로 엣지를 건너뛰지 않는다 |
| 보드에 있는 의존이 명세에서 빠짐 | 지우지 않는다. 로그에 `kept` 행 |
| 진행 중(`in_progress` 이거나 담당자 있음) 범위에 미완료 선행이 새로 생김 | 의존을 쓰지 않고 `reconcile` 행을 남긴다. 그 이슈에 `RECONCILE NEEDED: blocked_by <id> ...` 코멘트를 한 번 남긴다(재실행에서 반복하지 않는다) — 스케줄러가 이 코멘트로 재조정한다 |
| 닫힌 범위에 미완료 선행이 새로 생김 | 의존을 쓰지 않고 `warned` 행만 남긴다 |
| 새 선행이 이미 닫혀 있음 | 평소처럼 쓴다 |

### 같은 이름으로 다시 import — 명세의 이슈 삭제

재import 검사는 같은 외부 참조의 이슈를 닫힌 것까지 찾아 재사용하거나 지문이 다르면 거절한다.
그래서 import 한 명세를 버리고 같은 이름으로 처음부터 다시 올리려면 보드에서 그 명세의 이슈를
지워야 한다. Fleet 「에픽 관리」의 「에픽 삭제」와 `claunch spec delete` 가 그 경로다
(claunch-0h6d4, `src/claude_launcher/spec_delete.py`, 상세는 `docs/fleet.md` 7c절).

- 대상: 외부 참조가 `spec:<name>:` 으로 시작하는 이슈 전부(에픽 포함). 이름이 접두사로 겹치는
  다른 명세(`sz-m1` 과 `sz-m10`)는 `:` 까지 비교하므로 섞이지 않는다.
- 거절: `in_progress` 이슈, 살아 있는 세션이 assignee 인 열린 이슈, 세트 밖 의존 이슈
  (`--allow-outside` 로 명시하면 의존을 끊고 진행), 그 에픽의 살아 있는 스케줄러.
- 확인: 명세 이름을 그대로 입력해야 실행된다(되돌릴 수 없다). CLI 는 `--yes` 가 그 입력이다.
- 기록: 삭제 직전 대상 이슈의 전체 JSON(코멘트 포함)을
  `<데몬 디렉터리>/spec-deletions/<workspace>-<name>-<UTC 시각>.json` 에 남긴다.

```
claunch spec delete sz-m1 --workspace shelter-zero-2          # 미리보기만(쓰기 없음)
claunch spec delete sz-m1 --workspace shelter-zero-2 --yes    # 삭제
```

### 실행기와 CLI

```
claunch spec check  <file>                         # 검증 오류 목록(<file>:<줄>: <오류>), 없으면 ok
claunch spec preview <file> [--json]               # 띄울 세션 트리와 이슈의 착수 단계(쓰기 없음)
claunch spec plan   <file> --leader shared:s29     # action 목록(쓰기 없음), 이슈·의존 줄마다 board=new|exists
claunch spec plan   <file> --leader shared:s29 --diff   # board=new 줄만 출력하고 끝에 개수 요약
claunch spec import <file> --leader own --profile <p>
claunch spec import <file> --leader own --profile <p> --drop-edge F1:F2   # 그 blocked_by 줄을 빼고 import
```

`--drop-edge <from>:<to>`(반복 가능)는 `check`·`plan`·`import` 가 받는다(claunch-8ue0a). `from` 은
막힌 이슈의 key, `to` 는 그 이슈의 `blocked_by` 에 적힌 key 다. 세 명령은 명세에서 그 `blocked_by`
줄만 뺀 사본으로 돈다. key 에 `:` 가 들어갈 수 있으므로 모든 `:` 위치에서 나눠 보고, 명세의 엣지와
맞는 분할이 정확히 하나일 때만 받는다. 맞는 분할이 없거나 둘 이상이면 거절한다(`check` 는 exit 1,
`plan`·`import` 는 exit 2, 아무것도 쓰지 않는다). 같은 엣지를 여러 번 주면 한 번으로 친다.
뺀 엣지의 기록:

- `check`: `<file>:<줄>: dropped: issues.<from>.blocked_by: <to>` 줄. 명세 안의 순환도 이 옵션으로 뺄 수 있다.
- `plan`: `dep issue=<from> blocked_by=<to> board=dropped` 줄. `--diff` 는 이 줄을 `board=new` 목록과
  따로 출력하고, 요약 끝에 `; dropped: N dependency edge(s)` 를 붙인다. `--diff --json` 은 `"dropped": [...]`
  키에 싣는다.
- `import`: 로그의 `drop <from> dropped …` 행. 명세의 `type: epic` 이슈마다
  `DROPPED EDGE: <from> blocked_by <to> — … --drop-edge <from>:<to>` 코멘트를 한 번 남긴다(재실행에서
  반복하지 않는다). epic 이 없는 명세는 로그에만 남긴다. 그 엣지가 보드에 이미 있으면 보드의 의존은
  그대로 두고 행에 그 사실을 적는다.

`--drop-edge` 는 `spec import` 의 사람 전용 권한(`permissions` 의 `spec.import`)을 바꾸지 않는다.
대시보드의 「명세 import」 경로(`POST /api/spec/*`)는 아직 이 옵션을 받지 않는다.

`spec plan` 은 명세의 보드(`workspace` 의 보드)를 읽기만 해서 이슈·의존 줄마다 `board` 를
붙인다(claunch-3oipp). 이슈는 외부 참조 `spec:<name>:<key>`(채택한 이슈는 `beads:` id)가 보드에
있으면 `exists`, 없으면 `new` 다. 의존은 `(issue, blocked_by)` 엣지 하나 단위로, 보드에서 두 이슈
사이의 `blocks` 의존이 있으면 `exists` 다. 두 이슈가 모두 보드에 있어도 엣지가 없으면 `new` 이고,
`blocked_by` 의 이슈가 보드에 없으면 그 이슈와 엣지가 모두 `new` 다. `new` 인 의존을 import 가 실제로
쓸지 보류할지(`kept`/`reconcile`/`warned`)는 import 의 재import 검사가 정하며 이 표시에 들어가지 않는다.
보드를 읽지 못하면(명세에 `workspace` 가 없음, 미등록 이름, `claunch beads` 실패) 표시는 `unknown`
이고 stderr 에 이유를 적는다. 이때 `--diff` 는 무엇이 새것인지 말할 수 없으므로 exit 4 로 끝난다
(2 는 명세 오류, 3 은 권한 거절이다). `--json` 은 줄마다 같은 `board` 필드를 싣고, `--diff --json` 은
`{"actions": [<new 줄>], "summary": {"issues": {"new", "exists", "unknown"}, "deps": {...}}}` 이다.

대시보드 Fleet 페이지의 「명세 import」 모달(`docs/fleet.md` 7c절, 옛 주소 `#/spec` 은 이 모달을 연다)은 같은 세 동작을 `POST /api/spec/check`·`plan`·`import` 로
부른다. 바디는 `{"yaml": <명세 본문>, "leader": "own|shared:<세션>", "profile": "<p>",
"workspace": "<등록 워크스페이스 이름>"}` 이다. `workspace` 는 명세에 `workspace` 가 없을 때만
쓰고, 명세의 값과 다르면 거절한다. check·plan 의 `spec` 에는 import 가 쓸 보드 디렉터리
(`board_dir`)나 그것이 없는 이유(`board_error`)와 등록 워크스페이스 목록(`workspaces`)이 실린다.
검증 오류는 400 과 `errors` 목록으로, 리더 선택 오류는 400 과 `leader_error: true` 로, 보드를
정할 수 없는 import(명세와 바디 어디에도 `workspace` 가 없거나, 이름이 미등록이고 후보
디렉터리가 서버 검사를 통과하지 못함)는 400 과 `workspace_error: true` 로 답하며 아무것도
쓰지 않는다.
import 가 중간에 멈추면 409 에 그때까지의 `log` 와 `resumable: true` 를 싣는다. 재import 검사의
거절은 같은 409 에 `resumable: false` 다.

import 는 데몬 안의 job 으로 실행된다(claunch-9rjap). 큰 명세는 보드 쓰기 1건에 약 1.5초가
걸려 이슈 229건짜리 명세의 이슈 생성에만 약 5분이 걸렸으므로, 페이지는 job 을 시작하고 진행
상황을 조회한다.

| 경로 | 동작 |
|---|---|
| `POST /api/spec/import-jobs` | 바디·검사·거절은 `POST /api/spec/import` 와 같다(권한 `spec.import`, 400, 미등록 워크스페이스의 202 승인 카드). 통과하면 job 을 시작하고 202 `{"ok": true, "job": {...}}` 를 바로 돌려준다 |
| `GET /api/spec/import-jobs` | job 목록, 최근 것부터. 행에 `log` 는 없고 `log_count` 만 있다. `?spec=<이름>`, `?state=<상태>`(`active` 는 `running`·`cancelling` 둘 다) 로 거른다 |
| `GET /api/spec/import-jobs/{id}?since=N` | job 하나. `log` 는 N번째 행부터 싣고 `log_from` 이 그 N 이다. 페이지는 받은 행 수를 N 으로 보내 새 행만 붙인다 |
| `POST /api/spec/import-jobs/{id}/cancel` | 권한 `spec.import`. 다음 action 앞에서 멈추라고 표시하고 `state: cancelling` 을 돌려준다. 이미 끝난 job 은 409 |

- job 의 필드: `id`(`sij-…`), `spec`(명세 이름), `summary`(check 의 `spec` 과 같은 요약), `actor`,
  `state`(`running`·`cancelling`·`done`·`failed`·`cancelled`), `done`·`total`(실행을 마친 action 수와
  plan 의 action 수, 재import 검사가 끝나기 전에는 `total` 이 0), `current`(실행 중인 action 의
  plan 한 줄. 보드 일괄 쓰기 동안에는 `board-write step=graph issues=<n> deps=<m>` 이나
  `board-write step=batch deps=<m>` 처럼 단계 한 줄이다), `log`, `error`, `status`(같은 결과를 `POST /api/spec/import` 가 냈을 HTTP 코드),
  `resumable`, `fleet_proposal`(마일스톤 명세가 제안을 냈을 때만), `started_at`·`finished_at`.
- 취소는 action 사이에서 확인하고, 보드 일괄 쓰기 안에서는 단계(graph·batch) 사이에서 확인한다.
  보드 일괄 쓰기는 `done` 을 그 단계 전체의 action 수만큼 한 번에 올린다. 실행 중인 action 이나
  단계 하나는 끝까지 실행되고, 이미 실행된 것은 보드에 남는다. 같은 명세를 다시 import 하면 그것을 재사용하고 이어서 진행한다. 취소된 job 은
  Fleet 실행 제안(`docs/fleet.md` 7a절)을 내지 않는다. 마지막 action 이 실행되는 중에 취소를
  요청해도 마찬가지다.
- 같은 명세 이름의 job 이 실행 중이면 두 번째 시작은 409 `already_running: true` 와 실행 중인
  job 으로 거절한다. 두 import 가 같은 보드에 동시에 쓰면 서로가 아직 만들지 않은 항목을 각자
  만들어 중복이 생기기 때문이다. 고친 YAML 이 기존 job 에 조용히 붙지 않도록 기존 job 을
  돌려주는 대신 거절한다. 페이지는 그 job 에 연결해 진행 상황을 보여 준다.
- `POST /api/spec/import` 는 응답 형식을 그대로 유지한다. 내부에서 같은 job 을 시작하고 끝날
  때까지 기다리므로 중복 시작 거절도 같이 받는다. 연결이 끊겨도 job 은 계속 실행된다.
  CLI(`claunch spec import`)와 마일스톤 대기열은 HTTP 경로를 거치지 않고
  `workspec_import.execute` 를 직접 부르며, 새 인자 `progress`·`cancelled` 의 기본값이 이전
  동작과 같으므로 바뀌지 않는다.
- job 은 데몬 메모리에만 있다. 끝난 job 은 최근 20개까지 남고, 데몬을 재기동하면 사라진다.
  보드에 쓴 것은 남으므로 같은 명세를 다시 import 하면 이어서 진행한다.
- 페이지는 1초 간격으로 job 을 조회해 진행 막대(`done / total`), 실행 중인 action, 결과 행을
  갱신하고 「import 취소」 버튼을 보여 준다. 페이지를 열 때 `?state=active` 로 실행 중인 job 을
  찾아 연결하므로, 새로 고치거나 다른 화면에서 돌아와도 진행 상황이 다시 표시된다.
- 마일스톤 명세의 job 이 끝나면 페이지는 job 의 `fleet_proposal` 을 「Fleet 실행 제안」 블록으로
  보여 준다: 결과(`filed`·`skipped`·`refused`), 사유(`why`), 에픽, 거절에 실린 사전 점검 행
  (`preflight`, 점검·통과/실패·내용)이다. `filed` 이거나 대기 중인 제안을 가리키는 `skipped` 이면
  「제안 열기」 버튼이 Fleet 페이지의 제안 창(`FleetPage.openProposal`)을 연다. 이 블록이 없을 때는
  제안이 거절된 import 가 결과 없는 import 로 보였다(2026-12-08, `sz-m1` 실측: import 는 200 으로
  끝났고 제안은 사전 점검 실패로 refused 였다).
check 는 오류마다 그 오류가 가리키는 YAML 줄(`lines`, `errors` 와 같은 순서, 모르면 null,
`workspec.locate`)을, 통과한 명세에는 세션·작업 미리보기(`preview`, `workspec.preview`)를
함께 싣는다. 페이지는 입력이 멈추면 check 를 스스로 부르고, 오류의 「줄 N」 버튼으로 그 줄을
선택하며, 리더를 고르기 전에 미리보기를 보여 준다. `GET /api/spec/template` 은 검증을 통과하는
예시 템플릿(`workspec.TEMPLATE`)을 돌려준다. 같은 템플릿과 작성 규칙이 `claunch install` 이
설치하는 `work-spec` skill 에 실린다(`workspec_skill.py`).
사람(에이전트가 아닌 호출자)이 페이지에서 import 하면 자식 spawn 은 데몬 안에서
`api.spawn_child_as_person` 으로 실행되어, 명세의 `profile`·`model` 이 `spawn.allow_profile`
설정과 무관하게 적용된다(`spawn.check(person_fields=True)`). 에이전트 호출자와 CLI 는 이전처럼
spawn 정책을 따른다.

| 항목 | 동작 |
|---|---|
| 보드 위치 | 명세의 `workspace`(등록 워크스페이스 이름)가 가리키는 디렉터리. **둘 다 없으면 CLI 도 거절한다** — 예전에는 CLI 가 `os.getcwd()` 로 떨어졌고, 웹만 400 으로 막혀 CLI 가 새는 길이었다(claunch-e6iew 4절). `file` 참고 자료도 이 디렉터리 기준이다. 웹 경로에서 고른 `workspace` 는 spawn 되는 세션의 워크스페이스로도 쓰인다 |
| 보드 쓰기 | `claunch beads` 를 하위 프로세스로 실행한다. 이슈와 의존은 `create --graph`·`batch -f`(위 「보드 일괄 쓰기」), 코멘트는 `comments add`, 배정은 `update --assignee` 다 |
| 이슈 본문 | `## 목표 / ## 범위 / ## 완료 증거 기준` 뒤에 참고 자료(epic 은 전부), 계약 doc 이슈 id, gds6 필드(`rule_ids`·`size`·`changes`·`contract`), `## 명세 지문`, 마일스톤 에픽이면 `## 계획 도구 연결`, 사람 몫, 미결 결정, `## 출처` 를 붙인다 |
| own 리더 | `POST /api/sessions` 로 만드는 최상위 세션이다. 세션에는 profile 이 필요하므로 `--profile` 이 없으면 거절한다. 리더 세션에는 이슈를 만들지 않는다(`beads: false`) |
| 에이전트 spawn | `POST /api/sessions/{부모}/children`. reviewer 가 아닌 에이전트는 각자 worktree `spec-<name>-<id>` 를 받는다(`worktree` 로 바꿀 수 있다: `auto` 는 데몬이 짓는 새 이름, `none` 은 worktree 없음, 그 밖의 문자열은 그 이름이다. `""`·`true`·`false` 는 spec check 가 거절한다, claunch-ouvjx). 예외: spec 의 `workspace` 가 git 저장소 루트가 아니면(다른 저장소의 하위 디렉터리, git 밖) 자동 worktree 를 붙이지 않고 그 workspace 에서 실행한다 — worktree 는 감싼 저장소의 루트에서 잘리고, 그 checkout 에서는 workspace 의 보드가 보이지 않는다(claunch-1yeul). 부모가 없는 에이전트는 `POST /api/sessions` 로 가고, 그 라우트는 `workspace` 키를 읽지 않으므로 바디에 `cwd` 로 workspace 경로를 싣는다. 워크플로가 비어 있는 에이전트(reviewer)는 `-` 로 보내 부모 런의 기본 자식 워크플로를 받지 않게 한다. 큐가 빈 에이전트는 바디 `beads: false` 로 보내 이슈를 만들지 않는다(MCP spawn 툴의 `no_issue` 는 API 에 닿기 전에 이 값으로 바뀐다, `mesh_mcp._SPAWN_RENAMED`) |
| 역할 업로드 | 메시의 현재 사용자 정의 역할 문서에 명세의 `roles` 와 서브롤(`stance` = prompt)을 덮어 `PUT /api/mesh/{m}/roles` 로 올린다 |
| 중단 | `leader-check` 실패, 없는 `file` 참고 자료, 데몬 오류에서 멈춘다. 그 전에 실행된 action 은 남고, 재실행이 이어서 진행한다. 재import 검사의 거절은 첫 쓰기 전에 멈춘다 |

### workspace 가 등록되어 있지 않을 때 — 사람만 허가한다

`workspace:` 이름이 이 머신에 등록되어 있지 않으면 import 는 **묻고 멈춘다**
(claunch-e6iew 4절, 사용자가 2026-11-11 에 「spec import 시에 확인하고 생성하는 경로를
두기로 했던 것도 잊지마」로 이름을 댄 항목이다). 절차는 다섯 가지다.

1. **서버가 후보를 직접 확인한다.** 후보는 명세의 `workspace_path`, 없으면
   `<데몬 cwd>/<workspace 이름>`. `daemon/workspace_gate.check_candidate` 가 디렉터리
   존재와 `.beads/` 아래 보드를 직접 본다. **YAML 이 「보드 있음」이라고 적은 것은 근거가
   아니다.**
2. **보드가 없으면 카드를 띄우지 않는다.** 없는 경로·디렉터리가 아닌 경로·보드 없는
   디렉터리는 400 `workspace_error` 로 끝나고, 사람에게 승인 버튼을 보이지 않는다.
3. **사람이 승인하면 등록하고 import 를 계속한다.** 카드는 이름과 서버가 확인한 보드
   경로를 함께 보여 준다. 승인은 그 디렉터리를 `workspaces.add` 로 명세의 이름에
   등록하고(`permissions.workspace.register` 를 지난다), 호출자는 같은 import 를 다시
   실행해 이름이 처음부터 알려져 있었던 것과 똑같이 진행한다.
4. **승인 버튼을 누르는 순간 경로를 한 번 더 확인한다.** 카드를 띄운 뒤 디렉터리가
   움직였거나 보드가 사라졌으면 등록하지 않고 요청을 `rejected` 로 정산하며, 사유에
   무엇이 달라졌는지 적는다. 카드의 약속은 그때의 디렉터리에 대한 것이고, 쓰기는 지금의
   디렉터리에 대한 것이다.
5. **거부하면 아무것도 쓰지 않는다** — 등록 없음, 보드 쓰기 0건, 세션 0개. 요청은
   `rejected` 로 남는다.

**agent 가 부르면 카드 없이 즉시 실패한다.** 카드는 사람에게 하는 질문이고, agent 가
카드를 만들 수 있으면 사람이 무엇을 보게 될지를 agent 가 고르는 셈이다. agent 의 미등록
워크스페이스 import 는 403 이고 `workspace_requests` 에 아무것도 남지 않는다.

대기 중인 요청은 `GET /api/workspace-requests` 에 보이고(`pending` 목록),
`POST /api/workspace-requests/{id}/approve|reject|extend` 로 답한다. 상태는
`<데몬 디렉터리>/workspace-requests.json` 에 남아 데몬 재기동에도 살아 있고, 무응답은
`rejected` 로 만료된다 — spawn 게이트의 무응답 승인과 다르다. 여기서 승인은 디렉터리를
등록하는 일이라, 자리에 없는 사람이 승인한 것이 되면 안 된다.

### `permissions` — 입구 권한 표 (config)

claunch 의 작업 실행 입구 세 곳(spec import · fleet launch · workspace 등록)은 원래
**사람의 동작**이다. 그런데 agent 도 같은 HTTP 라우트에 닿을 수 있고, 그 결정이 라우트마다
따로 있었다(`daemon/fleet_api.py` 는 agent 를 403 으로 거절하고, `daemon/spec_api.py` 는
그대로 실행했다). 같은 축을 두 곳에서 답하면 갈린다. 그래서 한 표로 모았다
(`claude_launcher.permissions`).

```yaml
# ~/.claude-launcher/.claunch.yaml
permissions:
  spec.import:        {agent: deny}
  spec.plan:          {agent: allow}   # dry-run 은 쓰기가 없으므로 agent 도
  fleet.launch:       {agent: deny}
  workspace.register: {agent: deny}
  milestone.verify.waive: {agent: deny}
  milestone.export:   {agent: deny}
  milestone.decision.answer: {agent: deny}
  milestone.run.stop.agent:  {agent: allow}
  milestone.decision.new:    {agent: deny}
  milestone.reject:          {agent: deny}
```

| 동작 | 기본값 | 뜻 |
|---|---|---|
| `spec.import` | deny | 보드·메시·세션을 만든다 |
| `spec.plan` | allow | 쓰기 없는 dry-run |
| `fleet.launch` | deny | 사람이 고른 프로필로 자식을 만든다 |
| `workspace.register` | deny | 디렉터리를 보증한다 |
| `milestone.verify.waive` | deny | 마일스톤 확인 항목을 실행 확인 없이 닫는다(`claunch milestone verify waive`, 거절 시 exit 9). 결과 기록(`verify record`)은 이 표의 대상이 아니다 |
| `milestone.export` | deny | gds6 명세를 내보내며 gds6의 끝난 묶음을 다시 연다 |
| `milestone.decision.answer` | deny | gds6 결정 카드에 사람의 선택을 쓴다(`milestone gds6 decision answer`, 거절 시 exit 9) |
| `milestone.run.stop.agent` | allow | 에이전트 세션이 gds6 배달 실행을 직접 중단하고 스레드에 보고한다(`milestone unlock stop --apply`, 거절 시 gds6를 부르지 않고 exit 9). 사용자 지시(th-9e6516 m-67ded38f)에 따라 기본값이 allow다 |
| `milestone.decision.new` | deny | gds6 결정함에 질문 카드를 연다(`milestone gds6 decision new`, 거절 시 exit 9) |
| `milestone.reject` | deny | gds6 설계 회차를 반려해 다음 회차를 연다(`milestone gds6 reject --apply`, 거절 시 exit 9). 미리보기(`--apply` 없음)는 읽기만 해서 표의 대상이 아니다 |

**표에 없는 동작의 기본값은 `deny` 다**(`permissions.UNLISTED`). 표는 배포가 연 예외의
목록이므로, 나중에 붙는 입구는 닫힌 채로 시작하고 사람이 일부러 연다. 반대 기본값이면
새 입구가 누가 알아채기 전까지 열려 있다. `permissions.problems()` 가 오타와 모르는 키를
보고하고, 형식이 틀린 값은 `deny` 로 읽힌다(설정 오타가 500 이 되지 않게).

**사람은 표와 무관하게 통과한다.** 표가 판정하는 축은 `agent` 하나다. 사람(헤더 없는
요청, 대시보드의 쿠키)의 클릭은 agent 의 요청이 올라가는 대상이지 표의 피고가 아니다.

**`milestone.*` 행은 대시보드에서 바꾼다**(claunch-4iggu). Settings ▸ Milestone
(`#/settings/milestone`)이 다섯 행의 agent 값, 기본값, 값의 출처(기본값 / 설정 파일 / 잘못
적힌 줄)를 보여 주고, 사람이 값을 골라 저장한다(`GET`·`POST /api/permissions/milestone`,
본문 `{action, agent}`). 이 쓰기의 사람 판정은 위의 읽기 판정보다 좁다: 대시보드 로그인
(쿠키)이어야 하고 agent 액터가 아니어야 한다(`daemon/api._person_refusal`). 토큰으로 인증한
요청은 액터 헤더가 없어도 403 이다 — 모든 세션이 토큰을 갖고 있으므로, 그렇지 않으면 agent 가
스스로 자기 입구를 열 수 있다. 이 판정도 아래 절의 이유로 보안 경계가 아니라 정책이다.
저장은 `permissions.set_agent`(`store.update`)가 그 행의 `agent` 값 하나만 바꾸고 다른 행과
다른 키는 그대로 둔다. store 는 파일 전체를 다시 쓰므로 YAML 주석은 남지 않는다(다른
Settings 저장과 같다). `permissions.allows` 는 호출마다 설정을 읽으므로(`store.load`) 저장한
값은 데몬 재시작 없이 적용된다. 워크트리 쓰기 권한은 Permissions 페이지(`#/permissions`)의
것이고, 두 화면은 서로 링크만 건다.

### 이건 보안이 아니라 정책이다

**이 표는 보안 경계가 아니다.** actor 는 요청이 헤더(`X-Claunch-Actor`)로 **스스로 밝히는
값**이다(`daemon/actors.py:25-30`, 코드 주석 그대로 "a declaration, not proof"). HTTP 계층은
토큰 하나를 공유하므로, 헤더를 `user` 로 적는 호출자는 사람으로 읽힌다.

그래서 이 표가 막는 것은 **정직한 agent 의 실수**다 — 워크플로의 라우트가 원래 가지 말아야
할 입구에 닿는 경우. **속이려는 호출자는 막지 못한다.** 진짜 차단(토큰 분리·호출자 인증)은
이 범위 밖이고 별도 이슈로 다룬다(claunch-e6iew 「범위(포함·제외)」 절). 이 문서는 그 문제를
푼다고 주장하지 않는다. `docs/fleet.md` 3절에 같은 구분이 있다.

**CLI 도 같은 표를 지난다.** 관리 세션의 셸은 `CLAUNCH_SESSION` 을 갖고
(`actors.env_header`), `claunch spec import` 와 `claunch workspace add` 가 그 값으로
agent 판정을 한다. 웹만 막히고 CLI 로 새는 길을 남기지 않는다.

## 7. 구현 범위

| 항목 | 상태 |
|---|---|
| 형식, 검증(`validate`), 리더 결정(`resolve_leader`), 실행 순서(`plan`) | 구현됨, `tests/test_workspec.py` |
| 실행기(보드 쓰기, 메시 생성, spawn, 연결)와 `claunch spec check/plan/import` CLI | 구현됨, `src/claude_launcher/workspec_import.py`, `tests/test_workspec_import.py` |
| 리더 없는 트리(`leader: none`, `parent: none`, `coordinator`, `inputs`, `start_issue`, `project`) | 구현됨, `tests/test_workspec.py` G 절, `tests/test_fleet.py` |
| 마일스톤 명세(`planner`, 마일스톤 에픽, `fingerprint`, 쓰기 전 재import 검사, 부모 미해결 거절) | 구현됨, `tests/test_workspec_milestone.py` (claunch-workspec-ready-dispatcher-uegb4.1) |
| 마일스톤 스케줄러·워커 워크플로, Fleet `milestone` 프리셋 | 구현됨, `docs/milestone.md`, `tests/test_milestone.py`·`test_milestone_workflows.py` (claunch-workspec-ready-dispatcher-uegb4.2) |
| 웹 UI 에서 명세 검증·plan·import | 구현됨. 대시보드 Fleet 의 「명세 import」 모달(`web/static/spec-page.js`, `fleet-page.js`), API `POST /api/spec/check·plan·import`(`daemon/spec_api.py`), `tests/test_spec_api.py`, `tests/web/specpage_check.js` |
| import 진행 표시·취소 | 구현됨(claunch-9rjap). API `/api/spec/import-jobs`(`daemon/spec_api.py`), `workspec_import.execute` 의 `progress`·`cancelled`, `tests/test_spec_api.py`, `tests/test_workspec_import.py`, `tests/web/specpage_check.js`. CLI 와 마일스톤 대기열의 진행 표시는 없다 |
| 명세의 이슈 삭제(같은 이름 재import), `claunch spec delete` | 구현됨(claunch-0h6d4). `src/claude_launcher/spec_delete.py`, API `/api/fleet/epics/<spec>/delete-preview·delete`(`daemon/fleet_api.py`), `tests/test_spec_delete.py` |
| 서브롤 stance 를 브리핑에 싣기(현재는 태스크 앞 prompt 로 대신함) | 후속 작업. 관련: `claunch-a6azt` |
| gds6 issue-gen 이 이 명세를 직접 내보내는 출력기 | gds6 브랜치 `s90-gds6-workspec-export` 에 있음, gds6 master 미머지(`claunch-j8hhs`) |
| 참고 자료 파일을 세션 워크트리에 복사하는 방식 | 미정 |
