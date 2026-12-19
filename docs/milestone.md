# 마일스톤 스케줄러·워커

마일스톤 명세(`docs/work-spec.md` 「planner — 마일스톤 명세」)를 import 한 뒤 Fleet 의
`milestone` 프리셋을 한 번 실행하면, 스케줄러가 마일스톤 에픽의 범위 일감을 선행 순서대로
워커에게 주고 설계 → 구현 → 판정 → 병합 후보 시험 → 통합 브랜치 병합 → 닫기까지 진행한다.
모든 범위가 닫히면 엔진 빌드(에픽에 명령이 있을 때) → 「한 판 확인」 → master 반영(local/pr) →
gds6 결과 동결까지 이어 간다(8절, claunch-mrfkg).
합의는 gds6 스레드 th-1a6429 seq 8234·8237·8239, 이슈는
claunch-workspec-ready-dispatcher-uegb4.2 다.

| 구성 요소 | 위치 |
|---|---|
| 판정과 보드·git 쓰기 | `src/claude_launcher/milestone.py`, `claunch milestone` (`cli_milestone.py`), `tests/test_milestone.py` |
| 스케줄러 워크플로 | `src/claude_launcher/workflows/v2/milestone-scheduler-v2.yaml` |
| 워커 워크플로 | `src/claude_launcher/workflows/v2/milestone-worker-v2.yaml` |
| 사용자 추가 요청(스케줄러의 side 런) | `src/claude_launcher/workflows/v2/milestone-request-v2.yaml` (11절) |
| 범위 하나의 런(워커가 동적 호출) | `src/claude_launcher/workflows/v2/milestone-scope-v2.yaml` (`kind: procedure`) |
| 워크플로 시험 | `tests/test_milestone_workflows.py` |
| Fleet 프리셋 | `fleet.BUILTIN["milestone"]` (`src/claude_launcher/fleet.py`), `tests/test_fleet.py` |

마일스톤 명세 파일 업로드와 마일스톤 사이의 차례는 Fleet 현황 탭의 마일스톤 대기열이 맡는다
(docs/fleet.md 7b절, claunch-ptgkg) — 앞 마일스톤이 `done` 이면 다음 명세를 import 하고 실행 제안을 올린다.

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
| `decision-wait` | 라벨 | 설계가 사람의 결정을 기다린다. 코멘트 `DECISION WAIT: <설계 진행 화면 주소>`, 계획 도구의 질문이 아니면 뒤에 ` — <이유>`(설계 시작 거절, 패킷 기준 불일치) |
| `reconcile` | 라벨 | 재조정 요청이 열려 있다. 해결될 때까지 병합·닫기 보류 |
| `moved` | 라벨 + 상태 closed | gds6 가 그 범위의 프레임을 다른 마일스톤이나 OUT 으로 옮겼다(claunch-zgrbz). 코멘트 `SCOPE MOVED → <새 키\|마일스톤> (<action_id\|reconcile>)` 에 `- milestone:`·`- key:`·`- worker:` 줄이 있고, 닫힘 사유는 `moved → <새 키\|마일스톤> (<id>)` 다. 범위로 세지 않는다(12절 「마일스톤이 바뀐 범위」) |
| `hold` | 라벨 | 그 범위에 대한 사용자 질문이 열려 있다. 코멘트 `HOLD: <묻는 것> (by <세션>)`, 해제는 `HOLD RELEASED: <답 요지>`. 해제될 때까지 병합·닫기·배정 보류 |
| `awaiting-integrate` | 라벨 | 워커가 결과를 publish 하고 `integrate` 를 기다린다(claunch-0d6c2). 워커의 `publish`(scope/<id> 브랜치)가 붙이고, `integrate` 가 결과(merged·failed·held·deferred·반려, `stale` 제외)와 함께 뗀다. 이 라벨이 붙은 범위를 쥔 워커의 런 대기는 milestone 워크플로 `to_parent` 가 stalled 로 알리지 않는다 |
| `ADOPT APPROVED: <SHA...> (by <사람>)` | 코멘트 | 배정 전에 만든 커밋을 결과에 넣는 것을 사용자가 승인했다 |
| `MERGE CANDIDATE FAILED: @ <HEAD> + <워커> ...` | 코멘트 | 병합 후보의 병합 또는 시험이 실패했다. 실패 수에 든다. 같은 `<HEAD> + <워커>` 쌍은 몇 번 남아도 한 번만 센다(claunch-7rmck) |
| `CANDIDATE BASE FAILED: @ <HEAD> = <후보> ...` | 코멘트 | 후보 시험이 통합 HEAD 단독에서도 실패했다(환경·통합 브랜치 원인). 실패 수에 들지 않는다 |
| `CANDIDATE SETUP FAILED: @ <HEAD>: ...` | 코멘트 | 후보 checkout 의 worktree 생성 훅이 실패했다. 실패 수에 들지 않는다 |
| `INTEGRATION BASE FAILED @ <HEAD>: ...` | 에픽 코멘트 | 그 HEAD 에서 시험이 통합 브랜치 단독으로 실패했다. HEAD 마다 한 번. 같은 HEAD 의 다음 integrate 는 대조를 다시 돌리지 않는다 |
| `FAILURE RETRACTED by <누구>: <근거>` | 코멘트 | 센 실패 한 건을 철회했다. 실패 수에서 하나 뺀다(0 아래로 가지 않는다) |
| `SCOPE FAILED: ...` | 코멘트 | 워커가 실패를 보고했다. 실패 수에 든다 |
| `GDS6 UNREACHABLE: ...` | 코멘트 | 계획 도구에 연결할 수 없었다. 실패 수에 들지 않는다 |
| `DEFERRED: ...` | 코멘트 + 상태 deferred | 실패 수가 한도에 닿았다 |
| `MILESTONE MERGED` | 코멘트 | SHA 3개: 설계 기준, 워커 결과, 병합 결과(+ 이전 통합 HEAD) |
| `CONFIRM REQUESTED @ <HEAD>` | 「한 판 확인」 코멘트 | 확인 요청. HEAD 하나에 한 번 남는다(「문제 있음」 뒤 새 HEAD 에서 다시 요청한다). 카드는 마지막 요청을 읽는다 |
| `CONFIRM APPROVED <승인 id>` | 「한 판 확인」 코멘트 | 사람의 승인(8절의 「사람 단계」). `- integration head:`, `- master:`, `- mode:`, `- build:`, `- by:`(서버가 적는다). id 는 두 HEAD 의 쌍 하나에 하나다 |
| `CONFIRM LANDED <승인 id> <master sha>` | 「한 판 확인」 코멘트 | 그 승인으로 병합됐다. 남긴 뒤 chore 를 닫는다 |
| `CONFIRM LAND FAILED <승인 id>: <이유>` | 「한 판 확인」 코멘트 | 그 승인의 병합이 거절됐다. chore 는 열려 있다 |
| `CONFIRM PROBLEM @ <HEAD> -> <새 범위>: <내용>` | 「한 판 확인」 코멘트 | 「문제 있음」. 후속 범위를 만들고 chore 가 그것을 기다린다 |
| `PLANNER CHANGED by <세션>: <키>: '<이전>' -> '<새 값>'` | 에픽 코멘트 | `claunch milestone planner --set` 이 에픽 본문의 planner 블록을 고쳤다 |
| `LANDING MODE: <local\|pr>` | 에픽 코멘트 | 묶음의 반영 모드. `worktree` 가 처음 한 번 남기고, 그 뒤 에픽 값이 바뀌어도 이 묶음은 이 모드다 |
| `ENGINE BUILD passed @ <HEAD>` / `ENGINE BUILD FAILED (<compile\|environment>) @ <HEAD>` | 에픽 코멘트 | 엔진 빌드 결과(8절) |
| `MILESTONE PR: <주소> @ <HEAD>` / `MILESTONE PR CLOSED: <주소>` | 에픽 코멘트 | pr 모드의 PR 과, 병합 없이 닫힌 PR |
| `MILESTONE ON MASTER` | 범위·에픽 코멘트 | master 쪽 커밋. 범위에는 `- master: <sha>`, `- merge: <그 범위의 통합 병합 sha>` (gds6-szil.24.14.8 CONTRACT) |
| `MILESTONE FROZEN: ...` / `MILESTONE FREEZE REFUSED: HTTP <코드> ...` | 에픽 코멘트 | gds6 결과 동결 호출의 결과 |

## 2. `claunch milestone`

모든 명령은 `--spec <이름>` 과 `--json`, 보드가 있는 저장소 안 디렉터리 `--board`(기본은 현재
디렉터리)를 받는다. 종료 코드: 0 성공, 1 거절(에픽 없음, 범위 아님, 준비 안 됨, 후보 실패),
argparse 오류는 2.

| 명령 | 하는 일 |
|---|---|
| `epic` | 외부 참조로 에픽을 찾고 기록된 planner 블록을 돌려준다. 없거나 둘 이상이면 거절한다. 에픽을 만들지 않는다 |
| `state [--concurrency N]` | `next` 와 범위 분류(closed, deferred, decision, reconcile, held, active, ready, blocked)와 `moved`(다른 마일스톤으로 옮겨져 닫힌 범위 — 어느 분류에도, `scopes` 수에도 들지 않는다, 12절), `direct`(요청에서 만든 gds6 프레임 없는 범위, 11절), `digest`(분류·배정의 해시 — 같으면 변화 없음), `parked`(next 가 wait 이고 active·ready·reconcile 이 0 건이며 열린 범위가 decision·held 뿐) |
| `ready` | 고정 조회의 결과 |
| `workers [--session S] [--concurrency N]` | 스케줄러(기본 `CLAUNCH_SESSION`)의 살아 있는 자식 워커를 `idle`(열린 범위 없음)·`active`·`parked`(쥔 범위가 전부 decision·held)로 나누고, Fleet 위임이 카드 없이 더 허용하는 수 `room`(위임이 없으면 null)과 state 의 next·ready 를 함께 낸다(claunch-rlta1) |
| `assign <범위> --to <워커> [--host <호스트>]` | ready 인 범위 하나에 assignee 와 배정 코멘트. 동시 수를 넘으면 거절. `--host` 면 `--to` 는 그 호스트의 sub-lead 이고 코멘트가 `MILESTONE ASSIGNED: <sub-lead> @ <호스트>` 다(10절) |
| `integrate <범위> --worktree <dir> --worker-sha <sha> [--worker-ref <브랜치> [--remote <r>]] --base-sha <sha> [--partial] [--unverified <확인 못 한 것>] [--verify <항목> ...] [--limit N]` | 병합 후보 시험과 병합(3절). 시험 명령은 에픽의 planner `candidate_test`(있으면 우선), 없으면 후보의 `.claunch/pool.yaml` `test` 에서 읽는다. `--partial` 은 기능 미완, `--unverified` 는 검증 환경 제한(9절), `--verify` 는 실행 확인 항목(13절). `--worker-ref` 면 그 브랜치를 fetch 해 끝이 `--worker-sha`(전체 SHA)와 같을 때만 진행한다(10절) |
| `scope-checkout --scope <범위> --sha <sha> [--repo <r>] [--scratch <dir>] [--worker <w>] [--remote <r>]` | 워커의 범위 체크아웃(`scope/<범위>`)을 만든다. git 에 등록된 그 범위의 체크아웃(브랜치 `scope/<범위>` 또는 디렉터리 `scope-<범위>`)이 어디에 있든 재사용해 `switch -C`, 없으면 `worktree.create`(purpose `scope`, 생성 훅·복제 명세 포함)로 `<worktrees_dir>/sc/scope-<범위>` 에 만든다. 생성 기록(`claunch-create.json`)에 소유 세션과 범위를 적는다(claunch-l3pur.1, claunch-t9ska.3). `--scratch` 는 위치를 정하지 않는다: `<scratch>/scope-<범위>` 가 링크이면 따라가지 않고 `notes` 에 적는다. `--worker <w>` 를 주면 범위마다 새로 만들지 않고 워커의 고정 체크아웃 `<worktrees_dir>/sc/w-<w>` 를 쓴다(claunch-xneb1.1). 없으면 이 세션 소유의 같은 범위 체크아웃을 `git worktree move` 로 옮겨 오고, 그것도 없으면 생성 훅으로 만든다(생성은 purpose `scope`, 기록은 `worker`). 있으면 바꾸기 전에 미커밋 변경(ignored 와 생성 때 있던 `??` 파일·링크 제외)이 있으면 종료 코드 6, 앞 범위 HEAD 가 새 시작점·통합 브랜치·어느 원격 추적 ref 에도 없으면 7 로 멈추고 체크아웃을 그대로 둔다. 통과하면 `switch -C` 뒤 추적되지 않는 파일을 지운다(`clean -fd` 와 같고 `-x` 는 없다: ignored 빌드 산출물은 남는다. 지우기는 `worktree_remove.delete_entries` 로 하며 링크는 링크 자체만 지우고 따라가지 않는다) |
| `scope-prune [--repo <r>] [--remote <r>] [--dry-run] [--worker <w>]` | 이 세션 소유이고 범위가 닫혔으며 HEAD 가 통합 브랜치에 든 범위 체크아웃(git 에 등록된 브랜치 `scope/<범위>` 또는 디렉터리 `scope-<범위>`, 위치 무관)을 `worktree_remove.remove`(claunch-t9ska.4)로 지운다. 소유는 생성 기록, 없으면 종전의 `claunch-scope-owner.json` 으로 판정한다. 미커밋 변경, 다른 세션 소유, 판정 불가는 `kept` 에 이유와 함께 남긴다. 안의 링크는 링크 자체만 지우고 따라가지 않으며, 지운 범위의 `$CLAUNCH_SCRATCH/scope-<범위>` 가 링크이면 그 링크만 지운다(`unlinked`). 잡힌 파일은 한 번 다시 시도한다. 등록은 지워졌는데 파일이 남으면 `partial`(남은 경로 `left`)이다. 종료 코드는 이 절 머리의 0·1·2 와 별도로 0(남은 것 없음)·4(`kept`)·5(`partial`)(claunch-l3pur.1). 워커의 고정 체크아웃(purpose `worker`)은 지우지 않고, 범위가 닫히고 병합됐으면 기록의 범위만 비운다(`fixed`, 종료 코드에 영향 없음). `--worker`(기본 `$CLAUNCH_SESSION`, `''` 이면 끔)의 고정 체크아웃이 아직 없으면 지울 범위 체크아웃 가운데 가장 늦은 하나를 `git worktree move` 로 그 자리에 옮기고(`adopted`) 나머지만 지운다. 옮기기가 실패하면 그 호출에서는 아무것도 지우지 않고 모두 `kept` 에 남긴다(claunch-xneb1.1) |
| `publish --workdir <dir> --branch <브랜치> [--sha <sha>] [--remote <r>] [--integration]` | 커밋 하나를 원격 브랜치에 올리고 `git ls-remote` 로 확인한다(10절). master·`main`·base_branch 는 거절, 통합 브랜치는 `--integration` 일 때만(fast-forward). `scope/<id>` 브랜치를 올리면 그 범위에 `awaiting-integrate` 라벨을 붙인다(라벨 쓰기 실패는 경고만) |
| `awaiting-integrate --spec <이름>` | 일회성: `SCOPE REPORT` 가 마지막 배정·후보 실패보다 최신인(candidate) 범위 모두에 `awaiting-integrate` 라벨을 붙인다. 이미 떠 있는 런의 범위에 쓴다 |
| `verify list\|record\|waive` | 병합된 범위의 확인 항목(13절). `record --result failed` 는 후속 직접 범위를 만들고 한도에 들지 않는 `play` 실패를 남긴다. `waive` 는 사람의 것이고 permissions 표가 에이전트를 거절하면 exit 9 |
| `verify target\|checkout\|run\|judge\|next` | verifier 와 스케줄러가 쓰는 실행 확인 단계(13절 「verifier」). `judge` 는 결과 JSON 을 열린 항목과 정확 일치로 판정하고 `--record` 면 기록한다. `next` 는 스케줄러의 갈래(confirm·dispatch·ask) |
| `fail <범위> --kind worker\|candidate\|unreachable --detail ...` / `fail <범위> --retract --why <근거> [--by <누구>]` | 실패 하나 기록, 한도면 미룸. `--retract` 는 잘못 센 실패 한 건 철회(3절 5b) |
| `decision <범위> --url <주소> [--reason ...]` / `--clear` | 결정 대기 표시와 해제. 해제가 라벨을 바꾸면 데몬을 거쳐 스케줄러를 깨운다(깨운 세션이 없으면 `warning:` 한 줄) |
| `hold <범위> --reason <묻는 것>` / `--release [--reason <답 요지>]` | 사용자 질문 동안의 보류와 해제(6절). 해제가 라벨을 바꾸면 데몬을 거쳐 스케줄러를 깨운다(스케줄러 자신이 부르면 건너뛴다, 깨운 세션이 없으면 `warning:` 한 줄) |
| `adopt <범위> --commits <SHA...> --by <사람>` | 배정 전 커밋 채택의 사용자 승인 기록(6절) |
| `outside <범위> --paths <파일...> --reason <이유> [--excluded <glob>]` | 허용 파일 밖 수정의 판정과 기록(9절). `recorded` 면 `OUTSIDE ALLOWLIST` 코멘트를 남기고 exit 0(알 수 없는 것은 출력의 `warnings`), `excluded`·`overlap` 이면 아무것도 쓰지 않고 exit 1 |
| `outside <범위> --check` | design 뒤 반대 방향 확인(9절). 이 범위의 허용 파일이 다른 진행 중 범위의 `OUTSIDE ALLOWLIST` 경로와 겹치면 `overlap`, 설계 전이면 `undesigned`(둘 다 exit 1), 아니면 `clear`(exit 0). 아무것도 쓰지 않는다 |
| `confirm [--head <sha>]` | 모든 범위가 닫혔을 때만 「한 판 확인」 요청. 요청 코멘트에 `- build:` 줄(통과 또는 build not run)과 `- play:` 줄(확인 항목, 아래)을 싣는다. 에픽에 build_command 가 있으면 같은 HEAD 의 빌드가 통과해야 한다. 열린 확인 항목은 경고만 하고 요청을 막지 않는다(사용자 결정 th-636741 [27], claunch-hj97k.2) |
| `worktree --dir <dir>` | 마일스톤 저장소(보드가 있는 workspace 의 저장소)에서 통합 브랜치 워크트리를 만들거나 재사용. 묶음의 `LANDING MODE` 를 처음 한 번 남긴다. 새 통합 브랜치는 그 모드의 기준 master 에서 자른다(pr 이면 fetch 뒤 원격 기준 브랜치) |
| `planner [--set KEY=VALUE ...] [--by <세션>]` | 에픽의 planner 값을 보인다. `--set` 은 `candidate_test`·`command`·`server`·`base_branch`·`integration_branch`·`landing`·`build_command`·`remote`·`excluded_globs`·`shared_globs` 를 고치고 `PLANNER CHANGED` 코멘트를 남긴다. `landing` 은 `local`·`pr` 만 받는다. `--add excluded_globs|shared_globs=<glob>` 은 목록에 덧붙인다, `--why` 는 근거, `--discretion` 은 스케줄러 재량 표시(`--why` 필요). `--by` 기본값은 `CLAUNCH_SESSION` 이고 비면 거절한다 |
| `build --worktree <dir>` | 엔진 빌드(8절). 에픽에 build_command 가 없으면 돌지 않는다(not-run). 실패면 exit 1 |
| `land --worktree <dir> [--new-pr]` | master 반영(8절). 지금 HEAD 에 묶인 사람의 승인(`CONFIRM APPROVED`)이 있어야 돈다. chore 를 닫는 것만으로는 돌지 않는다. exit 0 은 landed·pr-open |
| `freeze [--by <세션>]` | `MILESTONE ON MASTER` 뒤 gds6 에 결과 동결 요청 |
| `base [--no-fetch]` | 묶음의 반영 모드가 읽는 기준 master(local: 로컬 `refs/heads/<base>`, pr: fetch 뒤 `refs/remotes/<remote>/<base>`) |
| `request open\|list\|confirm\|poll\|end` | 사용자 추가 요청의 기록과 판정(11절). `open` 은 키마다 한 번, `confirm --verdict in --paths <파일...>` 은 gds6 프레임 없는 직접 범위(`scope:direct`)를 만들고 「한 판 확인」이 그것을 기다리게 한다, `--verdict out` 은 알림만. `poll` 은 답 없는 요청을 기한에 expired 로 끝낸다. `end --how cancelled\|withdrawn --reason` |
| `gds6 <op> [--frame --branch --root \| --remote --sha --stage --run --timeout --poll]` | 범위 워크플로의 gds6 호출(planner 계약 v2, 다른 호스트는 v3 의 `--remote --sha` — 10절). op 는 `scan`·`design`·`wait`·`status`·`packet`. 연결은 에픽 planner 블록의 `server`·`workspace`·`milestone`. 종료 코드는 5절 「gds6 호출의 종료 코드」다(이 표의 0/1/2 와 다르다) |
| `unlock abandon\|move-after\|defer\|revert\|actions\|candidates` | 막힌 범위 해소(12절). gds6 스케줄러 API 를 부른다. 쓰기는 dry_run 을 먼저 보내 재량을 판정하고, 재량 밖이면 아무것도 쓰지 않고 exit 3 이다. 종료 코드는 12절이다 |
| `reconcile [--dry-run]` | 보드를 gds6 의 마일스톤 배치(`GET /api/milestones`)에 맞춘다(12절 「reconcile」). unlock 을 거치지 않은 이동(recalc apply, 사람의 PUT)도 맞춘다. exit 0 맞췄다, 1 보드 쓰기 실패(`errors`), 2 gds6 연결 불가, 64 사용 오류 |

