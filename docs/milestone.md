# 마일스톤 스케줄러·워커

마일스톤 명세(`docs/work-spec.md` 「planner — 마일스톤 명세」)를 import 한 뒤 Fleet 의
`milestone` 프리셋을 한 번 실행하면, 스케줄러가 마일스톤 에픽의 범위 일감을 선행 순서대로
워커에게 주고 설계 → 구현 → 판정 → 병합 후보 시험 → 통합 브랜치 병합 → 닫기까지 진행한다.
합의는 gds6 스레드 th-1a6429 seq 8234·8237·8239, 이슈는
claunch-workspec-ready-dispatcher-uegb4.2 다.

| 구성 요소 | 위치 |
|---|---|
| 판정과 보드·git 쓰기 | `src/claude_launcher/milestone.py`, `claunch milestone` (`cli_milestone.py`), `tests/test_milestone.py` |
| 스케줄러 워크플로 | `src/claude_launcher/workflows/v2/milestone-scheduler-v2.yaml` |
| 워커 워크플로 | `src/claude_launcher/workflows/v2/milestone-worker-v2.yaml` |
| 범위 하나의 런(워커가 동적 호출) | `src/claude_launcher/workflows/v2/milestone-scope-v2.yaml` (`kind: procedure`) |
| 워크플로 시험 | `tests/test_milestone_workflows.py` |
| Fleet 프리셋 | `fleet.BUILTIN["milestone"]` (`src/claude_launcher/fleet.py`), `tests/test_fleet.py` |

범위 밖: master 반영(claunch-89t5y), 업로드 화면, 마일스톤 사이 자동 연결.

## 1. 보드의 모양

마일스톤 명세 import 가 만드는 것(`workspec._milestone_errors` 가 강제한다):

- 에픽 하나. 외부 참조 `spec:<이름>:milestone`, 라벨 `spec:<이름>`, 본문 `## 계획 도구 연결`
  절에 planner 블록.
- 범위 일감: 에픽의 직접 자식, `type: task`, 본문 `## 명세 지문`.
- 「한 판 확인」: 에픽의 직접 자식, `type: chore`, 라벨 `human`, 모든 범위에 막혀 있다.

스케줄러가 쓰는 표시:

| 표시 | 종류 | 뜻 |
|---|---|---|
| `MILESTONE ASSIGNED: <워커>` | 코멘트 | 배정. assignee 도 그 워커로 바뀐다 |
| `decision-wait` | 라벨 | 설계가 사람의 결정을 기다린다. 코멘트 `DECISION WAIT: <설계 진행 화면 주소>` |
| `reconcile` | 라벨 | 재조정 요청이 열려 있다. 해결될 때까지 병합·닫기 보류 |
| `MERGE CANDIDATE FAILED: @ <HEAD> + <워커> ...` | 코멘트 | 병합 후보의 병합 또는 시험이 실패했다. 실패 수에 든다 |
| `SCOPE FAILED: ...` | 코멘트 | 워커가 실패를 보고했다. 실패 수에 든다 |
| `GDS6 UNREACHABLE: ...` | 코멘트 | 계획 도구에 연결할 수 없었다. 실패 수에 들지 않는다 |
| `DEFERRED: ...` | 코멘트 + 상태 deferred | 실패 수가 한도에 닿았다 |
| `MILESTONE MERGED` | 코멘트 | SHA 3개: 설계 기준, 워커 결과, 병합 결과(+ 이전 통합 HEAD) |
| `CONFIRM REQUESTED @ <HEAD>` | 「한 판 확인」 코멘트 | 확인 요청. 한 번만 남는다 |

## 2. `claunch milestone`

모든 명령은 `--spec <이름>` 과 `--json`, 보드가 있는 저장소 안 디렉터리 `--board`(기본은 현재
디렉터리)를 받는다. 종료 코드: 0 성공, 1 거절(에픽 없음, 범위 아님, 준비 안 됨, 후보 실패),
argparse 오류는 2.