### 한 번만 다른 시험 명령 — 보드의 에픽을 고친다

경계(claunch-dwwyx): spec 은 보드에 기록되는 일감 정의만 담고, Fleet 은 보드의 에픽 1개를
가리켜 실행 자원만 정한다. 그래서 병합 후보 시험 명령을 Fleet 실행 폼이나 `integrate --test`
로 이번 한 번만 바꾸는 경로는 없다. 시험 명령은 에픽의 planner 블록 한 곳에 있다.

```
claunch milestone planner --spec shelter-M1 --set candidate_test='uv run pytest tests/smoke'
```

- 에픽 본문 `## 계획 도구 연결` 절의 yaml 블록이 새 값으로 다시 쓰이고, 에픽에
  `PLANNER CHANGED by <세션>: candidate_test: '<이전>' -> '<새 값>'` 코멘트가 남는다. 누가 언제
  무엇을 바꿨는지는 그 코멘트로 확인한다.
- 다음 `integrate` 부터 새 명령을 쓴다. 이미 돌고 있는 스케줄러도 integrate 마다 planner 를 다시
  읽으므로 재시작이 필요 없다.
- 원래 명령으로 되돌릴 때도 같은 명령으로 고친다. 코멘트가 하나 더 남는다.
- 대시보드에서는 Fleet 페이지의 「에픽 관리」(`docs/fleet.md` 7c절)가 같은 함수
  (`milestone.set_planner`, `POST /api/fleet/epics/<명세>/planner`)로 고친다. 코멘트의 `by` 는
  요청한 사람(`actors.label`)이다. 같은 자리에서 에픽을 닫을 수도 있다.
- 같은 명세를 다시 import 하면 기록된 planner 와 명세의 planner 가 달라 import 가 거절한다.
  보드에서 고친 값을 유지하려면 명세 파일의 planner 블록도 같은 값으로 고친다.

결정 질문에 답하는 명령은 없다. 답은 사람이 계획 도구의 설계 진행 화면에서 한다. `hold`·`adopt`
는 스케줄러가 사용자에게 물은 것과 사용자가 승인한 것을 보드에 적을 뿐 무엇에도 답하지 않는다.

범위의 구현 책임과 리소스 요청은 그 범위의 워커가 진다(claunch-2h20a). 사용자에게 보고·문의하는 것은
스케줄러다(claunch-gejaa, 사용자 결정 th-c3e992 m-947b97b2): 워커는 사용자에게 직접 스레드로 묻지 않고,
milestone-worker-v2 가 조정자로 지정한 스케줄러에게 메시 줄로 보낸다. 범위 안 사람 몫(패킷의 human_steps,
미확보 리소스 present=0, 범위 안 구현 결정)과 배정 뒤의 기존 커밋 채택은 `USER ASK <범위> — <요지>`(`필요:`·
`답하는 곳:`·`권장:`·`선택지:` 줄과 함께), gds6 결정 대기는 `결정 대기 <범위> <주소> — <질문 요지>` 다.
스케줄러는 `hold`(자기 이름으로)를 건 뒤 모은 질문을 자기 스레드에 카드로 올리고, 답이 오면 DECISION 을
쓰고 워커에게 `USER ANSWER <범위> <스레드 id>/<답 메시지 id> — <답 요지>` 를 보낸다. 채택이 승인되면 그 전에
`adopt` 로 기록한다. 워커가 답을 반영하고 `답 반영 <범위> <스레드 id> — <요지>` 를 보내면 스케줄러가
`--release` 하고 같은 스레드에 한 줄을 남긴다. hold 인 범위는 자리를 차지하지 않고 재배정되지 않으며,
워커는 parked 라 새 범위를 받지 않는다. 메시 줄 형식의 정본은 milestone-worker-v2 머리 주석이다.

예외는 둘이다. 사용자가 워커에게 직접 물었으면 워커가 그 자리에서 답하고, 결정이 나왔으면 워커가 DECISION 을
쓴 뒤 스케줄러에게 `답 반영 <범위> <스레드 id> — 사용자 직접: <요지>` 를 보낸다(터미널에서 물었으면 스레드 id
자리에 `terminal` 을 적고, 기록하려고 스레드를 열지 않는다). gds6 `decision answer`
(설계 결정 카드에 답을 옮기는 명령)는 사람만 실행한다(권한 표가 agent 를 거절한다) — 스케줄러는 카드와
shell_suggest 제안을 준비하고 사용자가 수락한다. 스케줄러에 닿지 않을 때만(메시 전송 실패, 다른 호스트의
sub-lead 도 답하지 않는다) 워커가 같은 내용을 스레드에 직접 올리고, 닿는 대로 같은 줄 끝에 `(thread <th-id>)`
를 붙여 스케줄러에게 보낸다. 스케줄러는 그 질문을 다시 올리지 않는다.

사용자에게 구하는 승인·결정은 스레드 메시지로 요청한다(claunch-j6itv). 스케줄러는 열린 스레드가 있으면 그
스레드, 없으면 thread_open 으로 연 스레드에 thread_ask(또는 @user 를 붙인 thread_reply)로 올리고, 본문에 결정할
것 한 줄, 답하는 곳(설계 진행 화면 주소, 에디터 경로, 명령), 한 줄 권장안을 적는다(선택지가 있으면 권장안을
첫 번째에 「(권장)」으로 둔다). 해소되면 같은 스레드에 한 줄을 남긴다. 설계 거절 뒤 새 설계·재사용 선택, 허용
파일 밖, 범위 밖 전제, partial 처분 같은 마일스톤 단위 질문도 같은 방식으로 스케줄러가 올린다.

바뀐 것이 없으면 스케줄러는 사용자 스레드에 같은 요약을 다시 올리지 않는다(claunch-08f43). 직전 보고 이후
배정·결정 대기·열린 카드가 하나도 바뀌지 않은 바퀴(사람의 답만 기다리며 재조회 타이머가 도는 경우)에는 새
메시지를 올리지 않고 열린 카드도 그대로 둔다. 변화 여부는 직전 바퀴에서 보고한 digest 와 열린 카드 목록을
비교해 판정한다(digest 는 열린 카드를 담지 않는다). 이 규칙은 상태 보고에만 걸리고 새 결정 요청은 위 규칙대로 계속
스레드로 올라간다.

### 고정 조회

```
br ready --parent <에픽> --unassigned --type task --sort priority --limit 0 --json
```

`--limit 0` 은 모든 행을 받는다는 뜻이다(claunch-thulc). `bd ready` 의 기본 limit 은 100이고, 이 값이
없던 때에는 sz-m1 처럼 ready 후보가 100건을 넘는 마일스톤에서 101번째부터의 범위가 blocked 로 분류되어
배정이 'not ready' 로 거절되었다. 원격 보드(beads.remote)의 호스트가 이 변경 전 코드이면 `limit` 키를
거절하므로 데몬이 키 없이 다시 묻는다. 그 답이 정확히 100건이면 잘렸을 수 있으므로 `truncated` 로 표시되고,
`milestone.state` 는 ready 목록 밖의 후보를 blocked 로 단정하지 않는다. 각 후보를 범위 행으로 다시
판정한다(bd 의 ready 조건: status open, 미배정, type task, `blocks` 의존이 모두 closed). 판정하지
못한 범위는 `unknown` 으로 두고 `assign` 이 거절하지 않는다. state 의 `warnings` 와 CLI 출력에
「호스트 갱신 필요(ready 100건 잘림)」가 실린다.

`milestone.ready_args` 한 곳에 있다. `--recursive`·`--epic` 을 쓰지 않는다. br 의 `--parent` 는
직계 자식만 돌려주지만 bd 1.3.4 의 `--parent` 는 자손 전체를 돌려주고 직계만 고르는 플래그가
없다. 그래서 `milestone.ready` 가 조회 결과를 에픽의 직계 자식(`children`, parent-child
dependents)으로 거른다 — 워커가 범위 아래에 만든 손자 일감은 어느 바이너리에서도 배정되지
않는다(`test_the_fixed_query_returns_no_grandchild_on_a_real_board` 가 실제 bd 보드에서 잰다 —
같은 보드에서 조회 원문에는 손자가 있다). `--type task` 라서
「한 판 확인」(chore)도 나오지 않는다.

조회는 ready 집합만 정한다. 그 순서는 `milestone.state` 가 매긴다 — priority 오름차순, 같으면
생성 순(`created_at`), 그래도 같으면 id 순. priority 가 정수가 아니면(없음·문자열) 모든 정수
뒤로 가고 `created_at` 이 없는 행은 있는 행 뒤로 간다. 조회의 정렬이 바뀌어도 배정 순서는
바뀌지 않는다(`test_state_ranks_by_priority_whatever_the_querys_order`,
`test_state_breaks_an_even_priority_by_created_order`).

### state 의 next

| next | 조건 |
|---|---|
| `assign` | ready 범위가 있고 진행 중(assignee 있음, 결정 대기·미룸 제외) 범위 수가 동시 수보다 작다 |
| `wait` | 닫히지 않은 범위가 남았다 — ready 가 0 이어도 미룸·결정 대기·막힘·진행 중이 남으면 여기다 |
| `confirm` | 모든 범위가 닫혔고 「한 판 확인」이 열려 있다 |
| `done` | 모든 범위와 「한 판 확인」이 닫혔다 |

결정 대기와 미룸 범위는 동시 수에 들지 않는다. 그래서 결정 대기 범위가 남아 있는 동안에도
다른 범위가 배정·진행된다. `hold` 인 범위는 ready 에 들지 않는다 — 배정 전이면 `blocked`, 배정
뒤면 `active` 에 남고 둘 다 `held` 에도 나온다.

### 서기 확인 기록이 배정을 막는다 (claunch-bf53p)

gds6 서기(clerk)는 범위 하나를 설계안에 비추어 확인하고 결과를 gds6 DB 에 남긴다
(gds6-o6zf.4, CONTRACT clerk-check-results v2). 스케줄러는 **그 기록만 읽는다** — 서기 세션에
메시지·호출·깨우기를 하지 않고, gds6 DB 파일도 열지 않는다. 읽기는 `planner_http.ENDPOINTS`
에 더한 GET 세 경로다: `/api/clerk/check-results?milestone=<id>`(기록),
`/api/clerk/session?milestone=<id>`(세대와 지금 상태), `/api/clerk/pending?milestone=<id>`(대기열,
아래 사유 표). 30초 TTL 로 재사용한다.

`claunch milestone state` 가 ready 범위를 아래 종류로 나누어 `clerk_wait` 으로 옮긴다.
옮겨진 범위는 `ready` 에 없으므로 `next` 가 `wait` 이 되고, `claunch milestone assign` 은 같은
판정으로 거절한다.

| 종류 | 기록의 모양 | Fleet 카드 문구 | 무엇이 푸는가 |
|---|---|---|---|
| `open_flags_now` | state `pass` 인데 `open_flags_now > 0` | 「서기 재확인 대기 — 열린 짚기 N건(기록 시점 M건)」 | 서기가 다시 확인해 새 기록을 남길 때. 기다림만으로는 안 풀린다 |
| `never_checked` | `check_pending` + `checked_at` null | 「서기 검사 전 — 아직 한 번도 확인하지 않았다」 | 서기의 첫 확인 기록 |
| `held` | `pass_held` + `held_lines` | 「서기 검사 보류 — 보류 줄: …」, 해제 주체는 사람 | 그 범위를 다시 설계하거나 gds6 에서 기존 설계를 일괄 판정하면 풀린다(사람의 선택). 기다림이나 서기의 재확인만으로는 안 풀린다(claunch-9xahu). 이슈가 닫힌 범위의 보류는 패널에서 「이미 착지됨」으로 보이고 막힌 이유에 들지 않는다(표시만 — `state()` 판정은 그대로) |
| `rejected` | state `open_flags`(`fail_lines`) | 「서기 확인 거절 — 실패 줄: …」 | 실패 줄을 고친 뒤 서기가 다시 기록 |
| `stale` | 기록의 `plan_revision` 또는 `design_ref` 가 현재 값과 다름 | 「확인 낡음 — 기록 판 rN/현재 rM · 설계 …/…」 | 현재 판·설계로 서기가 다시 기록 |
| `no_record` | 답은 `ok` 인데 `scopes[]` 에 이 프레임의 줄이 없다 | 「서기 기록 없음 — 서버가 이 범위의 줄을 내지 않았다」 | 서기가 이 범위를 확인해 새 기록을 남길 때(gds6 가 이 범위를 모르면 사람이 확인) |
| `pass` | 그 밖 | 「서기 통과 (판 rN)」. 행에 `pass_markers`(설계 잡이 적용되기 전 통과한 줄, gds6-0qw1.9.1)가 있으면 「설계 전 통과 (판 rN) — <reason>」 | 막지 않는다 |

`no_record` 는 프레임에서 온 범위(`external_ref` 가 `spec:<마일스톤>:<프레임>`)에만 선다 —
요청으로 만든 프레임 없는 범위는 게이트 밖이다. 없는 기록은 통과가 아니다.

기다림마다 카드가 **해제 주체**를 적는다: `서기 g<n>, 상태 active|held|stopped|absent|unknown` 과
그 상태에서 사람이 할 일. `unknown` 은 행(세대)은 있는데 라이브 상태를 읽지 못한 경우다
(그 서버에 claunch 연결이 없거나 세션 조회가 실패) — 카드는 「상태 알 수 없음 · 서버: <문구>」로
적고 「다음 세대를 시작하라」고 하지 않는다. 열린 짚기가 24시간 넘게 재확인 없이 남거나, 서기가
stopped·absent·unknown 이라 스스로 다시 기록할 수 없으면 막힌 이유의 차례가 사람으로 바뀐다(`stale_wait`, READER RULES
addendum 3).

기다리는 범위마다 **사유**도 단다(claunch-rlta1, D2 s6451 m-3646f70f). 기록과 함께 세 번째 GET
`/api/clerk/pending?milestone=<id>`(서기 대기열)를 읽어 프레임이 어디 있는지 본다. 종류(위 표)와
사유는 별개의 축이다.

| 사유 | 대기열에서의 자리 | 무엇이 푸는가 |
|---|---|---|
| `server_blocked` (서버 막힘) | `blocked[]` 의 `{frame_id, error}` | 서버가 그 범위를 검사하지 못한다 — 사람이 `error` 를 본다 |
| `clerk_pending` (서기 대기) | `harvest[]` 또는 `recheck[]` (프레임 id 문자열) | 서기의 다음 기록 |
| `design_stopped` (설계 단계에서 멈춤) | 어디에도 없고 기록이 통과가 아님 | 그 범위의 설계가 움직여야 서기가 기록할 것이 생긴다 |
| `unknown` (사유 모름) | 대기열을 읽지 못함 | 추정하지 않는다 |

`state` 의 `clerk` 가 `reasons`(범위별), `reason_counts`, `errors`(서버 오류), `queue_state` 를
싣는다. 스케줄러는 dispatch 의 summary 에 사유별 수를 적고 clerk_wait 를 서기 세션의 문제로
단정하지 않는다. Fleet 의 막힌 이유 한 줄과 사전 점검 `scopes` 도 같은 수를 보인다(docs/fleet.md
4a·4f절).

서버에 닿지 못하면 그 범위는 기다리지 않는다 — `GDS6 UNREACHABLE` 이고 **범위 실패로 세지
않는다**(그 창 안에서 나간 배정은 범위 코멘트와 Fleet 카드에 「확인 못 한 채 배정됨」으로
남는다). 이 판정은 첫 마일스톤에서는 권고다: 통과는 배정을 앞당기지 않고, 비-통과만 막는다 —
자동 배정은 gds6-o6zf.11 의 합치율 측정 뒤 사용자가 올린다.

### 선행이 뒤 마일스톤에 있는 범위는 배정하지 않는다 (claunch-5lcol)

gds6 의 자동 배치가 선행을 보지 않아, 선행보다 앞 마일스톤에 놓인 범위가 생겼다(sz-m1 의 2ne,
hry). 그 범위는 설계 단계에서 `missing_prerequisite` 로 실패해야 드러났다. 이제
`claunch milestone state` 는 gds6 의 `GET /api/milestones?preds=1`(gds6-0qw1.26)을 한 번 읽어
그 판정을 미리 반영한다. 읽기는 워크스페이스 전체에 한 번이고 30초 TTL 로 재사용한다 — 범위마다
HTTP 를 부르지 않는다.

- 판정은 범위 행의 `order_broken === true` 를 그대로 쓴다. 마일스톤의 앞뒤는 서버가 정한다(배정
  가능 마일스톤 순위와 별칭). claunch 는 마일스톤 순서표를 두지 않는다 — 응답 배열의 순서는
  보장되지 않는다.
- 그런 범위는 `ready` 에서 `blocked` 로 옮기고 `blocked_kinds[<범위>]` 에
  `{kind: prereq_later_milestone, prereqs, text}` 를 싣는다. `prereqs` 는 `preds` 가운데
  `milestone` 이 `null` 도 `OUT` 도 아니고 이 마일스톤과 다른 항목(`frame`, `milestone`,
  `kind: manual|computed`)이다. `claunch milestone assign` 은 같은 문구로 거절한다.
- 응답의 `prereq.state` 가 판정의 근거를 적는다. `ok` 가 아니면 아무것도 옮기지 않는다:

| `prereq.state` | 뜻 | 동작 |
|---|---|---|
| `ok` | `order_broken` 을 읽었다 | `true` 인 ready 범위를 `blocked` 로 옮긴다 |
| `unknown` | 응답에 `order_broken` 이 없다(gds6-0qw1.26 미착지) | 옮기지 않는다. 「계산 선행 모름」 |
| `ledger_error` | gds6 가 원장을 읽지 못해 계산 선행이 빠진 판정이다 | 옮기지 않는다. 이유를 `prereq.ledger_error` 에 남긴다 |
| `unreachable` · `auth` · `refused` | 읽기 실패 | 옮기지 않는다(지금처럼 동작한다) |
| `unset` | 에픽에 gds6 planner 가 없다 | 읽지 않는다 |

옮긴 범위를 푸는 것은 사람의 결정이다: gds6 배치를 고치거나 `unlock` 으로 범위나 선행을 옮긴다.
이미 배정된 범위는 옮기지 않는다(`active` 에 남는다). `blocked_kinds` 가 생기면 `digest` 가 바뀐다.
배정을 정하지 않는 판독(Fleet 패널, 마일스톤 큐의 열림·완료 확인)은 `state(prereq=PREREQ_NOT_READ)` 로
이 읽기를 건너뛴다 — 시간 제한이 30초인 한 번의 읽기를 패널이 그리는 주기마다 부르지 않기 위해서다.
`claunch milestone state` 의 사람용 출력은 옮긴 범위마다 `<범위>: <사유>` 줄을 붙인다.

## 3. 병합 (`integrate`)

1. 범위의 기능이 일부만 끝났거나(`--partial`) `reconcile`·`decision-wait`·`hold` 라벨이 있으면
   아무것도 쓰지 않고 `held` 로 끝난다. 검증 환경 제한(`--unverified`)은 여기에 들지 않는다.
2. 스케줄러의 워크트리가 통합 브랜치에 있고 추적 파일 변경이 없는지 확인한다.
2a. 워커 자신의 커밋(`<통합 HEAD>..<워커 결과>`) 가운데 작성 시각(author date)이 그 범위의
   마지막 `MILESTONE ASSIGNED` 코멘트 시각보다 60초(`ASSIGN_SLACK`) 넘게 앞선 것이 있고
   `ADOPT APPROVED` 가 그 커밋을 덮지 않으면, 아무것도 쓰지 않고 `held` 로 끝난다(`older` 에
   그 SHA 들). 배정 코멘트에 시각이 없으면 이 검사는 서지 않는다.
3. 통합 HEAD 에서 임시 detached 워크트리(`$CLAUNCH_SCRATCH` 아래)를 만들고
   워커 결과를 `--no-ff` 로 병합한다. 이 병합 커밋이 병합 후보다. 임시 워크트리는 `claunch worktree`
   와 같은 경로로 만든다 — 저장소에 생성 훅(`.claunch/worktree.yaml` 의 `create:`)이 있으면 그 훅이
   만들어 git 이 추적하지 않는 빌드 소스(예: gitignore 된 플러그인)도 들어온다(claunch-7rmck). 훅
   계약에는 detach 가 없으므로 HEAD 의 전체 SHA 를 기존 브랜치로 넘긴다(`CLAUNCH_WT_BRANCH=<SHA>`,
   `CLAUNCH_WT_NEW_BRANCH=0` — `git worktree add <경로> <SHA>` 가 detached 로 선다). 훅이
   실패하면 `failed`(stage `setup`)이고 범위에 `CANDIDATE SETUP FAILED` 를 남기되 실패 수에 넣지
   않는다. 스케줄러의 통합 워크트리(`worktree`, 엔진 빌드가 도는 곳)도 같은 훅으로 만든다.
   통합 워크트리는 훅이 블록 복제(`cow: true`)이고 `--dir` 가 저장소와 다른 볼륨이면(claunch-f0rjn)
   저장소의 claunch worktree 디렉터리 아래 `integration-<브랜치>` 로 만들어 출력의 `worktree`·
   `moved_from` 에 적는다.
3b. 임시 후보·base·착지 워크트리는 `worktree.create`(purpose `temp`)로 `<worktrees_dir>/t/` 아래에
   짧은 이름(`c-<6hex>`·`b-<6hex>`·`l-<6hex>`)으로 만든다(claunch-t9ska.3). 저장소와 같은 볼륨이라
   블록 복제가 되고, 위치를 옮기는 것은 모든 체크아웃과 같이 `CLAUNCH_WORKTREE_DIR` 하나다(I15).
   종전의 설정 `daemon.milestone_checkout_dir` 와 Windows 기본값 `C:/cm`(claunch-5psuz)은 없어졌다.
   출력 `checkout{root, path, path_len}` 의 `path_len` 은 참고값이다(시험 명령이 그 아래에 만드는
   경로 길이는 여기서 알 수 없다). 생성 기록(`claunch-create.json`)에 pid·호스트·시작 시각을 적고,
   만든 쪽이 끝날 때 `worktree_remove.remove` 로 지운다. 만들기 전에는 `worktree_remove.reap_temp` 가
   이 호스트에서 프로세스가 끝났다고 확인되고 10분보다 오래된 temp 체크아웃을 지운다
   (`checkout.cleaned`). 종전 위치(`C:/cm`)에 남은 체크아웃은 옆의 `<이름>.owner.json` 을 소유 기록으로
   읽어 같은 규칙으로 지운다. 다른 호스트이거나 프로세스 생존을 판단할 수 없거나 지우기에 실패하면 남긴다.
   복사로 들어온 `??` 파일(원본의 작업 중 파일)은 만든 직후 지운다: 복제 명세가 선언한 `junctions`·
   `plain_copy` 경로와 링크 아래는 남기고, 링크는 따라가지 않는다(`git clean` 을 쓰지 않는다).
4. 후보에서 시험 명령을 실행한다. 명령은 먼저 에픽 planner 블록의 `candidate_test` 키(있으면
   그 값이 우선하는 한 번만 다른 명령)이고, 비어 있으면 후보 체크아웃의 `.claunch/pool.yaml`
   `test` 블록(`docs/test-worker-pool.md` 11.3a, 단계마다 `windows`·`linux`·`macos`·`default`)에서
   integrate 를 돌리는 머신의 플랫폼 명령을 골라 차례로 실행하고 첫 실패에서 멈춘다. 둘 다 없거나
   `test` 블록이 형식 오류이면 거절하고(범위 실패로 세지 않는다), 이 플랫폼의 명령도 `default`도 없어
   모든 단계가 건너뛰어져도 거절한다 — 아무것도 돌리지 않은 후보는 병합되지 않는다.
5. 병합 충돌이나 시험 실패: 범위에 `MERGE CANDIDATE FAILED` 코멘트를 남기고 `failed`.
   통합 브랜치 ref 와 범위 상태(open, assignee)는 그대로다. 실패 수가 한도에 닿으면 미룬다.
   같은 후보(`<HEAD> + <워커>`)의 재실행 실패는 코멘트만 남고 세지 않으며(`repeat: true`) 미루지도
   않는다.
5a. 시험 실패면 먼저 같은 시험을 같은 방식·같은 timeout 으로 통합 HEAD 단독(범위 없음)에서 한 번
   더 돌린다(base 대조, claunch-7rmck). 출력의 `base` 가 `{result, command, exit, seconds}` 다.
   base 도 실패하면 stage `test-base` 로 답하고 범위에는 `CANDIDATE BASE FAILED`(세지 않음),
   에픽에는 HEAD 마다 한 번 `INTEGRATION BASE FAILED @ <HEAD>` 를 남긴다. 그 코멘트가 있는 HEAD
   에서는 대조를 다시 돌리지 않는다(`base.cached: true`) — HEAD 가 바뀌면 다시 잰다. base 가 통과하면
   지금처럼 범위 실패이고 코멘트에 `(base 대조: pass)` 가 붙는다. 어느 쪽이든 출력의 `command`·`exit`·`tail` 은
   후보 쪽 값이다(test-base 에서도, claunch-5psuz). base 를 돌릴 수 없으면(HEAD 에
   이 플랫폼 시험이 없다 등) `unknown` 으로 적고 범위 실패로 센다.
5b. 잘못 센 실패는 `claunch milestone fail <범위> --retract --why <근거> --by <누구>` 로 한 건
   철회한다(`FAILURE RETRACTED`). 셀 것이 없으면 거절하고, 미뤄진 범위는 그대로 둔다(`br undefer`).
6. 통과: 시험 중 통합 HEAD 가 움직였으면 `stale`(아무것도 쓰지 않음, 다시 부른다). 아니면
   통합 브랜치를 후보로 fast-forward 하고, 범위의 assignee 를 비운 뒤 닫고(`merged into <브랜치> at
   <후보>`), SHA 3개와 `- worker: <이전 assignee>` 를 담은 `MILESTONE MERGED` 코멘트를 남긴다
   (claunch-bcbtp: bd 는 assignee 가 아닌 actor 의 close 를 거절하고, `--force` 는 결정 8 로 쓰지 않는다).
   assignee 비우기나 닫기를 보드가 거절하면 통합 브랜치를 옮기기 전 HEAD 로 되돌리고 assignee 를
   복원한 뒤 `failed`(stage `board-close`, `merge`·`error`·`reverted`, 세지 않음)로 답한다. 닫기 뒤
   MERGED 코멘트만 실패하면 stage `board-comment` 다.
5c. claim 된 범위(claunch-5vnz8): status 가 `in_progress` 이고 assignee 가 있으면 시험·병합 전에
   `held`(stage `claimed`, `holder`, 세지 않음)로 답한다. bd 는 holder 가 아닌 actor 가 claim 된
   이슈의 assignee 를 바꾸지 못하게 하고(`--force` 는 결정 8 로 쓰지 않는다), 아래 6 의 닫기는
   assignee 를 먼저 비운다. 워커는 보고 전에 자기 claim 을 푼다(`claunch beads update <범위> --status
   open`, milestone-worker-v2 report). assignee 는 그대로 둔다: 배정된 채로 `SCOPE REPORT` 가 있어야
   `state` 가 그 범위를 `candidate` 로 보고, 비우면 ready 쿼리(`--unassigned`)에 다시 잡힌다. bd 1.3.4
   실측: claim 된 범위의 다른 actor unassign 은 거절되고, holder 가 status 만 open 으로 바꾸면 다른
   actor 의 unassign·close 가 통과한다. assignee 가 비어 있으면 MERGED 의 `- worker:` 는 마지막
   `MILESTONE ASSIGNED` 에서 읽는다. 재호출 복구(6a)도 이 검사 뒤에 있다.
5d. 열린 하위 일감(claunch-po8mi): 5c 를 통과한 범위 아래에 워커가 `--parent <범위>` 로 만든
   하위 일감 가운데 닫히지 않은 것이 있으면 시험·병합 전에 `held`(stage `subissues`, `subissues`
   = id·상태·제목, `commands` = `claunch beads close <id> …`, 세지 않음)로 답한다. 목록은 integrate 가
   범위 코멘트를 읽는 `show` 한 번의 dependents(parent-child)에서 읽으므로 보드 호출이 늘지 않는다.
   워커는 끝낸 하위 일감을 닫고, 남긴 일은 하위 일감을 닫은 뒤 partial 로 보고해 스케줄러의 후속
   범위로 넘긴다(사용자 결정 th-acf77d m-6b4287c1: 범위 추가는 스케줄러, 하위 일감은 워커). 재호출
   복구(6a)도 이 검사 뒤에 있다.
6a. 재호출 복구: 통합 HEAD 가 이 범위의 머지(두 번째 부모가 워커 결과 전체 SHA 이고 제목이
   `milestone <이름>: merge <범위> (`)이면 시험을 다시 돌리지 않고 남은 보드 쓰기(닫기, MERGED)만
   하고 `merged`·`recovered: true` 로 답한다. MERGED 의 `(was …)` 는 그 머지의 첫 부모이고, assignee 가
   이미 비었으면 마지막 `MILESTONE ASSIGNED` 의 워커를 적는다. 닫혔는데 MERGED 가 없는 범위도 같다.
7. 임시 워크트리는 결과와 상관없이 지운다.

워커 단독 판정이 통과해도 후보 시험이 실패할 수 있다(통합 브랜치에 다른 범위가 먼저 들어간
경우). `test_a_failing_candidate_leaves_the_ref_and_the_scope` 가 그 경우를 실제 git 저장소로
잰다: 워커 트리와 통합 HEAD 는 각각 시험을 통과하고 둘을 합친 후보만 실패한다.

## 4. 스케줄러 워크플로 `milestone-scheduler-v2`

시작 입력: `spec`(필수), `concurrency`(기본 1), `fail_limit`(기본 3),
`worktree`(기본 `$CLAUNCH_SCRATCH/integration`), `hosts`(기본 빈 값 — 이 세션의 자식 워커만.
`<호스트>=<sub-lead>:<n>` 을 쉼표로 이으면 그 호스트에도 범위를 준다, 10절). 병합 후보 시험 명령은 시작 입력에서 빠졌고
(claunch-dwwyx) integrate 가 에픽의 planner 에서 읽는다.

| 노드 | 하는 일 |
|---|---|
| `locate` | `claunch milestone epic`. 에픽이 없으면 fail 과 thread 알림. gds6 명령 판과 서버 응답을 한 번 확인 |
| `prepare` | `claunch milestone worktree` 로 통합 브랜치 워크트리를 만든다(스케줄러 소유). gds6 가 같은 호스트인지 판정한다(planner.server 가 loopback 일 때만 `same_host`) |
| 첫 scan | `same_host` 면 `scan-local`(v2 `--root`). 아니면 `first-scan` 루프의 사람 게이트 `push-gate`(claunch-cai4o): `push`(권장 — 통합 브랜치만 `publish --integration` 뒤 v3 `--remote --sha` 로 scan, 에픽에 `INTEGRATION PUSH APPROVED @ <remote>/<통합 브랜치> — run <런 id>`) / `base-only`(push 없이 원격 base 끝으로 첫 scan 만) / `wait`(사람이 연결 쪽을 고친 뒤 알리면 한 번 판정: planner.server 가 loopback 이 됐으면 `--root`, 원격 통합 브랜치 끝이 HEAD 와 같으면(사람이 올렸다) 그 SHA 로 v3 scan — 승인 코멘트는 남기지 않는다, 둘 다 아니거나 실패하면 게이트가 다시 열린다. 다른 호스트의 gds6 에 `--root` 를 다시 보내지 않는다, claunch-rlta1). 승인은 같은 런에서만 유효하고 그 런의 이후 통합 브랜치 push(병합 뒤 재실측, hosts publish, build)는 다시 묻지 않는다. base(master) push 는 이 승인에 들지 않는다 |
| `dispatch` | 쌓인 사건 처리(워커 보고 → integrate·fail·decision), 배정, 워커 정리, `state` 의 next 보고. 배정은 `claunch milestone workers` 의 class 로 한다(claunch-rlta1): idle 워커에 assign, idle 이 없고 Fleet 위임에 여유(`room`)가 있으면 워커를 spawn(`workflow: milestone-worker-v2`, `cflow_inputs {issue, spec}`, `issue_pending` 만 — 위임 안이라 카드 없음) 한 뒤 assign. parked 워커(쥔 범위가 전부 decision·held)는 concurrency 자리를 차지하지 않지만 범위를 하나만 도므로 배정 후보가 아니다. spawn 이 카드로 가면(위임 밖) 그 바퀴는 배정하지 않는다. ready 가 비면 idle 워커를 kill 로 정리한다(카드 없음). `milestone workers` 는 범위 워커(milestone-worker-v2 자식)만 센다 — verifier 와 일회성 조사 자식은 이 정리의 대상이 아니다(14절). 범위에 속하지 않는 조사 일감은 group `one-off` 의 멤버로 연다(14절) |
| `wake` | `par race`: 재조회 타이머(600초에서 시작해 state `digest`가 같은 바퀴마다 두 배, 최대 3000초. 열린 범위가 결정 대기·hold 뿐이면(`parked`) 타이머 없음 — `decision --clear`·`hold --release`가 데몬 `POST /api/milestone/wake`로 이 세션을 깨우고, 데몬 재기동 뒤 한 번 저절로 끝난다, claunch-2ybw3.3), `woke`(워커 메시 보고·사용자 지시·`[claunch milestone]` 해제 줄·데몬의 워커 사건 `child-stalled`/`child-restarted`, claunch-tb1ux), 사람·부모의 정지 선택(`criteria: [silent]` — 대시보드 알림을 만들지 않고 런 페이지·터미널 스트립에서 고른다, claunch-9s0qb) |
| `build` | next 가 confirm 이면 먼저 `claunch milestone build`. 실패면 확인을 요청하지 않고 사용자에게 알린 뒤 답(재빌드)을 기다린다 |
| `one-off-drain` | 확인 루프가 confirm 으로 나가기 전에 남은 일회성 조사 자식을 정리한다(14절) |
| `confirm` | `claunch milestone confirm` 과 사용자 알림(승인은 대시보드 Fleet 창의 카드에서만 한다. chore 를 닫는 것은 승인이 아니다) |
| `landing` | `loop`: `land` → landed 가 아니면 `land-wait`(600초 타이머, `land-woke`, 정지 선택의 race) |
| `freeze` | `claunch milestone freeze` 결과를 사용자에게 알린다 |
| `stopped` | 정지 기록. 범위·배정은 그대로. 일회성 조사 자식은 `ONE-OFF DRAINED` 를 남기고 끝낸다(14절) |

사용자의 추가 요청은 dispatch 가 `claunch milestone request open` 으로 에픽에 열고 side 런 `request`
(`milestone-request-v2`, 11절)를 띄운다. dispatch 는 그 런을 기다리지 않고 배정으로 넘어간다.