| 명령 | 하는 일 |
|---|---|
| `epic` | 외부 참조로 에픽을 찾고 기록된 planner 블록을 돌려준다. 없거나 둘 이상이면 거절한다. 에픽을 만들지 않는다 |
| `state [--concurrency N]` | `next` 와 범위 분류(closed, deferred, decision, reconcile, active, ready, blocked) |
| `ready` | 고정 조회의 결과 |
| `assign <범위> --to <워커>` | ready 인 범위 하나에 assignee 와 배정 코멘트. 동시 수를 넘으면 거절 |
| `integrate <범위> --worktree <dir> --worker-sha <sha> --base-sha <sha> [--test CMD] [--partial] [--limit N]` | 병합 후보 시험과 병합(3절) |
| `fail <범위> --kind worker\|candidate\|unreachable --detail ...` | 실패 하나 기록, 한도면 미룸 |
| `decision <범위> --url <주소>` / `--clear` | 결정 대기 표시와 해제 |
| `confirm [--head <sha>]` | 모든 범위가 닫혔을 때만 「한 판 확인」 요청 |
| `worktree --dir <dir>` | planner 의 repo 에서 통합 브랜치 워크트리를 만들거나 재사용 |

결정 질문에 답하는 명령은 없다. 답은 사람이 계획 도구의 설계 진행 화면에서 한다.

### 고정 조회

```
br ready --parent <에픽> --unassigned --type task --sort priority --json
```

`milestone.ready_args` 한 곳에 있다. `--recursive`·`--epic` 을 쓰지 않으므로 워커가 범위 아래에
만든 손자 일감은 나오지 않는다(`test_the_fixed_query_returns_no_grandchild_on_a_real_board`
가 실제 br 보드에서 잰다 — 같은 보드에서 `--recursive` 는 손자를 돌려준다). `--type task` 라서
「한 판 확인」(chore)도 나오지 않는다.

### state 의 next

| next | 조건 |
|---|---|
| `assign` | ready 범위가 있고 진행 중(assignee 있음, 결정 대기·미룸 제외) 범위 수가 동시 수보다 작다 |
| `wait` | 닫히지 않은 범위가 남았다 — ready 가 0 이어도 미룸·결정 대기·막힘·진행 중이 남으면 여기다 |
| `confirm` | 모든 범위가 닫혔고 「한 판 확인」이 열려 있다 |
| `done` | 모든 범위와 「한 판 확인」이 닫혔다 |

결정 대기와 미룸 범위는 동시 수에 들지 않는다. 그래서 결정 대기 범위가 남아 있는 동안에도
다른 범위가 배정·진행된다.

## 3. 병합 (`integrate`)

1. 범위가 일부만 끝났거나(`--partial`) `reconcile`·`decision-wait` 라벨이 있으면 아무것도
   쓰지 않고 `held` 로 끝난다.
2. 스케줄러의 워크트리가 통합 브랜치에 있고 추적 파일 변경이 없는지 확인한다.
3. 통합 HEAD 에서 임시 detached 워크트리(`$CLAUNCH_SCRATCH` 아래)를 만들고 워커 결과를
   `--no-ff` 로 병합한다. 이 병합 커밋이 병합 후보다.
4. 후보에서 시험 명령을 실행한다. 명령은 `--test`, 없으면 planner 블록의 `candidate_test`
   키다. 둘 다 없으면 거절한다.
5. 병합 충돌이나 시험 실패: 범위에 `MERGE CANDIDATE FAILED` 코멘트를 남기고 `failed`.
   통합 브랜치 ref 와 범위 상태(open, assignee)는 그대로다. 실패 수가 한도에 닿으면 미룬다.
6. 통과: 시험 중 통합 HEAD 가 움직였으면 `stale`(아무것도 쓰지 않음, 다시 부른다). 아니면
   통합 브랜치를 후보로 fast-forward 하고, 범위를 닫고(`merged into <브랜치> at <후보>`),
   SHA 3개 코멘트를 남긴다.
7. 임시 워크트리는 결과와 상관없이 지운다.

워커 단독 판정이 통과해도 후보 시험이 실패할 수 있다(통합 브랜치에 다른 범위가 먼저 들어간
경우). `test_a_failing_candidate_leaves_the_ref_and_the_scope` 가 그 경우를 실제 git 저장소로
잰다: 워커 트리와 통합 HEAD 는 각각 시험을 통과하고 둘을 합친 후보만 실패한다.

## 4. 스케줄러 워크플로 `milestone-scheduler-v2`