병합에 성공하면 통합 브랜치를 다시 실측(scan)한다. 결정 질문 보고가 오면 그 범위만 결정 대기로
두고 주소를 사용자에게 알린다. 합의된 규칙 바깥의 판단(설계 거절 뒤의 재사용, 옛 커밋 채택)은
6절대로 사용자에게 올린다.

## 5. 워커 워크플로 `milestone-worker-v2`

`await-scope`(배정 대기) → `scope`(`milestone-scope-v2` 동적 호출) → `report`(결과 보고와 병합
결과 대기, 답을 받은 뒤 `scope-prune` 으로 끝난 범위의 체크아웃 정리)를 범위마다 반복한다. 범위 하나는 `flow_call` 로 연 새 중첩 런(`<scope>~c<n>`)이고,
그 런의 입력은 범위 일감, 패킷, 연결 정보뿐이다.

`milestone-scope-v2`:

| 노드 | 하는 일 |
|---|---|
| `rebase` | 워커의 고정 워크트리(`claunch milestone scope-checkout --worker "$CLAUNCH_SESSION"` 이 열어 준다. `<worktrees_dir>/sc/w-<워커>`, 모든 범위에서 다시 쓴다. claunch-xneb1)에 통합 브랜치 끝에서 작업 브랜치를 새로 만든다. 미커밋 변경(종료 코드 6)이나 원격·통합 브랜치에 없는 앞 범위 커밋(7)이 있으면 고치지 않고 스케줄러에게 `SCOPE CHECKOUT REFUSED` 로 보고한다. 그 SHA 가 설계 기준. 세션 cwd(같은 명세의 워커들이 함께 쓰는 workspace)에서는 브랜치를 바꾸지 않는다(claunch-1yeul) |
| `design` | `G design` → `G wait`(`G` = `claunch milestone gds6 --spec <명세>`). 3(결정 대기)이면 설계 진행 화면 주소를 스케줄러에게 보내고 다시 기다린다. 2(연결 불가)는 스케줄러에게 따로 알린다. 6(열린 옛 실행)이나 409 거절이면 옛 실행을 이어 쓰지 않고 출력 그대로 스케줄러에게 「설계 거절」로 올린 뒤 사용자의 답(새 설계 / 재사용 `<run id>`)을 기다린다. 0 이면 `G status` 의 설계 기준 줄을 읽고, 실측·브랜치·프레임 판이 이번 값과 다르면 같은 식으로 올린다. 그다음 `G packet`. 범위 일감에 `DESIGN <run id> @ <설계 기준 커밋>` 과 설계 기준 줄, 패킷의 「허용 파일: …」 줄 코멘트 하나 |
| `build` | 구현·시험. 결과 커밋은 이 런에서 새로 만든다. 이미 있는 커밋을 넣으려면 스케줄러를 거쳐 사용자 승인을 받는다. 범위 밖 전제를 발견하면 선행 이슈를 만들어 범위를 막고 `blocked` 로 돌아간다. 허용 파일 밖 파일은 고치기 전에 `outside` 로 판정받는다. 기능 미완은 `partial`, 검증 환경 제한은 `unverified` 로 보고한다(9절) |

돌려주는 값: 범위 id, 워커 결과 SHA, 설계 기준 SHA(`base_sha` — 설계 기준 줄의 커밋. rebase 의
SHA 가 아니다), 작업 출발점(`start_sha` — rebase 의 SHA), 설계 id, partial, unverified, 소요 시간(초),
컨텍스트 사용량, 세부 일감 수.

### gds6 호출의 종료 코드 — planner 계약 v2

`claunch milestone gds6` 는 gds6 HTTP 엔드포인트를 직접 부른다(gds6 `notes/planner-contract-v2.md`,
gds6-szil.24.13, claunch-n73rk). 계약 v1 은 `planner.command`(`gds6-worker`)를 실행해 그 종료
코드를 읽었다. 그 명령은 워커 머신의 PATH 에 있어야 했고(gds6-szil.24.5·24.16) 명세에 이
머신의 경로가 남았다. v2 에서는 명령을 설치하지 않는다. 부르는 주소는 계약 표의 scan
(`POST /api/scan`)·milestone(`GET /api/milestones/<m>`)·design(`POST /api/delivery`)·run
(`GET /api/delivery/<run>`)·packet(`GET /api/delivery/<run>/packet`)이고, 결정에 답하는 주소
(`answer`·`approve`·`reject`·`skip`·`next`·`stop`)는 부를 수 없다(`milestone_gds6.CONTRACT`).
닿지 못함은 연결 실패와 `error` 없는 502·504 이고, 그 밖의 2xx 아닌 응답은 거절이다.
run 응답의 판정은 위에서부터 처음 맞는 줄이다: `status == done` → 0(끝), `phase == failed`
또는 `status == stopped` → 1(멈춤, `job.error` 를 보인다), `phase == reviewing` 이고
`questions > 0` → 3(결정 대기), 그 밖 → 진행 중(`wait` 는 다시 읽는다).
design 이 409 를 받으면 몸의 `open_run` 으로 가른다. 있으면 6(열린 옛 실행)이다. 없으면 그
갈래·루트의 실측이 없다는 뜻이라 scan 을 한 번 부르고 다시 요청한다. 다시 409 면 1 이다.
읽기 전용 `claunch milestone gds6 resources --spec <명세> [--json]` 은 리소스 미확보 목록
(`GET /api/resource-needs/unsecured`)을 범위별로 보인다. 카탈로그를 다시 읽는 `POST /api/catalog`
는 실데이터를 쓰므로 부르지 않고(사람 몫), 측정 전이면 그 안내를 내고 0 으로 끝난다. `--json` 은
서버 응답 그대로다. 옛 gds6 은 404 라서 1 이다.
종료 코드와 출력 줄은 참고 구현 `gds6-worker` 와 같다:

| 코드 | 뜻 | `milestone-scope-v2` 의 처리 |
|---|---|---|
| 0 | 성공 | 다음 단계 |
| 1 | 서버가 거절 | 409(같은 프레임에 열린 실행)는 6 과 같이 사용자에게 올린다. 그 밖은 fail |
| 2 | 서버에 닿지 못함 | 스케줄러에 「gds6 연결 불가」(실패 수에 들지 않음), 돌아오면 다시 기다림 |
| 3 | 결정 대기 | 워커가 사용자에게 스레드 메시지로 요청하고, `결정 대기 <범위> <주소> (thread <th-id>)` 를 스케줄러에 보내고 다시 `wait`(같은 결정 대기는 다시 올리지 않는다) |
| 4 | 마일스톤 밖의 프레임 | fail |
| 5 | 기다림 시간 초과 | 다시 `wait` |
| 6 | 열린 옛 실행(같은 프레임에 기준이 다른 실행이 열려 있다, gds6-szil.24.12) | 출력 4줄(옛 실행 id·단계·상태·생성 시각, 옛 실행의 설계 기준 줄, 설계 진행 화면 주소)을 그대로 스케줄러에 올리고 사용자의 답을 기다림. 새 설계·재사용 선택은 마일스톤 단위 질문이라 스케줄러가 스레드에 올린다 |
| 64 | 사용법 | fail |

design·status 는 `설계 기준 — 실측 <scan> · 브랜치 <branch> · 커밋 <sha> · 루트 <root> · 프레임 판
<rev>` 줄을 찍는다. design 이 같은 기준의 열린 실행을 이어 쓰면(0) 「이어 씀 — 같은 기준의 열린
실행 <run id>」 줄이 나온다.

워커 쪽 두 정의에는 선택(choose) 노드가 없고, 동적 호출은 `milestone-scope-v2` 하나뿐이며,
gds6 명령은 design·wait·packet 만 쓴다(`tests/test_milestone_workflows.py`). 결정에 답하는
경로가 없다.

## 6. Fleet 프리셋 `milestone`

```
sched (coordinator, milestone-scheduler-v2)   ← 이슈 없음, 시작 입력 spec = 선언된 입력 epic
├─ w1 (worker, milestone-worker-v2)           ← 시작 이슈 대기(pending)
└─ …                                           (workers, 기본 1, 1–6)
```

- Fleet 에서 정하는 값은 에픽, 워커 수, 프로필이다. 에픽은 선언된 입력 `epic` 으로 고른다.
  후보는 고른 workspace 보드의 열린 마일스톤 에픽이고, 값(명세 이름)은 `as: spec` 으로 루트 런의
  시작 입력 `spec` 이 된다(`docs/fleet.md` 1a·4a절). 오프닝 태스크는 선택 사항이다.
- `candidate_test`·`server`·`workspace`·`base_branch`·`integration_branch` 는 에픽의
  planner 블록에서 읽어 실행 폼에 표시만 한다. 바꾸려면 2절의 `claunch milestone planner --set`
  으로 보드의 에픽을 고친다.
- 마일스톤 명세를 import 하면 그 에픽의 실행 제안이 자동으로 만들어진다(`docs/fleet.md` 7a절).
- 마일스톤 저장소는 에픽이 있는 보드의 workspace 등록 경로다(claunch-2qae0, `milestone.planner_of` 가
  보드의 `repo_dir` 로 `repo` 를 채운다). 실행 폼의 「저장소 (workspace 경로)」 행이 그 값이다. 에픽의
  `planner.workspace` 는 계획 도구(gds6) 쪽 이름이라 이 매칭에 쓰지 않는다(실측: 에픽 `shelter-zero-2-5tq`
  의 `planner.workspace` 는 `shelter-zero`, claunch workspace 는 `shelter-zero-2`). 예전 명세가 기록한
  `planner.repo` 는 읽지 않는다.
- 시작 전 사전 점검: 에픽이 하나 찾아지는가, `planner.server` 가 planner 토큰을 실은 GET 에 JSON 으로
  답하는가(점검 종류 `planner`, 토큰이 없어 relay 로그인 페이지가 오면 시작을 막는다, claunch-571cs),
  병합 후보 시험 명령이 있는가(점검 종류 `candidate-test`). 에픽의 `planner.candidate_test` 가 있으면
  그 명령을 마일스톤 저장소에서 실행할 수 있는지 보고, 비어 있으면 마일스톤 저장소의 통합 브랜치(없으면
  기준 브랜치, `HEAD`)에 있는 `.claunch/pool.yaml` 의 `test` 블록이 어느 플랫폼이든 명령이나
  `default` 를 하나라도 갖는지 본다 — 점검하는 머신과 integrate 를 돌리는 머신의 플랫폼이 다를 수
  있어 플랫폼 선택은 integrate 때 한다. 둘 다 없으면 실패 문장이 저장소 `pool.yaml` 의 `test` 를 먼저,
  에픽 `planner --set candidate_test=...` 를 한 번만 다른 명령으로 안내한다. 이 점검은 경고
  (`severity: warning`)라서 실패해도 시작을 막지 않는다(claunch-2qae0). 다른 점검이 하나라도
  실패하면 시작 버튼이 비활성이고 데몬도 거절한다.
- 루트는 `issue: none` 이라 에픽을 만들지 않는다. 같은 명세 이름으로 다시 실행해도 보드에
  새 이슈가 생기지 않고 스케줄러는 같은 마일스톤 에픽을 찾는다
  (`test_a_fleet_launch_again_with_the_same_spec_name_works_the_same_epic`).
- 워커는 `start_issue: pending` 으로 뜨고, 스케줄러의 배정 메시지로 첫 범위를 받는다.
- 시작한 뒤에는 Fleet 페이지의 현황 탭이 범위별 상태(`milestone.scope_rows`: 대기·진행·결정
  대기·병합 후보·통합됨·실패), 워커별 배정, gds6 설계 run 과 결정 대기 링크를 보여 준다
  (`docs/fleet.md` 4c절). 같은 현황은 스케줄러·워커 세션 화면의 ⚑ fleet 창에도 나오고, 워커 창은
  그 워커에게 배정된 범위를 맨 위에 표시한다(`docs/fleet.md` 4d절).

## 7. 사용자 결정으로 올리는 것과 보류 (claunch-60fzx, quu9f)

첫 실제 마일스톤 실행(gds6-szil.24.2, 2026-11-14)에서 두 결함이 관측됐다.

| 결함 | 관측 | 규칙 |
|---|---|---|
| 합의된 규칙 바깥의 판단 | `design` 이 409(열린 11-10 실행)로 거절되자 스케줄러가 옛 패킷(run.be8ffcc6df5c)을 스스로 재사용했고, 워커는 23.8 의 커밋 셋(ffdd75b, f4f71f2, 079c0fb)을 결과로 채택했다. `SCOPE REPORT`·`MILESTONE MERGED` 는 그 패킷이 서지 않은 통합 끝 0b9bb84 를 설계 기준으로 적었다 | 설계 시작 거절(409, 종료 6)과 패킷 기준 불일치는 결정 대기(`decision --reason`)로 두고 사용자에게 묻는다. 재사용은 사용자가 고를 때만 한다. 결과 커밋은 배정 뒤에 만든 것이어야 하고, 기존 커밋 채택은 사용자 승인(`adopt`)이다. 설계 기준 SHA 는 설계 기준 줄의 커밋만 적는다 |
| 질문이 열린 채로 범위가 끝남 | 질문 23:23, 병합 23:28, 사용자 답 23:31 | 스케줄러는 범위에 대해 사용자에게 묻기 전에 `hold` 를 걸고, 답대로 처리한 뒤 `--release` 한다. `hold` 인 범위는 `integrate` 가 `held` 로 답하고 `state` 가 배정하지 않는다 |

보류와 채택 검사는 `milestone.py` 에 있다. 스케줄러가 hold 를 빠뜨려도 병합은 막히지 않으므로,
워크플로 문구(`milestone-scheduler-v2` 의 dispatch)가 「묻기 전에 hold」를 적는다. 채택 검사는
보드의 배정 시각과 git 의 작성 시각을 견주므로 문구와 무관하게 선다.

## 8. 통합 뒤: 엔진 빌드, master 반영, 결과 동결 (claunch-mrfkg)

사용자 결정: gds6 th-1a6429 m-b98ef0b3(두 반영 방식을 작업 모드로), m-44242d96(엔진 빌드는 빌드 서버
준비 뒤), m-bb79cf94(원장 동기화 대신 계산 방식 — 동기화 단계는 없다). 값의 형식은 gds6-4e7m 의
CONTRACT v1 이 정본이다.

### 값

| planner 키 | 뜻 | 없을 때 |
|---|---|---|
| `landing` | `local` 또는 `pr` | `local`. 다른 단어도 `local` 로 읽는다(Fleet 이 「local (기본값)」으로 보인다) |
| `build_command` | 엔진 빌드 명령. 빌드 서버를 부르는 명령이어야 한다 | 빌드하지 않는다. 확인 요청이 「build not run」을 적는다 |
| `remote` | pr 모드의 원격 | `origin` |
| `deferred_build` | `true`면 `integrate`가 병합할 때마다 그 병합 커밋의 `build_command`를 지연 스윕 command 작업으로 넣는다. 작업 id는 `MILESTONE MERGED` 코멘트의 `- deferred build:` 줄에 적힌다 | `false`. 작업을 넣지 않는다 |
| `hold_merges` | `true`면 통합 브랜치 HEAD의 조상 커밋에 해제되지 않은 실패한 지연 빌드가 있을 때 `integrate`가 새 병합을 거절한다. 그 실패를 고치는 병합은 `--fixes <job>`으로 들어간다. 실패 커밋의 자손이면서 HEAD에 포함된 커밋에서 같은 명령이 통과하면 해제된다. 사람은 `claunch milestone deferred-clear --job <id> --by <user> --why ...`로 해제한다 | `milestone.HOLD_MERGES_DEFAULT`(지금 `true`) |
| `deferred_build_checkout` | 지연 빌드를 돌릴 고정 체크아웃 경로. 작업마다 그 체크아웃을 작업 커밋으로 `git checkout --detach`하고 그 상태로 둔다. 그래서 사람이 쓰는 체크아웃이나 브랜치를 가리키지 말고 지연 빌드 전용 체크아웃을 둔다. 미커밋 변경이 있으면 건드리지 않고 기다린다 | 작업마다 고정 ref의 임시 워크트리를 만든다 |

묶음은 시작한 모드를 끝까지 쓴다: `worktree` 가 에픽에 `LANDING MODE` 를 처음 한 번 남기고,
`milestone.landing_mode` 는 그 코멘트를 에픽 값보다 먼저 읽는다. 새 값은 다음 묶음부터다.

### 기준 master

`milestone.base_master(planner, mode)` 한 함수다. local 은 planner repo 의 `refs/heads/<base_branch>`,
pr 은 `git fetch <remote> <base_branch>` 뒤 `refs/remotes/<remote>/<base_branch>`. gds6 의 시작점
계산·상태 계산도 같은 규칙이다(gds6-4e7m CONTRACT v1).

### 엔진 빌드

- `claunch milestone build` 는 통합 HEAD 에서 build_command 를 한 번 실행한다. 이 머신에서
  엔진을 직접 빌드하지 않는다 — 명령은 빌드 서버(Horde)를 부르는 것이고, 사용자가 서버를 준비할
  때까지 에픽에 명령이 없다(gds6 는 이 키를 쓰지 않는다).
- 실패는 두 종류다: `environment`(출력에 Windows 1455, C3859, C1076, C1060, out of memory 가
  있다 — `milestone.ENVIRONMENT_SHORTAGE`)와 `compile`(그 밖). `environment` 는 범위 실패가 아니라
  실패 수에 들지 않는다. 소스 줄 번호 `Foo.cpp(1455)` 는 1455 로 읽지 않는다.
- 빌드가 실패한 HEAD 로는 `confirm` 이 거절한다. 스케줄러는 메모리를 비우려고 WSL 종료나 데몬
  정지를 제안하거나 실행하지 않는다.

### master 반영 (`land`)

사람의 승인(`CONFIRM APPROVED`, 아래 「사람 단계」)이 있고 그 승인의 HEAD 가 지금 HEAD 와 같을
때만 돈다(local 은 통합 HEAD 와 master HEAD, pr 은 통합 HEAD). 그 밖에는 아무것도 쓰지 않고
`held` 이고, 결과가 까닭을 싣는다:

- `unapproved: true` — 승인 기록 없음. chore 가 승인 없이 닫혔어도 같다.
- `stale: true` — 승인 뒤 HEAD 가 움직였다. `why` 가 「다시 확인해 주세요」를 싣는다.
- 그 밖 — 범위가 열려 있다.

병합이 거절되면(충돌, 기준 브랜치의 미커밋 변경) `failed` 이고 chore 에
`CONFIRM LAND FAILED <승인 id>: <이유>` 를 남긴다. chore 는 열린 채로 있고, 같은 승인으로 다시
부르면 다시 시도한다. landed 가 되면 `CONFIRM LANDED <승인 id> <master>` 를 남기고 chore 를 닫는다.
같은 승인으로 다시 부르면 아무것도 하지 않는다 — 병합은 승인 하나에 한 번 돈다.

**동작 변경(claunch-f92qg).** 이전에는 chore 를 닫는 것이 반영 승인이었다. 이제는 닫힌 chore
라도 승인 기록이 없으면 병합하지 않는다(`held`, `unapproved`). 이미 닫힌 chore 의 묶음은 Fleet
카드가 「승인 기록 없음」으로 보이고, 사람이 그 카드에서 승인하면 반영된다.

| 모드 | 하는 일 | 결과 |
|---|---|---|
| local | 통합 HEAD 를 기준 브랜치에 `--no-ff` 로 병합한다. 임시 워크트리에서 병합한 뒤, 기준 브랜치를 체크아웃한 워크트리가 있으면 그곳을 `--ff-only` 로(미커밋 변경이 있으면 거절), 없으면 비교 후 교체(`update-ref <새> <이전>`)로 옮긴다. push 하지 않는다 | `landed`, `push_pending`(원격 기준 브랜치에 없는 커밋 수, 원격 ref 가 없으면 null). 에픽 코멘트에 `- push pending: n commits` |
| pr | 첫 호출: 통합 브랜치를 명시 refspec 으로 push 하고 `gh pr create`. 다음 호출: `gh pr view` 로 병합을 감지한다 | `pr-open` / `landed`(master 는 PR 의 병합 커밋 — squash 면 squash 커밋) / `pr-closed`(병합 없이 닫힘, 한 번만 기록. 버리는 것은 사람의 일이고 `--new-pr` 이 새 PR 을 연다) |

pr 모드에서 병합을 감지하면 로컬 기준 브랜치가 원격의 조상일 때만 원격 끝으로 fast-forward
한다. 아니면 옮기지 않고 그 사실을 에픽 코멘트에 적는다.

### 사람 단계: Fleet 창의 「한 판 확인」 카드 (claunch-f92qg)

**승인은 대시보드 Fleet 창에서만 한다.** 세션·MCP·셸 CLI 로는 승인할 수 없다 — `claunch
milestone` 에 승인 동사가 없고, 데몬의 승인 경로는 대시보드 로그인 쿠키 요청만 받는다. bearer
토큰(모든 세션, MCP 서버, 셸이 가진 것) 요청과 `X-Claunch-Actor` 가 agent·cflow 인 요청은 403 이다.

**승인 장부(claunch-6swj3).** 승인 경로는 `CONFIRM APPROVED` 코멘트와 함께 런처 기준 홈의
`milestone-approvals.jsonl`(`milestone.approval_ledger()`, `paths.base_home()` 아래)에 한 줄
(chore, 승인 id, 두 HEAD, 승인자, 시각)을 남긴다. `check_request`·`land`·`closed_unapproved` 는
장부에 같은 (chore, id, 두 HEAD) 줄이 있는 코멘트만 승인으로 센다. 손으로 쓴 코멘트
(`claunch beads comments add`, `--author` 는 아무 값이나 받는다)는 승인이 아니고, 그 승인 id 의
`CONFIRM LANDED`·`CONFIRM LAND FAILED` 줄도 읽지 않는다. 기록에는 장부에 없는 코멘트 수가
`unsealed` 로 실리고, `land` 는 `held`(`unapproved`)의 `why` 에 그 수와 장부 경로를 적는다.
장부는 머신마다 하나다. Fleet 카드의 데몬이 그 실행의 세션을 직접 만들므로 `land` 를 부르는
스케줄러는 같은 머신에 있다. 다른 머신의 `land` 는 그 장부를 보지 못하고 `held` 로 남는다.
모든 세션이 같은 OS 사용자로 돌므로 세션이 장부 파일에 직접 쓰는 것은 기술적으로 막히지 않는다 —
규칙으로만 금지된다. 이 변경 전에 쓴 승인 코멘트는 장부에 없으므로 카드에서 다시 승인한다
(2026-11-18 기준 claunch·gds6 보드에 실제 승인 코멘트는 없다).

- 기록: `milestone.check_request` 가 chore 와 그 코멘트, 통합·master HEAD 를 한 기록으로 만든다
  — 대상 이슈, 마일스톤, 통합 브랜치와 HEAD, 지금 master HEAD, 닫힌 범위와 분할된 범위, 확인
  항목(chore 본문의 목록 줄), 빌드 상태(`passed` / `not-run` / `unknown` — `build not run` 은
  통과로 읽지 않는다), 반영 방식과 그 효과, 승인과 결과. 상태는 `scopes-open`, `not-requested`,
  `awaiting`, `approved`(승인됨 · 병합 대기), `land-failed`, `landed`, `closed-unapproved`(승인
  기록 없음) 가운데 하나다.
- 경로: `GET /api/fleet/human-steps`(모든 실행 기록), `GET /api/fleet/launches/<id>/human-steps`,
  `.../human-steps/<chore>`; 실행 기록 현황(`.../status`)의 `human_steps` 도 같은 기록이다. 쓰기는
  `POST .../human-steps/<chore>/approve`(`{head, master, build_not_run_ok}`, 사람만),
  `.../problem`(`{text}`, 사람만), `.../card`(`{session}`, 누구나 — 기록을 그 세션의 thread 에
  승인 카드로 올린다. 같은 HEAD 로는 한 번).
- 승인은 카드가 보인 두 HEAD 에 묶인다. 그 사이 하나라도 움직였으면 409 와 새 HEAD 를 돌려주고
  카드가 「다시 확인해 주세요」를 보인다. 빌드 결과가 없으면 버튼 옆에 경고가 서고, 누를 때 한 번
  더 묻는다. 확인 요청(`CONFIRM REQUESTED`)이 지금과 다른 통합 HEAD 에서 나왔으면 상태는
  `not-requested`, `request_stale: true`, 빌드는 `stale`(요청 HEAD 의 결과)이고 승인은 409 로
  거절된다 — 새 HEAD 의 빌드와 확인 요청이 선 뒤에 승인한다. `confirm --head` 가 짧은 sha 를 받으면
  계획 저장소에서 40자리로 풀어 요청 줄에 적는다. 이전에 짧은 sha 로 적힌 요청은 지금 통합 HEAD 의
  접두사일 때 같은 HEAD 로 본다. 같은 HEAD 쌍을 다시 승인하면(두 번 누름, 재시도) 기록은 하나다(`again`). 승인자는
  서버가 적는다(`user (dashboard login)`).
- 확인 요청의 `- play:` 줄(claunch-hj97k.2)은 그 마일스톤의 확인 항목(`verify list --all`)을 요약한다.
  열린 항목(open·failed, waive 된 항목은 세지 않는다)이 있으면
  `- play: open <n> (<범위 id, ...>) <항목 id> <무엇> [<방식>]; ...` — 항목은 앞의 3개만 적고 나머지는
  `외 <k>개` 로 줄인다. failed 항목은 끝에 `(failed)` 가 붙는다. 열린 항목이 없고 통과한 항목이 있으면
  `- play: passed @ <HEAD, ...>`(항목이 통과한 통합 HEAD 들, `PLAY VERIFIED` 기록의 HEAD), 항목이 없거나
  전부 waive 됐으면 `- play: not-run` 이다. 줄은 경고이고 요청을 막지 않는다. `confirm --json` 의 `play`
  객체가 같은 값을 고정 키로 싣는다: `state`(`open`·`passed`·`not-run`), `open`(열린 수), `items`(열린
  항목 전부: `id`, `scope`, `what`, `method`, `state`), `scopes`, `heads`, `line`.
- 카드 기록(`milestone check --json` 의 `step`)은 `requested_play`(요청 코멘트에 적힌 값: `state`, `line`)와
  `play_now`(지금 다시 계산한 `play` 객체)를 함께 싣는다. 요청 뒤 같은 HEAD 에서 항목이 통과하면 새 요청이
  서지 않으므로(요청은 HEAD 하나에 한 번) 두 값이 다를 수 있다. `- play:` 줄이 없는 옛 요청은
  `requested_play.state` 가 빈 문자열이다.
- 병합은 스케줄러의 `land` 가 한다. 승인하면 데몬이 스케줄러 세션에 `[claunch fleet]` 줄을 보내고,
  카드는 CONFIRM LANDED 가 남을 때까지 「승인됨 · 병합 대기」, 그 뒤 「병합됨 <sha>」, 병합이
  거절되면 「LAND FAILED <이유>」를 보인다.
- 「문제 있음 + 내용」은 에픽 아래 후속 범위를 만들고(`한 판 확인 후속: <첫 줄>`), chore 가 그
  범위를 기다리게 한다(`dep add <chore> <새 범위>`). 스케줄러의 partial 분리와 같은 두 쓰기다.
- MCP 도구 `human_steps` 는 읽기와 승인 카드 올리기만 한다(인자 `launch`, `check`, `post`).

landed 가 되면 병합된 범위마다 `MILESTONE ON MASTER` / `- master: <sha>` / `- merge: <그 범위의
MILESTONE MERGED 병합 sha>` 를, 에픽에 한 번 더 남긴다. 그 뒤 `land` 는 아무것도 쓰지 않는다.

### 결과 동결 (`freeze`)

`MILESTONE ON MASTER` 가 에픽에 있어야 한다. `POST <server>/w/<workspace>/api/rule-ledger/freeze`,
본문 `{"milestone": <planner.milestone>, "by": <세션>}`. 200 이면 `MILESTONE FROZEN: frozen n,
already m`, 오류 응답이면 `MILESTONE FREEZE REFUSED: HTTP <코드>` 를 남긴다. 같은 요청을 다시
보내도 이미 동결된 것은 건너뛴다(gds6 쪽).

시험: `tests/test_milestone.py` 의 claunch-f92qg 절(승인 없이 닫힌 chore, HEAD 결속, 두 번 승인·두 번
반영, 병합 실패 기록, 문제 있음), `tests/test_fleet_status.py` 의 사람 단계 절(쿠키만 승인, 토큰·agent
403, 실제 데몬 인증, MCP 도구), `tests/web/fleethumanstep_browser.cjs`(카드), claunch-mrfkg 절(모드마다 정상 경로와 빌드 실패, pr 의 병합
없이 닫힘, landing 값이 없는 에픽, squash 병합의 master 커밋, 동결 호출), `tests/test_milestone_workflows.py`,
`tests/test_workspec_milestone.py`(내보내기 값이 에픽과 Fleet 표시에 닿는다).

## 9. 허용 파일 밖 수정, partial 사유, hold 카드 (claunch-84jf1)

gds6 R4 의 범위 sz-l86.1 은 회피(dodge) 입력 바인딩이 패킷 허용 파일 밖의
`MasterCharacter.cpp` 에 있어 partial 로 멈췄다(th-0eeefa, th-1a6429 m-8db08c13 의 제안 1·3·4).
`integrate` 는 허용 파일을 검사하지 않는다(그 뒤 직접 범위만 예외가 됐다 — 11절, claunch-pirmt). 허용 파일은 워커의 약속이었고, 그 밖의 파일이
필요할 때의 규칙이 없었다.

| 항목 | 규칙 |
|---|---|
| 허용 파일 기록 | scope 런의 `DESIGN` 코멘트가 패킷의 「허용 파일: …」 줄을 그대로 싣는다. `OUTSIDE ALLOWLIST` 코멘트의 경로도 그 범위의 허용 파일로 센다(`milestone.allowlist_of`) |
| 허용 파일 밖 수정 | 워커가 고치기 전에 `outside` 를 부른다. 허용 파일 밖이라는 것만으로는 멈추지 않는다 — 경고로 기록하고 진행한다(claunch-5yo74). 멈추는 것은 둘이다: 경로가 excluded_globs 에 걸리거나 저장소 루트 밖이면 `excluded`, 배정되고 닫히지 않은(미룸 제외) 다른 범위의 허용 파일과 겹치면(같은 경로나 glob 일치) `overlap`. 판정 순서는 `excluded` → `overlap` 이고 처음 걸린 것이 답이다. 그 둘이 아니면 `recorded` — 코멘트를 남기고 워커가 진행한다. 예전에 멈추던 두 경우는 `recorded` 에 `warnings` 가 붙는다: 에픽 planner 에 `excluded_globs` 가 없고 `--excluded` 도 없으면(저장소 루트 밖만 검사했다) 그 사실, 배정됐지만 아직 `DESIGN` 코멘트가 없는 범위가 있으면(허용 파일을 모른다, hold 인 범위는 세지 않는다 — claunch-l2lv8) 그 범위. 그 범위의 설계 뒤 `outside --check` 가 겹침을 본다. 에픽 planner 의 `shared_globs`(공용 등록 파일, glob 형식은 `excluded_globs` 와 같다, claunch-wzqg0)에 맞는 경로는 overlap 판정과 pending 경고에서 빠지고 `recorded` 로 기록되며 코멘트에 `(shared: …)` 가 붙는다. `outside --check` 도 다른 범위가 기록한 공용 파일을 겹침으로 보지 않는다. `excluded_globs` 가 먼저다 — 둘 다에 맞으면 `excluded`. 두 범위가 같은 공용 파일에 줄을 더하면 나중에 병합되는 쪽이 rebase 한다(integrate 의 충돌 처리 그대로, 자동 병합은 없다). 설정: `claunch milestone planner --spec <이름> --set shared_globs="<glob, glob>" --by <사람>`. 덧붙이기는 `--add shared_globs=<glob>`(이미 있는 목록을 다시 적지 않는다, `excluded_globs` 도 같다). 스케줄러는 워커의 overlap 보고가 그 경로를 「등록 줄 추가뿐」으로 적었을 때 묻지 않고 `--add … --discretion --why "<근거>"` 로 더하고 사용자 thread 에 사후로 알린다 — 에픽의 `PLANNER CHANGED by <세션> (discretion)` 코멘트에 근거가 남는다. 기존 줄 수정이거나 애매하면 hold 카드다(claunch-id8j9).

저장소 기본값 `.claunch/fleet.yaml`(claunch-id8j9): 대상 저장소에 두면 명세 import 로 **새로** 만들어지는 마일스톤 에픽의 planner 가 명세에 없는 키를 이 파일에서 물려받는다. 읽는 키는 `excluded_globs`·`shared_globs` 둘뿐이다(그 밖의 키가 있거나 YAML 이 아니면 import 가 아무것도 쓰기 전에 거절한다). 명세가 정한 값이 이긴다. 이미 있는 에픽은 파일이 바뀌어도 다시 쓰지 않는다. import 재실행 비교는 명세가 정하지 않은 이 두 키를 비교하지 않는다 — 그래서 물려받은 값이나 보드에서 고친 값(`--add` 포함)이 다음 import 를 거절시키지 않는다. 명세가 그 키를 정했으면 지금처럼 다르면 거절한다. `.claunch/pool.yaml` 은 시험 워커 설정이라 쓰지 않는다.

```yaml
# <저장소>/.claunch/fleet.yaml
planner:
  excluded_globs: [Content/**]
  shared_globs:
    - Source/EcsSample/AllComponents.h
    - Tests/CMakeLists.txt
``` 나머지 넷은 아무것도 쓰지 않고, 워커가 스케줄러에게 보내면 스케줄러가 hold 하고 묻는다 |
| 반대 방향 | 나중에 설계된 범위의 패킷이 다른 범위가 이미 `OUTSIDE ALLOWLIST` 로 기록한 파일을 허용 파일로 실을 수 있다. 그 범위의 워커는 자기 허용 파일에 `outside` 를 부르지 않으므로, scope 런의 design 이 `DESIGN` 코멘트 뒤 `outside --check` 를 부른다. `overlap` 이면 구현하지 않고 스케줄러가 hold 한다 |
| glob 규칙 | excluded_globs 의 정본은 gds6 issue-gen 의 `globToRe`(`src/scan.ts`)다. `milestone.glob_re` 가 같은 변환이다: `**/` 는 0개 이상의 디렉터리(루트 포함), `**` 는 아무 문자열, `*` 는 `/` 를 넘지 않는다. 그래서 `**/Generated/**` 는 루트의 `Generated/a.h` 에도 걸리고 `Source/*.h` 는 `Source/Game/a.h` 에 걸리지 않는다. 허용 파일 겹침 판정도 같은 규칙을 쓴다. 그 위에 glob 이 아닌 항목은 디렉터리로도 읽는다: `src/a` 와 `src/a/` 는 `src/a/x.py` 를 덮고 이름 앞부분만 같은 `src/ab/x.py` 는 덮지 않는다. 비교 전에 `..` 를 접으므로 `src/a/../b.py` 는 `src/b.py` 다(`milestone._covers`, claunch-pirmt 검수). excluded_globs 대조도 같은 접기를 거친다 — `Source/../Content/x` 는 `Content/**` 에 걸린다. 접은 뒤에도 `..` 로 시작하는 경로(`../x`, `a/../../x`)와 절대 경로(`/x`, UNC `//server/x`, 드라이브 문자가 붙은 `C:/x`·`c:/x`·드라이브 상대 `C:x`; 역슬래시 표기 `C:\x`·`\\server\x` 는 `/` 로 바꿔 읽는다)는 저장소 루트 밖이라 어느 허용 파일에도 들지 않으며 glob `..` 의 `excluded` 로 판정한다(`milestone._escapes`, claunch-pirmt.1·claunch-pirmt.2) |
| excluded_globs 의 출처 | 계획 도구 workspace 스캔 규칙의 `excluded_globs` 다. claunch 는 그 값을 계획 도구에서 읽지 않으므로 사람이 에픽에 `planner --set excluded_globs=<glob, ...>` 로 기록한다. 비어 있음은 `none` 으로 적는다 |
| partial 사유 | 기능 미완(패킷의 일감·완료 정의 가운데 구현하지 못한 것)만 `partial` 이다. 검증 환경 제한(워커 머신에 cmake·MSVC 없음)은 `unverified` 로 보고하고 hold 없이 병합된다. `MILESTONE MERGED` 코멘트의 `- unverified:` 줄을 엔진 빌드 단계가 확인한다 |
| hold 카드 | 스케줄러의 thread_ask 는 권장안 한 줄과 「(권장)」 선택지를 첫 번째에 두고, 선택지마다 실행 주체(스케줄러·워커·사람)와 할 일을 적는다. 「후속 이슈로 분리」는 스케줄러가 후속 범위 생성(`beads create --parent <에픽>`), 확인 chore 의 의존 추가, hold 해제, `--partial` 없는 integrate 로 범위 종료까지 한다 |

## 10. 여러 호스트 (claunch-u5ql1)

사용자 구성(th-1ee7a9, 2026-11-17): D06 은 보드·gds6·스케줄러·통합 클론을 두고, D06·D09(이후
추가)가 워커 호스트다. 한 마일스톤의 범위를 여러 호스트에서 동시에 돌린다.

### 위임

- 스케줄러는 범위마다 실행 자리를 고른다: 이 머신의 자식 워커, 또는 시작 입력 `hosts` 의 호스트.
  호스트마다 동시 수가 있고, 그 호스트의 진행 중 범위는 `MILESTONE ASSIGNED: … @ <호스트>` 로 센다.