시작 입력: `spec`(필수), `concurrency`(기본 1), `fail_limit`(기본 3), `candidate_test`,
`worktree`(기본 `$CLAUNCH_SCRATCH/integration`).

| 노드 | 하는 일 |
|---|---|
| `locate` | `claunch milestone epic`. 에픽이 없으면 fail 과 thread 알림. gds6 명령 판과 서버 응답을 한 번 확인 |
| `prepare` | `claunch milestone worktree` 로 통합 브랜치 워크트리를 만든다(스케줄러 소유). 그 경로로 첫 scan |
| `dispatch` | 쌓인 사건 처리(워커 보고 → integrate·fail·decision), 배정(assign + 워커에게 메시), `state` 의 next 보고 |
| `wake` | `par race`: 600초 타이머(주기적 재조회), `woke`(워커 메시 보고·사용자 지시), 사람·부모의 정지 선택 |
| `confirm` | next 가 confirm 이면 `claunch milestone confirm` 과 사용자 알림 |
| `stopped` | 정지 기록. 범위·배정은 그대로 |

병합에 성공하면 통합 브랜치를 다시 실측(scan)한다. 결정 질문 보고가 오면 그 범위만 결정 대기로
두고 주소를 사용자에게 알린다.

## 5. 워커 워크플로 `milestone-worker-v2`

`await-scope`(배정 대기) → `scope`(`milestone-scope-v2` 동적 호출) → `report`(결과 보고와 병합
결과 대기)를 범위마다 반복한다. 범위 하나는 `flow_call` 로 연 새 중첩 런(`<scope>~c<n>`)이고,
그 런의 입력은 범위 일감, 패킷, 연결 정보뿐이다.

`milestone-scope-v2`:

| 노드 | 하는 일 |
|---|---|
| `rebase` | 워커 몫의 planner `repo` 워크트리(`$CLAUNCH_SCRATCH/scope-<범위>`)에 통합 브랜치 끝에서 작업 브랜치를 새로 만든다. 그 SHA 가 설계 기준. 세션 cwd(같은 명세의 워커들이 함께 쓰는 workspace)에서는 브랜치를 바꾸지 않는다(claunch-1yeul) |
| `design` | `<command> design` → `<command> wait`. 3(결정 대기)이면 설계 진행 화면 주소를 스케줄러에게 보내고 다시 기다린다. 2(연결 불가)는 스케줄러에게 따로 알린다. 0 이면 `<command> packet`. 범위 일감에 `DESIGN <run id> @ <기준 SHA>` 코멘트 하나 |
| `build` | 구현·시험. 범위 밖 전제를 발견하면 선행 이슈를 만들어 범위를 막고 `blocked` 로 돌아간다 |

돌려주는 값: 범위 id, 워커 결과 SHA, 설계 기준 SHA, 설계 id, partial, 소요 시간(초),
컨텍스트 사용량, 세부 일감 수.

워커 쪽 두 정의에는 선택(choose) 노드가 없고, 동적 호출은 `milestone-scope-v2` 하나뿐이며,
gds6 명령은 design·wait·packet 만 쓴다(`tests/test_milestone_workflows.py`). 결정에 답하는
경로가 없다.

## 6. Fleet 프리셋 `milestone`

```
sched (coordinator, milestone-scheduler-v2)   ← 이슈 없음, 시작 입력 spec = 오프닝 태스크 첫 줄
├─ w1 (worker, milestone-worker-v2)           ← 시작 이슈 대기(pending)
└─ …                                           (workers, 기본 1, 1–6)
```

- 오프닝 태스크 첫 줄에 명세 이름을 적는다. 루트 노드의 `task_input: spec` 이 그 줄을 루트
  런의 시작 입력 `spec` 으로 넣는다(`docs/fleet.md` 4절).
- 루트는 `issue: none` 이라 에픽을 만들지 않는다. 같은 명세 이름으로 다시 실행해도 보드에
  새 이슈가 생기지 않고 스케줄러는 같은 마일스톤 에픽을 찾는다
  (`test_a_fleet_launch_again_with_the_same_spec_name_works_the_same_epic`).
- 워커는 `start_issue: pending` 으로 뜨고, 스케줄러의 배정 메시지로 첫 범위를 받는다.