- 다른 호스트의 범위는 그 호스트 데몬에 사는 sub-lead(`milestone-host-v2`)에 메시로 넘긴다.
  sub-lead 가 자기 데몬의 자식으로 `milestone-worker-v2` 를 띄우고 그 게이트를 받는다. 데몬 사이의
  spawn·kill·게이트 응답 경로는 쓰지 않는다. sub-lead 는 배정을 워커에게, 워커의 보고·질문을
  스케줄러에게(`USER ASK`·`답 반영` 포함), 스케줄러의 답(`USER ANSWER` 포함)을 워커에게 옮기기만 한다 — integrate·close·hold·adopt·decision 은
  스케줄러만 부른다.
- 허용 파일 겹침 판정(`outside`)은 호스트를 넘어 같은 보드에서 한다.
- sub-lead 의 시작 입력: `scheduler`(스케줄러 핸들), `host`, `repo`(이 호스트의 planner 저장소
  클론), `workspace`(워커가 설 등록 workspace), `workers`.
- Fleet 프리셋 `milestone` 은 아직 스케줄러와 같은 머신의 워커만 띄운다. 다른 호스트의 sub-lead 는
  그 호스트에서 사람이 세운다.

### 커밋 반입 — 언제나 push 와 전체 SHA fetch

- 워커는 범위 브랜치 `scope/<범위>` 를 원격에 올린다: `claunch milestone publish`. 명령은
  `+<sha>:refs/heads/<브랜치>` 로 올리고(범위 브랜치는 그 워커만 쓴다 — 실패 뒤 다시 돈 범위가 끝을
  바꾼다) `git ls-remote` 로 확인한 `OK <sha> @ <remote>/<브랜치> (pushed)` 를 낸다
  (`docs/remote-commit-protocol.md` 2절, `claude_launcher.commit_ref`). master·`main`·base_branch
  는 거절한다(사용자 결정 2026-11-17: 범위 브랜치 push 승인, master 금지).
- 워커의 보고는 `<SHA 전체> @ <remote>/<브랜치>` 한 줄이다. 스케줄러는 `integrate --worker-ref
  <브랜치>` 로 부르고, integrate 는 그 브랜치를 fetch 해 끝이 그 SHA 와 정확히 같을 때만 진행한다
  (`--exact`). 다르면 `NOT FOUND <sha> @ <remote>/<브랜치> (fetched <지금 끝>)` 로 거절하고 아무것도
  쓰지 않는다. 합쳐지면 `MILESTONE MERGED` 에 `- fetched: OK …` 줄이 붙는다.
- `--worker-ref` 없는 integrate(같은 클론에 이미 있는 커밋)는 같은 머신 워커의 지름길로 남아 있다.
  워크플로는 호스트와 관계없이 `--worker-ref` 를 준다.
- 다른 호스트는 통합 브랜치를 원격에서만 얻는다. 스케줄러는 다른 호스트에 배정하기 전과 병합 뒤에
  `publish --integration` 으로 통합 HEAD 를 올린다(fast-forward 만).
  사용자 결정(th-1ee7a9 m-81b70868, 2026-11-17): 스케줄러는 통합 브랜치(`milestone/<이름>`)를
  원격에 올려도 된다. master push 는 여전히 금지다. `--integration` 은 그 권한을 스케줄러의 호출에만
  두는 구분이다 — 워커의 publish 는 이 플래그 없이 통합 브랜치를 거절당한다.
- 배정 전 커밋 검사(3절 2a)는 보드 시각과 워커 호스트의 git 작성 시각을 비교한다. 두 머신의 시계가
  `ASSIGN_SLACK`(60초)보다 어긋나면 이 검사가 틀린다.

### gds6 호출 — planner 계약 v3

gds6 는 다른 호스트의 경로를 볼 수 없다. gds6-cvgj CONTRACT(코멘트 10670)의 v3 로 부른다:
`claunch milestone gds6 scan|design --branch <b> --remote <r> --sha <전체 SHA>` — 몸은
`{remote, branch, sha}` 이고 `root` 는 없다. gds6 가 자기 클론에서 그 브랜치를 fetch 해 끝이 그
SHA 일 때만 스캔한다. 응답의 `root` 는 gds6 의 경로다. `--root` 와 `--sha` 를 함께, 반쪽 v3, 짧거나
대문자인 SHA 는 보내기 전에 64(사용법)다. v3 409 의 `remote_sha` 는 「원격 끝 불일치」로 찍히고
(1), 503(gds6 가 git 호스트에서 fetch 하지 못함)은 다시 시도할 수 있는 2 다. 범위 런은 `<repo>` 가
planner 의 `repo` 가 아닐 때(다른 호스트) 작업 브랜치를 먼저 publish 하고 v3 로 부른다. 같은
머신은 v2 `--root` 그대로다. Fleet 의 gds6 현황은 v3 실행을 작업 브랜치 `scope/<범위>` 로 그 범위의
것으로 본다.

### gds6 인증 — 토큰

다른 호스트의 claunch(scope 런의 gds6 호출, Fleet 현황, freeze)는 다음 원천 가운데 먼저 설정된 것을
`Authorization: Bearer <token>` 으로 싣는다(`planner_token.resolve`, claunch-vmll8):

1. `CLAUNCH_PLANNER_TOKEN`
2. `CLAUNCH_PLANNER_TOKEN_FILE` 이 가리키는 파일의 내용(앞뒤 공백 제거)
3. 데몬이 자기 디렉터리에 저장한 값 `<데몬 디렉터리>/secrets/planner-token`(디렉터리 0700, 파일 0600)

3 은 데몬마다 따로다(`daemon/paths.daemon_dir`: 기본 인스턴스 `daemon/`, 이름 붙은 인스턴스
`daemons/<이름>/`). 데몬이 띄운 세션·워크플로는 데몬의 인스턴스 환경변수를 물려받으므로 같은 파일을
읽는다. 대시보드 Settings 의 「Planner machine token」 카드에서 붙여 넣어 저장하고 지우며, 카드는 세
원천의 설정 여부·가린 값과 이기는 원천을 보여 준다(`GET/PUT/DELETE /api/planner-token`; 응답은 가린
값만 싣는다). 저장과 삭제는 로그인 쿠키로 인증한 대시보드 요청만 받고, 데몬 토큰(Bearer)으로 인증한
셸·세션 요청은 403 이다.
이름과 규칙은 gds6-dypt CONTRACT dypt-1(코멘트 10687)이고, 서버 쪽 값은 `GDS6_MACHINE_TOKEN` 이다.
셋 다 없으면 헤더 없이 보낸다(같은 머신 loopback 은 gds6 가 토큰 없이 통과시킨다).
명세·에픽에는 싣지 않고, 자격증명을 담은 server 주소는 여전히 거절한다. 이기는 원천의 파일을 읽지 못하거나 비었거나
토큰 안에 공백·줄바꿈이 남으면 보내지 않고 64(사용법)다. 401 은 재시도하지 않는다: `X-Relay-Auth` 헤더가 없으면
토큰 거절로, 있으면 relay 로그인 관문으로 적는다.

### 워커 호스트의 보드 — `beads.remote` (claunch-oyrb6.1)

워커 호스트는 보드를 자기 디스크에 두지 않고, 보드 호스트(스케줄러 머신)의 보드를 데몬 relay 로 쓴다.
설정은 워커 호스트의 `beads.remote.<보드>` 한 줄이고, 대시보드 Settings ▸ Beads 에서 선언한다
(`docs/beads-shared-server-migration.md` 6절). 이 줄이 있으면 `claunch beads` 는 그 보드의 호출을 모두 이 머신의 데몬
(`POST /api/beads/remote/run`)으로 보내고, 데몬은 그 호출을 relay(`/peer/beads/<보드>`)로 보드 호스트에
전달한다(claunch-o6vb1). `milestone.CliBoard` 는 `claunch beads` 를 하위 프로세스로 부르므로 워커
쪽 명령(`outside` 기록과 `--check`, `request`, `verify`, `publish`·`worktree`·`build`·`gds6` 가 읽는
에픽과 planner)도 같은 경로로 보드 호스트의 보드를 쓴다. 코드에 별도 설정은 없다.

- 로컬 보드만 있는 호스트(`beads.remote` 줄이 없는 호스트, 스케줄러 머신 포함)의 동작은 바뀌지 않는다.
  `claunch beads` 는 지금처럼 그 머신의 `bd` 를 실행하고 데몬을 거치지 않는다.
- `CliBoard` 가 만드는 argv 는 모두 relay 연산으로 대응된다(`tests/test_milestone_remote_board.py`가
  `CliBoard` 메서드에서 argv 를 읽어 확인한다). relay 가 대응하지 않는 형태(`delete`, `search`, 플래그가
  다른 `show` 여러 건)는 거절되고, milestone 워커 명령은 그 형태를 쓰지 않는다(claunch-oyrb6.8).
- 워커 호스트의 데몬이나 relay 에 닿지 않으면 명령은 오류로 끝나고 아무것도 쓰지 않는다. 로컬
  `.beads` 로 대신 쓰지 않는다. 오류 문구는 보드 이름, 보드 호스트, 다음 조치(데몬과 relay 연결 확인 뒤
  같은 명령 재실행, `claunch beads where` 로 경로 확인)를 적는다.
- 워커 호스트에 로컬 `.beads` 가 남아 있으면 `claunch beads` 와 데몬이 경고를 낸다(claunch-h4w6m).
  그 사본은 쓰이지 않는다. `claunch beads --local <읽기>` 로만 읽을 수 있다(`export` 포함). 보드
  호스트로 옮기는 절차는 `docs/beads-shared-server-migration.md` 6절(「Dump local → <host>」)이다.
  `--local` 은 첫 동사 앞에서만 플래그로 읽힌다. 동사 뒤에 온 `--local`(코멘트 본문 등)은 그대로
  bd 에 전달되고, `beads.remote` 가 없는 호스트에서도 같다.
- 원격 보드 호출의 출력은 `--json` 을 주지 않아도 JSON 이다(`cli_beads.run_remote`, relay 가 JSON 만
  돌려준다). 워커 호스트에서 사람이 `claunch beads comment ...` 같은 명령을 치면 로컬 보드에서 보던
  텍스트 출력 대신 JSON 이 나온다.
- 쓰기의 작성자: 보드 호스트의 relay 는 쓰기의 actor 와 코멘트 author 를 **호출을 받아 준 머신 이름**
  으로 기록한다(`beads_relay._with_actor`). 호출한 세션 이름은 보드 호스트에 전달되지 않는다. milestone
  은 bd 의 author 를 읽지 않고 코멘트 본문의 `(by <세션>)`(`--by`, 기본 `CLAUNCH_SESSION`)으로 작성
  세션을 남기므로 판정이 바뀌지 않는다. hold-until 마커처럼 author 를 읽는 기록은 영향을 받는다
  (claunch-oyrb6.9).
- `milestone gds6`(scan·design·wait·status·packet)가 읽는 에픽과 planner 블록도 같은 경로로 보드
  호스트에서 온다. gds6 요청 자체는 보드 relay 를 거치지 않고 워커 호스트에서 planner 블록의 `server`
  로 바로 간다. gds6 가 다른 호스트에 있으면 워커 호스트의 체크아웃 경로(`--root`, v2)는 gds6 가 읽을
  수 없으므로 v3 의 `--remote <원격> --sha <전체 SHA>`(`milestone_gds6.where`)로 부르고, 그 SHA 는
  먼저 원격에 올려 둔다(`publish`).
- planner 토큰은 보드와 달리 relay 로 전달되지 않는다. 워커 호스트에 따로 둔다: 위 「gds6 인증 —
  토큰」의 원천 가운데 하나(`CLAUNCH_PLANNER_TOKEN`, `CLAUNCH_PLANNER_TOKEN_FILE`, 또는 워커 호스트
  데몬의 `<데몬 디렉터리>/secrets/planner-token` — 대시보드 Settings 의 「Planner machine token」
  카드). 보드 호스트에 저장한 토큰은 워커 호스트에서 쓰이지 않는다.
- 승인 장부(`milestone-approvals.jsonl`), 워크트리 소유 파일, build 로그는 여전히 명령을 실행한
  호스트의 로컬 파일이다. `land` 의 승인 장부 원격화는 이 절의 범위 밖이다.

### 병합 후보 시험과 엔진 빌드의 호스트

`integrate` 의 `candidate_test` 와 `build` 의 `build_command` 는 스케줄러 머신의 임시 워크트리에서
돈다. 사용자 결정(th-1ee7a9 m-4c67737f, 2026-11-17, claunch-u5ql1 `HOST OPTIONS` 의 B):

- `candidate_test` 는 엔진 없이 도는 명령으로 두고 스케줄러 머신(D06)에서 돈다.
- 에픽의 `build_command` 는 D09 의 엔진 빌드를 원격으로 부르는 명령이다. 그 명령이 D09 에서
  통합 브랜치의 그 HEAD(원격에 올린 전체 SHA)를 받아 빌드하고 종료 코드를 돌려준다.
- 코드는 바뀌지 않는다. 두 명령은 지금처럼 에픽에 적힌 셸 명령이고, 어느 호스트에서 무엇을
  하는지는 그 명령의 내용이 정한다.
- 그래서 스케줄러는 `build` 를 부르기 전에 통합 HEAD 를 `publish --integration` 으로 원격에
  올린다(hosts 가 빈 같은 머신 편성에서도 — D09 는 원격에서만 받는다). build_command 가 없으면
  올리지 않는다.

같은 머신 편성(hosts 비움)에서는 스케줄러가 배정 때 통합 브랜치를 원격에 올리지 않는다. 그래서
스케줄러와 같은 클론에서 도는 범위 런의 rebase 는 로컬 통합 브랜치 HEAD 에서 작업 브랜치를 만들고
fetch 하지 않는다 — 원격에 없는 ref 의 fetch 는 128 로 끝난다. 원격 fetch 는 다른 호스트의 클론만
한다(`milestone-scope-v2` 의 rebase).

## 11. 사용자 추가 요청 (`milestone-request-v2`, claunch-pirmt)

사용자가 스케줄러 스레드에 「이것도 마일스톤에 넣어 달라」고 쓰면 스케줄러의 dispatch 가 그 요청을
에픽에 열고(`claunch milestone request open`) side 런 `request` 를 띄운다. 합의는 gds6 th-1a6429,
범위를 만드는 방법은 사용자 결정 th-9914f6 m-3bc941f8(gds6 를 거치지 않는다)이다. side 런이므로
스케줄러 메인 런의 배정·병합은 요청이 사용자의 답을 기다리는 동안에도 돈다(docs/cflow-v2.md 2.9).
side 런은 한 slot 에 하나만 살아 있으므로, 요청이 여럿이면 살아 있는 런이 끝나지 않은 요청을
오래된 순서로 하나씩 처리하고, 남은 요청이 없으면 끝난다.

### 직접 범위 (`scope:direct`)

범위 안 요청은 gds6 프레임 없이 에픽의 직접 자식 task 가 된다(`request confirm --verdict in
--paths <파일...>`). 라벨은 `spec:<명세>`, `scope:direct`, `request:<키>` 이고 「한 판 확인」 chore 가
그 범위를 기다린다(blocks). 프레임 없는 범위는 milestone-scope-v2 의 design 에서 exit 64 로
멈췄으므로(claunch-pirmt MEASURED M4a) 그 정의가 이 라벨의 범위에서만 gds6 design·wait·packet 을
건너뛴다. 라벨이 없는 범위의 경로는 그대로다.

| 항목 | 직접 범위에서 |
|---|---|
| 명세 | 범위 본문(「## 목표」 = 요청 그대로, 「## 건드릴 파일」) |
| 허용 파일 | 요청의 `--paths`. 범위를 만들 때 `DESIGN direct @ 기준 커밋 없음` 코멘트의 「허용 파일:」 줄로 남는다. `--paths` 없이는 거절한다 |
| 겹침 | 다른 범위의 `outside` 가 이 줄을 읽는다(배정된 직접 범위는 허용 파일을 알므로 pending 경고 대상이 아니다) |
| 병합 | `integrate` 가 결과 diff(설계 기준…결과)를 허용 파일과 `OUTSIDE ALLOWLIST` 기록에 맞춘다. 밖의 파일이 있어도 excluded_globs 에 걸리지 않고 다른 진행 중 범위의 허용 파일과 겹치지 않으면 경고다: `OUTSIDE WARNING` 코멘트와 결과의 `outside_warning` 에 파일을 남기고 병합한다(claunch-5yo74). 걸리거나 겹치면 병합 후보를 만들기 전에 `failed`(stage `allowlist`, 실패 1회, `stops` 에 파일과 이유). 안이면 다른 범위와 같은 병합 후보 시험을 거친다 |
| 설계 기준 SHA | 범위 런의 rebase SHA(작업 브랜치 출발점) |
| 표시 | `state` 의 `direct` 목록. 범위 본문·DESIGN 코멘트·에픽의 ENDED 코멘트에 「gds6 프레임 없음(scope:direct, 요청 키 <키>)」 |
| 빠지는 것 | gds6 마일스톤 기록과 결과 동결(freeze). 같은 내용이 뒤에 gds6 프레임으로 import 되면 범위가 둘이 된다 — 위 표시로 사람이 알아본다 |

### 기록 — 에픽 코멘트

```
MILESTONE REQUEST <키> OPEN          - thread: / - by: / - text:
MILESTONE REQUEST <키> ENDED <how>   - reason: / - scope:
```

- 키는 `--key` 로 주거나, 주지 않으면 요청 문장(공백 정규화)의 sha256 앞 12자리에 `mr-` 를 붙인
  값이다(`milestone.request_key`). 같은 키는 한 번만 열린다. 같은 요청을 두 번 보내면 `opened: false`
  와 첫 기록이 돌아오고 아무것도 쓰지 않는다.
- 한 키는 범위 하나를 만든다. `confirm` 은 먼저 `request:<키>` 라벨의 범위(앞 confirm 이 만들고
  ENDED 를 남기기 전에 멈춘 경우)나, `--frame` 을 주었을 때 외부 참조 `spec:<명세>:<프레임>` 인
  범위(import 가 이미 들여온 경우)를 찾고, 있으면 그것을 쓴다. bd 는 external_ref 유일성을 강제하지
  않으므로(M3) 그런 범위가 둘 이상이면 id 순서로 첫째를 쓰고 나머지를 `duplicates` 로 돌려준다.
- `how` 는 `scoped`·`out`·`cancelled`·`withdrawn`·`expired` 다. 범위 밖(`out`)은 그 자리에서
  끝나고 세션·런·이슈를 만들지 않는다.
- 기한: 요청이 열린 뒤 `deadline_hours`(기본 48) 안에 사용자의 답이 없으면 `poll` 이 `expired` 로
  끝낸다. side 런은 1800초마다 다시 조회한다.
- 요청이 끝나면 side 런의 `notify` 가 요청의 thread 에 한 줄을 남긴다. 문장은 명령 출력의
  `notice` 이다: `요청 <키> 는 범위 <id> 가 되었다.` 또는
  `요청 <키> 는 범위가 되지 않고 끝났다(<how>): <이유>`.

### 확인 요청 뒤에 범위가 더해질 때

「한 판 확인」 요청 뒤에 요청이 범위가 되면 확인 기록은 `scopes-open` 이 되고, 그 범위가
병합되어 통합 HEAD 가 움직이면 `request_stale` 이 참, 상태는 `not-requested` 다. 스케줄러가 새
HEAD 에서 확인을 다시 요청한다(8절). side 런은 확인을 다시 요청하지 않는다. 이미 master 에 반영된
마일스톤에는 `confirm --verdict in` 이 거절된다.

### side 런의 노드

| 노드 | 하는 일 |
|---|---|
| `pick` | `request list` 에서 끝나지 않은 가장 오래된 요청. 없으면 런이 끝난다 |
| `classify` | 범위 안/밖 판정, 건드릴 파일 목록, thread_ask 질문(권장안 첫째) |
| `request-wake` | `concurrent race`: 1800초 타이머, `answered`(답·철회를 `confirm`/`end` 로 기록) |
| `poll` | `request poll`. 끝났거나 기한이 지났으면 대기를 끝낸다 |
| `notify` | 요청 thread 에 끝 알림 한 줄 |

## 12. 막힌 범위 해소 (`unlock`, claunch-6m94o)

선행 상태가 코드에 없어 gds6 의 설계가 포기된 범위(첫 사례 shelter-zero-2-2ne)는 스케줄러가
gds6 의 스케줄러 API(gds6-0qw1.13)로 푼다. 클라이언트는 `src/claude_launcher/planner_scheduler.py`,
정책과 보드 반영은 `src/claude_launcher/milestone_unlock.py` 다. Fleet 창이 읽는 `planner_http` 는
GET 만 보내는 채로 둔다.

### gds6 API

경로는 계약 v2 와 같은 `/w/<workspace>` 아래다(`planner_scheduler.UNDER_WORKSPACE`). 연결과 토큰은
에픽 planner 블록의 `server`·`workspace` 와 기계 토큰(10절 「gds6 인증」)이다.

| 호출 | 하는 일 |
|---|---|
| `POST /api/scheduler/runs/<run>/close-abandoned` | 포기한 설계 회차를 사유와 함께 닫는다. 되돌릴 수 없다 |
| `POST /api/scheduler/scopes/<frame>/move-after` | 범위를 `after` 의 범위들 뒤로 옮긴다(`milestone` 을 주면 그 마일스톤으로) |
| `POST /api/scheduler/scopes/<frame>/defer` | 범위를 마일스톤 밖으로 뺀다 |
| `POST /api/scheduler/actions/<id>/revert` | defer·move-after 를 되돌린다 |
| `GET /api/scheduler/actions` | 기록된 action 목록(`frame_id`·`run_id`·`caller`·`limit`·`before`) |
| `GET /api/scheduler/scopes/<frame>/prereq-candidates` | 범위가 뒤에 설 수 있는 후보(`shared_anchors`) |

쓰기 본문은 `{caller, reason(1~500자), request_id, dry_run?}` 이다. `caller` 는 `claunch:<세션>`,
`request_id` 는 지정하지 않으면 새로 만든다. 연결이 끊기면 같은 `request_id` 로 한 번 다시 보낸다
(gds6 가 같은 값에는 처음 응답을 돌려준다).

### 재량 — 사용자에게 묻지 않고 부르는 조건

쓰기 세 종류는 언제나 dry_run 을 먼저 보내고 그 응답으로 판정한다. 모두 만족할 때만 실제로 보낸다.

- 범위가 hold·결정 대기가 아니다.
- abandon: dry_run 응답의 `before.give_up.blocker_kind` 가 `missing_prerequisite` 다.
- move-after: `--after` 가 3개 이하(`AFTER_MAX`)이고 모두 gds6 prereq 후보의 앞 10개(`CANDIDATES_TOP`,
  gds6 가 공유 앵커 많은 순으로 준 순서) 안이다. 마일스톤을 바꾸는 이동 — `--milestone <이름>` 을
  주거나 응답이 마일스톤 변경을 알리는 것 — 도 재량이다(`MILESTONE_CHANGE_ON_DISCRETION = True`,
  사용자 결정 th-cfea91 m-6fea052e 1-a, claunch-1t24e). 후보가 뒤 마일스톤의 범위면 `--milestone`
  을 그 후보의 milestone 으로 준다 — 없으면 gds6 가 400 `order` 로 거절한다.
  스케줄러는 옮긴 뒤 사용자 스레드에 알린다(되돌릴 수 있음: `unlock revert`).
- defer: `DEFER_ON_DISCRETION` 일 때만이다(False, 같은 결정 2-a — 사용자 확인).
- 범위당 같은 종류(abandon / move-after·defer)의 재량 action 은 1회다(되돌린 것도 센다). 마일스톤
  하나에서 재량 action 이 있는 범위는 5개까지다.

어느 후보 뒤에 둘지(포기 기록의 needed_action 과 후보 제목의 일치)는 스케줄러가 고르고, 명령은
개수와 앞 10개만 강제한다. 첫 사례 2ne 의 후보는 117개였다 — 전부 뒤로 미는 호출은 사실상 맨 끝으로
보내는 것이라 재량 밖이다.

두 상수는 따로 바뀐다. 그 밖의 경우 명령은
아무것도 쓰지 않고 exit 3 으로 이유와 dry_run 응답을 낸다. 스케줄러는 범위를 hold 하고 hold
카드로 묻고, 승인되면 `--approved-by <답한 사람>` 으로 다시 부른다(이때 판정을 건너뛴다).

abandon 의 회차는 `--run` 이 없으면 이 순서로 찾는다: 범위의 마지막 `DESIGN <run> @ …` 코멘트, gds6
`GET /api/delivery?frame_id=<frame>` 에서 그 범위의 것(범위 워크트리 `scope-<id>` 또는 브랜치
`scope/<id>`)인 가장 새 회차, 범위의 마지막 `SCOPE FAILED` 코멘트의 `run.<hex>`. 설계가 실패한
범위에는 `DESIGN` 코멘트가 없다(claunch-li9qp, shelter-zero-2-2ne).

gds6 는 action 종류를 `close_abandoned` 처럼 밑줄로 답한다. 명령은 종류를 하이픈 꼴(`close-abandoned`,
`move-after`)로 정규화해 감사 코멘트에 쓰고 상한·revert 판정에도 그 꼴로 비교한다
(`milestone_unlock.kind_of`).

마일스톤 전체의 재량 범위 수는 다른 조건을 모두 통과한 호출에서만 세고, 범위들을 한 번의 묶음
읽기(`CliBoard.show_many`)로 읽는다.

순서는 abandon 먼저다. 열린 회차가 있으면 move-after·defer 가 409 `open_runs` 로 거절된다.
사람의 질문을 기다리는 회차는 gds6 가 409 `waiting_human` 으로 거절한다 — 이 명령에는 질문에
답하는 경로가 없다.

### 보드 반영

실제로 쓴 action 마다 범위에 코멘트가 남는다(dry_run 은 남지 않는다).

```
SCHEDULER ACTION <kind> <action_id> — <reason>
- caller: claunch:<세션>
- target: frame <frame> | run <run>
- before: <JSON>
- after: <JSON>
- request: <request_id>
- revertible: yes|no
- approved by: discretion | <사람>
- board: dep+<범위>; left <마일스톤|OUT> | -
```

- move-after 가 같은 마일스톤의 범위 뒤로 옮기면 보드에도 그 범위를 blocks dep 로 건다(`dep+`).
- 마일스톤을 떠나면(`milestone_changed`, `after.in_milestone` false, 또는 다른 milestone) 아래
  「마일스톤이 바뀐 범위」대로 보드를 맞춘다. 실패 상한의 `deferred` 상태는 마일스톤을 wait 에 두므로
  쓰지 않는다.
- revert 는 `SCHEDULER ACTION REVERTED <action_id> by <새 action_id>` 를 남기고 `board:` 줄의 반영을
  되돌린다(dep 제거, 범위 다시 열기와 `moved` 라벨 제거, 「한 판 확인」 dep 복원, `superseded-by`
  연결 제거, 이 이동이 건 `held <범위>` 의 hold 해제, 에픽에 `SCOPE BACK IN MILESTONE`). 배정은
  되돌리지 않는다 — 다시 열린 범위는 ready 다.
  재량 action 은 스케줄러가 되돌릴 수 있고, 사용자가 승인한 action 은 `--approved-by` 가 필요하다.

gds6 가 쓴 뒤 보드 쓰기가 실패하면 명령은 exit 1 로 「gds6 written <action_id>, board not」 과
이미 한 호출(`done`), 쓰지 못한 `claunch beads` 호출(`pending`), 감사 코멘트 원문(`audit`), 하려던
보드 반영(`board`)을 낸다. 같은 unlock 을 다시 부르지 않고 `pending` 을 순서대로 한다 — 감사
코멘트가 빠지면 상한 셈과 revert 가 그 action 을 보지 못한다.

### 마일스톤이 바뀐 범위 (claunch-zgrbz)

보드 이슈의 키는 `spec:<명세>:<frame>` 이다. gds6 가 범위를 M1 에서 M2 로 옮기면 M2 명세의 import 는
새 키(`spec:sz-m2:<frame>`)로 새 이슈를 만든다. 그래서 옛 이슈를 이 절대로 닫아 두지 않으면 같은
범위가 보드에 둘이 된다. 첫 사례는 shelter-zero-2-2ne 다(M1 #55 → M2 #28, `act.c91e8d73c14a`).

어디로 옮겼는지는 gds6 응답의 `board` 블록(gds6-0qw1.25: `from`/`to`/`action`
`supersede|retire|restore|none`/`after`/`dependents`)이 있으면 그것으로 읽는다. 블록이 없는 응답이면
before/after 의 milestone 으로 판정하고, 새 키의 명세 이름은 `GET /api/milestones` 의 `spec_name`
으로 찾는다. 그 읽기가 실패하면 새 키 없이 마일스톤 이름만 기록하고, 연결은 뒤의 reconcile 이 한다.

보드 반영(순서대로, 하나라도 실패하면 위의 `pending`):

1. 배정을 푼다(`update --assignee ''`). `bd close` 는 assignee 가 아닌 actor 를 거절한다
   (`cannot close <id>: assignee is "w1", actor is "<스케줄러>"`). 2ne 의 exit 1 이 이것이었다 — 감사
   코멘트는 썼고 close 에서 멈췄다. 워커가 in_progress 로 쥔 범위는 풀기도 거절된다(`held by`).
   이때 명령은 `--force` 를 쓰지 않고 그 거절과 `pending` 으로 멈춘다. 워커와 먼저 맞춘다.
2. `moved` 라벨을 붙이고 `hold` 라벨을 뗀다.
3. 범위에 `SCOPE MOVED → <새 키|마일스톤|OUT> (<id>)` 코멘트(`- milestone:`, `- key:`, `- worker:`,
   `- removed blocks: <id,...|->`).
4. 이 범위가 기다리던 이 마일스톤의 열린 범위(blocks 선행)를 `dep remove` 로 걷는다(claunch-apctp).
   `bd close` 는 열린 선행이 있는 이슈를 거절한다(`cannot close blocked issue … (use --force to
   override)`, 라이브 sz-m1 의 hry·v515·7uei). 옮겨진 범위는 이 마일스톤의 범위를 더 기다리지 않으므로
   걷는 것이 뜻에도 맞다. 걷은 edge 는 3 의 `- removed blocks:` 줄에 남고, revert 와 reconcile 의 복원이
   그 줄을 읽어 되살린다. `--force` 는 쓰지 않는다: 소유권 검사까지 건너뛰므로 사용자 결정 8
   (`bd_settle.py`)이 막은 길이다. 이 마일스톤 밖(다른 에픽)의 열린 선행은 걷지 않는다 — 다음 close 가
   거절되고 그 범위는 `pending` 과 `blocked_outside` 로 보고된다. 닫힌 선행 edge 는 그대로 둔다.
   선행은 `show` 로 읽는다 — `bd list --json` 행에는 edge 가 없다(`dependency_count` 뿐).
5. `moved → <새 키|마일스톤|OUT> (<id>)` 사유로 닫는다.
6. 「한 판 확인」의 dep 에서 뺀다.
7. 새 키의 이슈가 보드에 있으면 `dep add <새 이슈> <옛 이슈> -t supersedes` 로 잇는다.
8. 에픽에 `SCOPE LEFT MILESTONE <범위> → <마일스톤|OUT> (<id>)`.
9. 이 범위를 기다리던 이 마일스톤의 열린 범위(gds6 의 `board.dependents`, 없으면 보드의 blocks
   역방향)를 hold 한다(`HOLD: 선행 <범위> 가 <마일스톤> 로 옮겨졌다 …`). 닫힌 선행은 풀린 선행처럼
   보이기 때문이다. 그 범위를 옮길지는 스케줄러가 사용자에게 묻는다 — 명령은 옮기지 않는다.

`moved` 범위는 완료가 아니다. `is_scope` 가 빼므로 `state` 의 closed·active·ready·blocked 어디에도,
`scopes` 수에도 들지 않고 `state.moved` 에만 나온다. `confirm`·「한 판 확인」 카드의 「모든 범위 닫힘」과
Fleet 범위 행도 그것을 세지 않는다.

응답의 `board` 칸:

```
{"action": "supersede|retire|none|restore", "effects": ["left M2", "moved spec:sz-m2:<frame>",
 "unassigned w1", "unheld", "unblocked <선행>", "superseded-by <id>", "held <범위>"],
 "to": {"milestone", "spec", "key", "issue"} | null, "worker": "w1",
 "dependents": [{"scope", "frame", "milestone", "key", "order_broken", "held"}],
 "removed_blocks": ["<선행>"], "blocked_outside": ["<다른 에픽의 열린 선행>"],
 "notified": "sent to w1 in mesh <mesh>" | "not sent: <이유>"}
```

배정돼 있던 워커에게는 명령을 부른 세션이 함께 든 메시로 fyi 를 보낸다(가능할 때만, 실패해도 보드
쓰기는 그대로다). `effects` 는 감사 코멘트의 `- board:` 줄과 같고 revert 가 그 줄을 읽는다.

### reconcile — 보드와 gds6 배치 대조

`claunch milestone reconcile --spec <s> [--dry-run] [--json]`. gds6 의 배치는 세 길로 바뀐다:
`unlock move-after`·`defer`, `milestone-recalc apply`, 사람의 `PUT /api/milestones`. 응답이 보드에
닿는 것은 첫째뿐이라, 이 명령이 `GET /api/milestones` 한 번으로 셋을 다 맞춘다.

- 이 마일스톤의 열린 범위(hold 포함) 가운데 gds6 가 다른 마일스톤에 둔 것은 위 1–9 를 한다(id 자리는
  `reconcile`). 어느 마일스톤에도 없는 프레임은 OUT 으로 본다.
- `moved` 라벨이 붙었는데 아직 열린 범위(앞선 이동이 close 에서 멈춘 것)는 남은 단계를 이어서 한다
  (`resumed: true`, 코멘트 머리에 `(resumed)`). 라벨은 다시 붙이지 않고, 이미 있는 supersedes 연결과
  에픽의 `SCOPE LEFT MILESTONE` 코멘트는 다시 쓰지 않는다. 다른 에픽의 선행이 닫힌 뒤 다시 부르면
  끝난다.
- `moved` 범위인데 gds6 가 이 마일스톤에 다시 둔 것은 다시 연다(revert 와 같은 반영: `- removed blocks:` 의 선행
  edge 를 되살리고, 범위와 에픽에 `SCOPE BACK IN MILESTONE` 을 남긴다 — 그 앞의 줄은 다시 읽지 않는다).
- `moved` 이슈의 `- key:` 가 이 마일스톤의 범위 키와 같으면 `supersedes` 로 잇는다(한 번). 새 명세를
  import 한 뒤 그 명세로 reconcile 을 부르면 된다.
- 범위마다 따로 쓰고, 실패한 범위는 `errors`(`done`·`pending`, 밖 선행이면 `blocked_outside`)에 남기고
  나머지를 계속한다. `--dry-run` 도 걷을 edge(`dep remove …`)를 `calls` 에 싣고, 밖 선행이 막을 close 를
  `errors` 에 `predicted: true` 로 미리 보고한다 — 라이브 dry-run 이 `errors: []` 였던 자리다. 워커가
  in_progress 로 쥔 범위도 같다: bd 가 다른 actor 의 배정 해제를 `held by` 로 거절하므로
  `unassign would be refused: in_progress held by <워커>` 로 예측한다(open 이고 배정만 있는 범위는 통과).
- 응답에 이 마일스톤(planner.milestone)이 없으면 아무것도 비교하지 않고 거절한다.

사용자 답으로 방향이 이미 정해진 hold(예: 2ne 의 「선행 범위 뒤로 미룬다」)는 그 답을 근거로
`hold --release` 한 뒤 부르거나, hold 를 둔 채 `--approved-by <답한 사람>` 으로 부른다.

### 종료 코드

0 썼다(또는 `--dry-run` 이 허용됐다), 1 gds6 나 보드가 거절했다(`--json` 의 `code` 가 gds6 의 오류
코드), 2 gds6 연결 불가, 3 재량 밖(아무것도 쓰지 않았다), 64 사용 오류.

## 13. 확인 항목 (`verify`, claunch-hj97k.1)

엔진 빌드가 통과한 통합 HEAD 에서 실제로 실행해 확인할 것을 범위마다 기록한다. 항목은 병합 때
`integrate --verify` 로 `MILESTONE MERGED` 코멘트에 쓰이고, `verify list|record|waive` 가 읽고 닫는다.
「한 판 확인」 게이트(claunch-hj97k.2)는 이 절의 범위에 들지 않는다. 항목을 실제로 돌려 기록하는
verifier(claunch-hj97k.3)는 이 절 끝의 「verifier」다.

| 항목 | 규칙 |
|---|---|
| 형식 | `--verify "<확인할 것>::automation:<시험 이름>"`, `"<확인할 것>::dump:<명령>"`, `"<확인할 것>::visual"`(여러 번 줄 수 있다). 처음 나오는 `::<방식>` 이 나누므로 명령 안의 `Foo::Bar` 는 그대로 남는다. 형식이 틀리면 아무것도 읽거나 쓰기 전에 거절한다 |
| 기록 | `MILESTONE MERGED` 코멘트 끝에 항목마다 `- verify: <확인할 것> :: <방식>` 줄 하나. integrate 의 결과(`--json`)에 `verify` 목록이 실린다 |
| 기존 `--unverified` | `- unverified:` 문장(여러 줄 포함) 하나를 `visual` 항목 하나로 읽는다. 항목이 생기기 전에 쓰인 코멘트도 같다 |
| 항목 id | `<범위 id>:<병합 SHA 앞 7자리>:v<n>`. `n` 은 그 `MILESTONE MERGED` 코멘트 안의 순번이다(`unverified` 와 `verify` 줄을 쓰인 순서대로 센다). 같은 범위에 `MILESTONE MERGED` 가 하나 더 쓰여도 병합 SHA 가 달라 기존 id 는 바뀌지 않는다 |
| 상태 | `PLAY WAIVED` 가 있으면 `waived`. 없으면 `PLAY VERIFIED`·`PLAY FAILED` 가운데 마지막 기록이 `verified` 또는 `failed` 를 정한다. 기록이 없으면 `open`. 열린 항목은 `open` 과 `failed` 다 — 실패한 항목은 이후의 통과나 면제가 기록될 때까지 후속 범위 id 를 달고 남는다. `failures` 는 그 항목의 `PLAY FAILED` 기록이 나타내는 수정 시도 수다(스케줄러의 `play_fail_limit`): 기록이 가리키는 서로 다른 후속 범위마다 1이다. 같은 후속 범위가 열린 동안 HEAD 만 바뀌어 다시 실패한 기록은 같은 시도이므로 더하지 않는다. 후속 범위를 싣지 않은 기록은 HEAD 마다 1이다 |
| `verify list [--all]` | 닫힌 범위들의 항목과 상태. 기본은 열린 항목만, `--all` 이면 전부. 읽기만 한다 |
| `verify record <항목> --result passed\|failed --head <sha> --evidence <텍스트\|파일> [--paths ...] [--by ...]` | 실행 확인 한 번의 결과. 에이전트(확인 세션)가 부를 수 있다. 결과는 `passed`·`failed` 만 받는다 — 시험을 찾지 못한 확인은 기록하지 않고 항목이 열린 채 남는다. `--evidence` 가 파일이면 끝 40줄과 경로를 싣는다 |
| passed | 항목의 범위에 `PLAY VERIFIED @ <head>: <항목>` 과 증거. 같은 HEAD(앞 12자리 비교)로 이미 통과했으면 쓰지 않는다 |
| failed | 에픽 아래 후속 직접 범위(`scope:direct`, `play-of:<항목>` 라벨)를 만든다. 본문에 실패 항목·방식·증거·원 범위와 병합 SHA 를 싣고, 허용 파일은 원 범위의 허용 파일(`allowlist_of`)이며 그것이 비면 `--paths` 가 필요하다(없으면 아무것도 쓰지 않고 거절). `DESIGN direct` 코멘트와 확인 chore 의 의존을 더한 뒤 원 범위에 `PLAY FAILED: @ <head> <항목>`(`- followup: <후속 범위>`)을 기록한다. 이 실패는 `fail` 의 한도에 들지 않고 범위를 미루지 않는다(`failures` 의 `play` 수). 같은 항목이 같은 HEAD 에서 다시 실패하면 아무것도 쓰지 않는다(`repeat`). 다른 HEAD 에서 다시 실패했는데 그 항목이 만든 후속 범위 가운데 닫히지 않은 것이 있으면 새 범위를 만들지 않는다: 그 후속 범위에 새 HEAD 와 증거를 코멘트(`PLAY FAILED again @ <head>: <항목>`)로 덧붙이고, 원 범위에는 `PLAY FAILED` 기록만 남긴다(`reused: true`). 후속 범위가 닫힌 뒤 다시 실패하면 새로 만든다. 후속 범위는 `PLAY FAILED` 기록의 `- followup:` 줄과 `play-of:<항목>` 라벨로 찾는다(앞선 호출이 범위만 만들고 실패했어도 재호출이 그 범위를 다시 쓴다). 마일스톤이 이미 master 에 착지했으면(`MILESTONE ON MASTER`) failed 는 아무것도 쓰지 않고 거절한다: 확인 항목은 confirm 전에 닫히는 것이고, 착지 뒤의 실패는 새 이슈다 |
| `verify waive <항목> --why <근거> --by <사람>` | 사람이 항목을 실행 확인 없이 닫는다(`PLAY WAIVED: <항목> (by <사람>): <근거>`). permissions 표의 `milestone.verify.waive`(기본 `agent: deny`, work-spec 의 permissions 절)가 에이전트를 거절하고, 그때 아무것도 쓰지 않고 exit 9 로 끝난다. `--by` 는 기록에 남는 이름이다. 면제된 항목에는 `record` 를 거절한다 |

### verifier (`milestone-verify-v2`, claunch-hj97k.3)

열린 항목을 실제로 돌리는 것은 스케줄러의 자식 세션 verifier 다. 스케줄러 런의 side 런이 아니다
(`docs/cflow-v2.md` 2.9): play-check 는 에디터를 띄워 오래 돌고(실측 669 s) 자기 체크아웃을 쥐므로
통합 디렉터리와 스케줄러의 턴에서 떨어져 있어야 한다. 결과 JSON 계약은 ue-setup play-check
schema 1(unreal-setup-dtk, th-636741 CONTRACT FINAL·정정·NOTE 두 건)이다.

| 단계 | 규칙 |
|---|---|
| `verify target` | 대상은 planner 저장소의 통합 브랜치 HEAD 다. 에픽에 `build_command` 가 있으면 그 HEAD 에 `ENGINE BUILD passed @ <head>` 가 있을 때만 `ready` 다. 에픽 planner 의 `play_check_command`(2절 `planner --set` 으로 고친다)가 없으면 `not-run` 이고 항목은 열린 채 confirm 요청에 실린다 |
| `verify start --head <sha>` | verifier 가 요청을 받을 때 에픽에 `PLAY CHECK STARTED @ <head>` 를 남긴다. 그 HEAD 에 STARTED 나 `PLAY CHECK RUN` 줄이 이미 있으면 쓰지 않는다. 출력의 `checked` 가 `run` 이면 그 HEAD 의 결과가 이미 보드에 있으므로 verifier 는 다시 돌지 않고 그 줄의 counts 로 보고한다(`reused`). `verify target` 도 같은 `checked`·`run`·`counts` 를 싣는다 |
| `verify checkout --head <전체 SHA> [--path]` | verifier 의 체크아웃. 브랜치 `milestone/<명세>-verify`, 기본 경로는 저장소 claunch worktree 디렉터리의 `milestone-<명세>-verify`(생성 훅의 블록 클론이 같은 볼륨에서만 되므로). 있으면 `reset --hard` 로 옮기고, 추적 파일이 고쳐져 있으면 거절한다. push 하지 않는다 |
| `verify run --worktree <dir> --out <파일>` | `play_check_command` 를 그 체크아웃에서 돌리고 출력의 결과 JSON 을 파일에 쓴다. 명령의 `{exec}` 자리는 열린 dump 항목마다 ` --exec "<명령>"` 로 바뀐다(없으면 그대로 돈다). 출력에 결과 JSON 이 없으면 `status: error` 결과를 쓴다 |
| play-check 한 번의 시간 | 실측 shelter-zero-2 `milestone/sz-m1` @ c8427c9: 빌드 포함 206.5 s(에디터 빌드 118.2 s, 시험 2건). 에디터 빌드를 건너뛰는 `--skip-build` 는 `ENGINE BUILD passed` 를 근거로 쓰지 않는다: 엔진 빌드는 원격 빌드라 verifier 체크아웃의 로컬 에디터 바이너리가 그 HEAD 로 만들어졌다는 보장이 없다. 건너뛸 수 있는 경우는 verifier 가 자기 체크아웃에서 같은 HEAD 로 play-check 빌드를 이미 통과했을 때(직전 결과 JSON 의 `head` 일치와 `build.ok`)뿐이고, 같은 HEAD 는 다시 돌지 않으므로(`verify start`) 실제로는 대부분 빌드를 포함한다. `verify run` 은 이 플래그를 붙이지 않는다 |
| `verify judge --result <파일> --head <sha> [--post] [--record]` | automation 항목은 `tests[].name` 이 항목의 시험 이름과 정확히 같은 행만 판정한다 — passed/failed. 행이 없거나 skipped 이거나 같은 이름의 행끼리 결과가 다르면 `missing`(미확인, 다음 확인에서 다시 본다). dump 항목은 같은 `command` 의 `dumps[]` 행이 있으면 `judge`(verifier 가 출력 파일을 읽어 기록), 없으면 `missing`. visual 은 `visual` |
| 결과 전체를 미확인으로 두는 경우 | 결과의 `head` 가 대상 HEAD 가 아니거나 `status` 가 `timeout`·`no_tests`·`error`·`build_failed`(또는 모르는 값)면 automation·dump 항목은 모두 `missing` 이고 `unconfirmed` 에 사유가 실린다. timeout 결과의 끝난 `tests[]` 는 `partial` 근거로만 남고 passed 로 기록되지 않는다 |
| `build_failed` | 위처럼 미확인이고, 더해서 `build_mismatch` 가 선다: ENGINE BUILD passed 인 HEAD 에서 play-check 의 에디터 빌드가 실패했다는 것은 두 빌드의 대상이 다르다는 신호다. verifier 가 스케줄러에 `BUILD MISMATCH` 줄로, 스케줄러가 사용자 thread 에 따로 올린다 |
| 기록 | `--record` 는 passed/failed automation 항목마다 `verify record` 를 부르고(실패는 play-of 후속 범위), 에픽에 `PLAY CHECK RUN @ <head>: <status> -- passed n, failed n, missing n, judge n, visual n` 과 미확인·빌드 불일치·실패 항목 줄을 남긴다. `--post` 는 기록 없이 이 코멘트만 쓴다 |
| dump 판정 | `--exec` 는 테스트 뒤 에디터를 한 번 더 띄워 얻은 출력이라 테스트 시점의 런타임 상태가 없다. 설정값·CVar 같은 정적 값만 dump 로 판정하고, 런타임 수치는 automation 시험 안에서 잰다 |
| visual | verifier 가 `human_steps` 스크린샷 카드로 사람에게 넘기고, 답(스크린샷 경로)을 근거로 기록한다 |

스케줄러(`milestone-scheduler-v2`)는 모든 범위가 닫히면 build → verify → confirm 순서로 간다. verify
작업이 verifier 를 확인하고(없으면 `spawn` 에 `workflow`·`cflow_inputs`·`issue_pending` 만 주어 Fleet
위임으로 만든다), `VERIFY <명세> @ <head>` 를 보내고 `VERIFIED` 줄을 기다린 뒤 `verify next
--fail-limit <play_fail_limit> --head <줄의 HEAD> --sent <보낸 head>` 의 갈래를 따른다. 줄의 HEAD 가
보낸 head 와 다르면(중간 확인 등 다른 요청의 결과) next 는 `wait`(`stale: true`)이고, 스케줄러는 그
줄을 summary 에 옮긴 뒤 자기 head 의 줄을 계속 기다린다.

| next | 조건 | 스케줄러 |
|---|---|---|
| `dispatch` | 실패한 항목의 play-of 후속 범위가 열려 있다 | confirm 으로 가지 않고 배정으로 돌아간다. 후속 범위가 닫히면 다시 build → verify |
| `ask` | 열린 항목 하나의 `failures`(수정 시도 수)가 `play_fail_limit`(기본 3) 이상 | 사람이 고른다(`verify-ask`: 고친 뒤 다시 돌기·그대로 confirm·정지). `PLAY FAILED` 는 범위 실패 한도에 들지 않으므로 이 상한이 없으면 같은 실패가 되풀이된다 |
| `confirm` | 남은 것이 missing·dump·visual(또는 후속 범위가 닫힌 실패)뿐 | confirm 요청. 남은 항목은 확인 요청의 경고에 실린다 |

confirm 요청 뒤와 스케줄러가 멈출 때(배정 대기·반영 대기·`verify-ask` 의 정지) `verifier-end` 가
verifier 에게 `VERIFY END` 를 보내고 `kill` 로 끝낸다 — 에디터나 체크아웃을 쥔 채 남지 않는다.
verifier 가 확인 중이면(보낸 VERIFY 의 VERIFIED 줄이 아직 오지 않았다) 그 줄을 받은 뒤에 보낸다.

중간 확인: `verify target` 이 ready 이고 열린 항목이 `verify_min`(기본 5) 이상이며 그 HEAD 의 `checked`
가 비어 있으면 dispatch 가 confirm 전에도 verifier 에게 확인을 보낸다(결과를 기다리지 않는다). 그
HEAD 에 STARTED 나 RUN 줄이 있으면 다시 보내지 않는다. 조건은 두 가지다.

- `build_command` 가 있는 에픽은 `ENGINE BUILD passed @ <head>` 가 있어야 ready 인데, 그 기록은 모든
  범위가 닫힌 뒤의 build 단계에서만 생긴다. 그래서 그런 에픽에서는 중간 확인이 사실상 돌지 않고, 확인은
  confirm 직전의 verify 에서 한 번 돈다. 범위 일부가 닫힌 시점의 중간 엔진 빌드는 claunch-hj97k.5 가
  다룬다. `build_command` 가 없는 에픽은 통합 HEAD 가 있으면 ready 다.
- verifier 가 확인 도중 끝나면 그 HEAD 에 STARTED 만 남아 중간 확인이 그 HEAD 로 다시 보내지 않는다.
  confirm 직전의 verify 는 `checked` 와 관계없이 보내고, verifier 는 STARTED 만 있는 HEAD 를 처음부터
  다시 돈다.

Fleet 프리셋 `milestone` 은 verifier 를 lazy 그룹 `v`(`max: 1`, `handle: verify`, workflow
`milestone-verify-v2`)로 위임한다. 이 그룹이 생기기 전에 시작된 launch 의 위임 행에는 `v` 가 없으므로,
그 스케줄러의 verifier spawn 은 위임 밖이 되어 사람의 승인 카드로 간다(새로 시작한 launch 부터
카드 없이 만든다).

## 14. 일회성 조사 자식 (`improv-child-tend-v2`, claunch-zcimd)

범위에 속하지 않고 코드를 바꾸지 않는 조사 일감(사용자의 질문, 워커가 요청한 조사 등)은 범위로 내지
않고 일회성 조사 자식에게 맡긴다. 코드를 바꾸는 일감은 지금처럼 범위로 낸다(판단이 서지 않으면 범위).

- **이슈**: 스케줄러가 `claunch beads create` 로 만들되 `--parent <에픽>` 을 주지 않는다. 에픽의 직계
  task 는 `milestone.ready` 가 범위로 배정하기 때문이다. 에픽에는 `ONE-OFF: <이슈> — <사유>` 코멘트를
  남긴다.
- **멤버**: 배정·빌드·확인 루프(`milestone`)는 group `one-off`(`run: improv-child-tend-v2`, `limit: 4`,
  `limit_counts: live`, `settle: allSettled`)의 `do` 다. dispatch 가 `flow_fork(group: one-off, with:
  {board, issue, difficulty, key})` 로 멤버를 더하고, 멤버는 루프와 같은 런 안에서 함께 진행한다
  (`member_executor` 없음, 선례 improv-coordinator-v2 의 `jobs`).
- **자식**: 멤버의 `spawn-child` 가 `improv-child-spawn-v2` 를 `slot_owner: milestone-scheduler-v2`,
  `relation: independent`, `round_mode: investigation` 으로 부른다. 조사 회차는 브랜치·커밋·착지 없이
  이슈의 `ANSWER` 코멘트로 끝난다. 자식의 profile·모델은 스케줄러가 선언한 routing slot
  `design`·`hard`·`easy`(기본 `large`·`medium`·`small`)가 정한다.
- **질문에 답하기**(`tend`): 계획 승인은 조사 범위 안이면 accept, 코드 변경을 계획하면 revise 다. 종료
  질문(end-decision·release-decision)은 이슈에 `ANSWER` 가 있을 때만 end 를 고른다. 없으면 답하지 않고
  자식에게 ANSWER 를 요청한다 — end-decision 은 5분 뒤 정리를 거쳐 기한 없는 release-decision 으로 다시
  서므로 그 질문에서 답한다. new-task 는 고르지 않는다: `round_mode` 는 회차가 바뀌면 auto 로 돌아가므로
  새 런에서는 조사 회차 고정이 유지되지 않는다. 사람만 답할 수 있는 질문은 대신 답하지 않고, dispatch 가
  워커의 `USER ASK` 를 처리하는 순서(카드·DECISION·`USER ANSWER`)로 올린다. 범위가 없으므로 hold 는 걸지
  않는다.
- **결과**(`collect`): outcome 은 `answered`(ANSWER 있음)·`drained`(아래 정리)·`no-answer` 셋이다. 사용자
  스레드에 `ONE-OFF <outcome> <이슈> — <요지>` 한 줄을 남긴다.

### 정리 — master 반영을 막지 않는다

group 은 `do` 가 정상으로 끝나면 남은 멤버가 모두 끝날 때까지 기다린다(cflow2/runtime.py 머리 주석). 그래서
루프를 나가는 세 자리(`verify` 의 confirm, `verify-ask` 의 confirm, dispatch 의 `done`)에서
`{break: milestone}` 앞에 `one-off-drain` 이 돈다. ANSWER 가 있는 자식은 결과를 받고, 없는 자식은 이슈에
`ONE-OFF DRAINED @ <통합 HEAD> — <사유>` 를 남긴 뒤 `kill` 한다. 그 이슈는 닫지 않는다 — 답이 없는
질문이고, 세션이 끝나면 데몬이 담당자를 비우고 open 으로 돌려놓는다. ANSWER 는 있는데 자식의 종료
질문이 아직 서지 않았으면(마감·wrapup 진행 중) drain 은 스케줄러 data 의 `one_off.gate_wait_seconds`
(600초)까지 그 질문을 기다리고, 서지 않으면 `ONE-OFF DRAINED @ <통합 HEAD> — ANSWER 있음, 종료 게이트
미도달` 을 남긴 뒤 `kill` 한다. 그 이슈는 answered 로 분류된다(ANSWER 가 보드에 있다). 이 상한은 drain
작업의 지시이고 엔진이 재지 않는다. 정리한 이슈 id 는 confirm 의 사용자
알림에 한 줄씩 실린다. 스케줄러를 멈추면(stop 의 `end`) 엔진이 멤버를 취소하지만 자식 세션은 남으므로
`stopped` 가 같은 코멘트를 남기고 자식을 끝낸다.

### `milestone workers` 는 범위 워커만 센다

`milestone.workers()` 는 workflow 가 알려져 있고 `milestone-worker-v2` 가 아닌 자식을 행에서 뺀다(범위를
쥐고 있으면 남긴다). workflow 를 모르는 자식은 전과 같이 분류한다. 이 필터가 없으면 verifier 와 일회성
조사 자식이 범위를 쥐지 않아 idle 로 분류되고, dispatch 의 배정(idle 에 assign)과 워커 정리(idle 을
kill)의 대상이 된다. verifier 는 `verifier-end`(confirm 경로 두 곳, 정지 경로 세 곳)가 끝내므로 정리
대상에서 빠져도 남지 않는다. Fleet 창의 워커 표(`fleet_status.workers_status`)도 같은 함수를 쓰므로 그
표에서도 두 종류의 자식은 행이 없다.
