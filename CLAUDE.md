# AGENTS.md — 이 저장소에서 에이전트가 지키는 규칙

이 파일은 `tools/sync_claude_md.py`가 `AGENTS.md`에서 생성한다 — 직접 고치지 않는다. 재생성: `uv run --no-sync python tools/sync_claude_md.py`

CLAUDE.md는 이 파일에서 `tools/sync_claude_md.py`가 생성하는 사본이다 — 직접 고치지 않고, 이 파일을 고친 뒤 `uv run --no-sync python tools/sync_claude_md.py`로 다시 만든다(`--check`가 드리프트를 잡는다).

## 워크플로(cflow)는 패키지 안이 정본이다

- 정본은 `src/claude_launcher/workflows/*.yaml` 하나뿐이다. 워크플로 문구·스텝·
  게이트를 바꿀 일이 있으면 **여기만 고친다.**
- 세션이 실제로 읽는 사본은 두 층이다:
  - 전역 레이어 `~/.claude-launcher/workflows/` — `claunch install --global`이
    처음 심고, `claunch cflow update [--force]`가 패키지 기준으로 갱신한다
    (에이전트 세션은 물어볼 수 없으므로 편집된 사본을 덮을 때 `--force`가 필요하다).
  - 프로젝트 레이어 `<repo>/.claunch/workflows/` — 있으면 전역보다 우선한다.
    이 저장소의 프로젝트 레이어는 **정본 + `verify:`(저장소 특화 스윕 명령)** 이외의
    것을 담지 않는다. 정본과 그 이상으로 다르면 드리프트이고, 같은 이름으로 두
    규칙이 도는 사고다 — `tests/test_project_layer_override.py`와
    `tests/test_beads_protocol.py`가 그것을 잡는다.
- 그래서 프로젝트 레이어 파일을 **손으로 고치지 않는다.** 정본을 고친 뒤
  `uv run --no-sync python tools/sync_project_layer.py`를 돌린다 — 패키지 사본에
  프로젝트 레이어의 `verify:` 줄(과 바로 위 주석)만 접붙여 다시 쓴다. 문구를 두
  파일에 나란히 타이핑하는 것은 같은 결과를 내더라도 절차가 아니다 — 다음 사람이
  정본만 고치고 끝내는 순간 갈린다. `--check`가 테스트로 돌아 드리프트를 잡는다.
  (`claunch cflow add --project --force`는 패키지 바이트로 덮어 `verify:`를 잃고,
  `claunch cflow update`는 전역 레이어만 본다 — 프로젝트 레이어에는 이 스크립트다.)
- 정본을 바꾼 머지가 master에 오르면 리더가 `claunch cflow update --force`로 전역
  레이어도 맞춘다 — 프로젝트 레이어가 없는 워크플로(예: improv-pm)는 전역 사본이
  실제로 도는 파일이다.
- 세션이 다른 세션을 위해 **쓰는** 워크플로는 정본도 레이어도 아니다. PM 역할
  (improv-pm)이 자식마다 만드는 절차 파일(overlay)은 `<저장소>/.cflow/generated/`
  아래에 `<세션>-<이슈 id>.yaml`로 두고, spawn의 `workflow`에 그 **경로**를 댄다 —
  spawn이 경로를 받는 자리는 이 디렉터리(자식 디렉터리 또는 부모 디렉터리의
  것)뿐이고, 데몬이 세션을 만들기 전에 파일을 합성해 보고 깨졌으면 400으로
  거절한다(`cflow/state.generated_workflow`, `daemon/onboard.preflight`). 파일은
  `extends: improv-worker` 위에 그 자식만의 verify·checklist·스텝을 얹는 짧은
  레이어이고, 정본 스텝의 instructions를 덮어쓰지 않는다. 런은 시작 시점에 이
  파일을 스냅샷하므로 실행 중인 자식은 파일을 고쳐도 바뀌지 않는다 — 재계획은
  새 파일로 새 런이다. `.cflow/`는 gitignore된 런 상태라 이 파일들은 커밋되지
  않고, `claunch cflow ls`에도 오르지 않는다. `tests/test_cflow_pm.py`가 이
  경계를 못박는다.
- 패키지 안에도 레이어가 하나 있다: `improv-worker-remote.yaml`은
  `extends: improv-worker` 위에 착지 매체가 원격 PR인 자리(remote-setup·pr-open
  스텝, landed 체크리스트 항목)만 얹은 파일이다. 정본 스텝의 instructions는
  덮어쓰지 않는다 — 워커 정본을 고치면 그대로 물려받는다. 패키지 디렉터리는
  검색 레이어가 아니므로 이 파일을 파싱할 때는 `cflow/state.load_bundled`
  (옆의 패키지 파일을 base로 합성)를 쓴다 — `model.load`는 `extends`를 거절한다.
  이 저장소의 프로젝트 레이어 사본은 같은 레이어 파일에 `awaits:` 한 블록
  (fetch 뒤 merge_ready 프로브)만 접붙인 것이고, 합성될 때 base는 프로젝트
  레이어의 improv-worker(verify 게이트 포함)로 풀린다.
  `tests/test_improv_worker_remote.py`가 이 경계를 못박는다.

## 일감의 정본은 beads다

- 세션이 한 회차를 쓸 일, 다른 세션·회차로 넘어갈 일은 이슈로 존재한다. 호출은
  항상 `claunch beads <bd 인자>` — 워크트리에서도 저장소 루트의 보드 하나를 쓴다
  (보드의 저장소는 데이터베이스이고, 이 저장소의 보드는 embedded 라
  `.beads/embeddeddolt/` 다. shared-server 보드면 이 머신의 서버 안에 있다.
  `claunch beads where` 가 그 위치를 알려 준다).
- **`.beads/issues.jsonl`을 직접 고치는 것은 금지다.** 보드의 실체는
  데이터베이스이고 jsonl은 그것을 내보낸 산출물이다. 손으로 쓴 줄은 DB에
  들어가지 않는다. 다음에 어느 세션이든 `bd export -o .beads/issues.jsonl`을
  돌리면 DB 내용이 그 파일을 덮어쓰고, 손으로 쓴 내용은 에러도 경고도 없이
  사라진다. Edit·Write·`sed -i`·리다이렉션 어느 것으로도 그 파일에 쓰지 않는다. 이 저장소는 그 파일을 git에 추적하지 않는다
  (`.beads/.gitignore`) — 디스크의 사본은 데몬과 세션이 보드를 쓸
  때마다 갱신되는 로컬 내보내기이고, `git add -f`로 다시 추적에 올리지 않는다.
- 누가 만들고 누가 상태를 옮기는지는 워크플로 정본(improv-worker/leader/mid의
  intake에 있는 「beads(br) 규칙 — 공통」 절)이 말한다. 여기에 다시 적지 않는다 —
  두 자리에 적으면 갈린다.
- 데몬도 보드를 쓴다(`src/claude_launcher/daemon/beads.py`) — 에이전트가 자리에
  없는 네 순간만. (1) 생성: task를 가진 세션(new-session, 웹 폼, spawn)에 이슈를
  만들어 assignee로 배정하고 오프닝에 `issue: <id>`를 실어 준다. 요청이 기존
  이슈를 말하면(`--issue`/`issue` 필드/task의 `issue: <id>`, 위저드·웹 폼의
  Board 라디오) 새로 만들지 않고 `beads.adoption`이 소유권을 판정한다 — 비었거나
  이미 그 세션 것이거나 붙잡던 세션이 종료됐으면 assignee로 지정(take), 살아 있는
  세션이 붙잡고 있으면 assignee를 손대지 않고 참가만 시킨다(join: JOINED 코멘트
  + 오프닝에 "너는 assignee가 아니다" + 공유 메시가 있으면 보유 세션에 fyi).
  `issue` 필드(Board, `--issue`, spawn, 편입된 v2 입력)로 준 id가 보드에 없다고
  확인되면(오타, 다른 보드의 id) 그 세션은 실행되지 않는다(`beads.IssueNotOnBoard`).
  생성·spawn 응답은 이 확인 전에 나가므로(claunch-6qhv4) 세션은 failed 기록과 그
  사유로 남고, 부모 에이전트에게 통지된다. 400 거절은 `wait: true`로 요청한 생성에서만
  난다. task·context 산문에서 읽은 참조는 거절하지 않는다. 보드를 쓸 수 없으면(br 없음, 보드
  없음, `beads_auto_issue` off) 거절하지 않고 이슈 없이 시작하며, 응답의
  `beads`(`input_issue`, `settled: false`, `why`)와 오프닝 한 줄에 이유를 남긴다 —
  이 보고는 `issue` 필드로 준 id에만 낸다(산문 참조는 보고하지 않는다).
  무이슈 답은 둘로 갈린다 — 둘 다 아무것도 만들지 않지만 오프닝에 남기는 안내가
  다르다: `--no-issue`(웹 폼의 "No issue — wait for my instructions", 바디
  `beads: false` 또는 `"none"`)면 보드를 뒤지지 말라고 오프닝에 적고(NONE_WAIT),
  `--no-issue-auto`(웹 폼의 "No issue — it picks its own off the board", 바디
  `beads: "none-auto"`)면 보드에서 스스로 골라 잡으라고 적는다(NONE_AUTO). 두 답
  모두 오프닝 task에 `no issue:`로 시작하는 줄이 붙는다(`daemon/beads.compose_none_note`,
  `daemon/api.py`) — 그 줄이 없다는 것은 무이슈 지시였다는 뜻이 아니라 이슈가 서지
  못했다는 뜻이다.
  기존 이슈를 고르는 답에서 이슈를 비워 두면(웹 폼·위저드의 Existing issue에
  선택 없음, `--issue-pending`, spawn의 `issue_pending`, 바디 `beads:
  "existing-pending"`) 세 번째 무생성 답이다(ISSUE_PENDING, claunch-5p2j4):
  아무것도 만들거나 배정하지 않고 v2 런의 `inputs.issue`는 비워 두며, 오프닝에
  `start issue pending:`으로 시작하는 줄을 붙인다 — 세션은 사용자나 부모가 id를
  알려 줄 때까지 기다렸다가 `flow_input`으로 시작 입력을 채우고 그 이슈를 잡는다.
  이 답은 `issue`·`issue_text`·태스크 안의 `issue: <id>`와 함께 오면 400이다.
  새로 만드는 쪽에서는 그 이슈의 본문을 오프닝 태스크와 따로 쓸 수 있다
  (`--issue-text`/바디 `issue_text`, 위저드의 Issue text 행, 웹 폼의 같은 이름
  textarea, MCP spawn의 `issue_text`) — 첫 줄이 제목, 전체가 목표가 되고 세션은
  오프닝에서 "그 기록을 가서 읽어라"는 안내를 받는다; 비우면 지금까지대로 태스크에서
  민팅한다. 세 답은 서로 배타적이라 `issue_text`가 `issue`/`beads:false`/
  `beads:"none-auto"`/태스크 안의 `issue: <id>`와 함께 오면 400으로 거절한다
  (`beads.check_request`) — 조용히 하나를 버리지 않는다.
  생성 폼이 채우는 후보 목록은 `GET /api/beads/candidates`이고, 각 줄이 그
  판정(take인가 join인가, 누가 붙잡고 있는가)을 미리 싣는다. (2) kill:
  활성 이슈를 쥔 세션은 바로 죽이지 않고 정리 요청 블록을 타이핑한 뒤 그 턴이
  끝나기(또는 유예 `beads_winddown_grace`초)를 기다렸다가 종료한다 — 두 번째
  kill이나 `--force`는 즉시. (3) exit: 어떤 이유로든 프로세스가 사라지면 그
  세션이 in_progress로 쥐고 있던 이슈는 `SESSION ENDED` 코멘트와 함께 open으로
  돌아가고, 데몬이 만들었는데 손도 안 댄 자리표시 이슈는 닫힌다. hold·pause·
  실패(failed)로 끝난 프로세스는 예외다 — 이슈는 in_progress로 남고, 그
  기록이 kill·archive·remove로 종료될 때 같은 정리가 돈다(claunch-ijot0).
  데몬 재기동은 exit가 아니라서 아무것도 쓸지 않는다. (4) 보류 해제: 시계
  (`daemon/hold_until_clock.py`, 60초)가 모든 보드에서 `HOLD-UNTIL: <이슈>
  merged @ <tip> — <이유>` 마커를 읽고, 선행 이슈가 `merged <hash>`로 닫혔으면
  작성 주체 `claunch-daemon`으로 `CLEARED: hold @ <tip> — ...`를 한 번 쓴 뒤
  마커를 건 세션에(살아 있지 않으면 상위, 그것도 없으면 사용자 스레드의 알림
  카드) 알린다. 병합 없이 닫히면 해제하지 않고 `PREREQ CLOSED UNMERGED @ <tip>`
  코멘트와 알림만 남긴다. 일반 `HOLD:`는 해제하지 않고, 담당자 세션을 깨우거나
  새 회차를 시작하지도 않는다. 알린 해제는 `<데몬 디렉터리>/hold-until-notified.jsonl`에
  기록되어 재시작 뒤에도 알림이 두 번 가지 않고, 코멘트만 쓰이고 알림이
  빠진 해제는 알림만 다시 보낸다. 시계가 읽은 이슈의 비교 키와 찾은 보류는
  `<데몬 디렉터리>/hold-until-scan.json`에 저장되어 재시작 뒤 바뀐 이슈만 다시
  읽는다(해제 판정은 저장값이 아니라 매 주기 목록으로 한다). 해제 판독의 정본은
  `src/claude_launcher/hold_until.py`이고 settle-ready 게이트가 같은 함수를
  쓴다. 웹 Beads의 「보류된 착지」 탭(`GET /api/beads/held-landings`)이 해제되지
  않은 보류와 상태(대기·해제 가능·미병합·알림 미전송)를 보여 준다. 한계: 코멘트의
  `author`는 `--actor`로 지정할 수 있어 그 필드를 위조하면 데몬 해제로 읽힌다.
  설정 키는 `daemon.hold_until_clock` / `hold_until_interval`, 앞의 세 순간은
  `daemon.beads_auto_issue` / `beads_winddown` / `beads_winddown_grace`
  (store.DAEMON_DEFAULTS). 웹 UI의
  Beads 탭과 세션 레일의 Beads 블록이 이 매치(링크·assignee·created_by·task의
  `issue:` 참조)를 그대로 보여 준다.

## 데몬 재기동·정지는 사용자의 명령이다 — 에이전트는 직접 실행할 권한이 없다

- `claunch daemon restart`와 `claunch daemon stop`은 데몬에 붙은 모든 터미널과
  관리 세션을 함께 내린다. 그래서 이 두 명령은 사용자(운영자)만 실행한다.
  **에이전트 세션은 이 명령을 직접 실행할 권한이 없다.** README, `--help`,
  다른 `claunch` 명령이 출력하는 힌트("restart the daemon to apply" 등)에서
  이 명령을 보더라도 실행하지 않고 사용자에게 재기동을 요청한다.
- CLI는 관리 세션 셸의 `restart`를 오류와 함께 거부한다. 데몬의 RestartClock이
  관리 세션 범위에서 실행하는 워크플로 재기동은 웹 UI 승인 게이트로 전달된다
  (`daemon/restart_gate.py`). CLI는 관리 세션 셸의 `stop`과 `start`도 오류와
  함께 거부하고(종료 코드 3, `cli_sessions._session_refusal`) 아무것도
  내리거나 올리지 않는다. 승인 게이트는 없다. 근거는 2026-12-17의 사고다
  (claunch-5hjjt): 세션이 `claunch spawn --task "..."`에 넣은 금지 문구의
  백틱 구간이 셸의 명령 치환으로 실행되어 `stop`이 데몬과 관리 세션 37개를
  내렸다. 백틱·`$`가 든 본문은 `--task-file`이나 MCP `spawn`으로 넘긴다.
- 워크플로에서 허용되는 유일한 경로는 스텝의 `restart:` 스크립트다(이 저장소는
  `tools/restart_live.*`). 그 스크립트는 데몬의 RestartClock이 실행하며,
  에이전트의 셸에서 실행하는 것이 아니다.
- 게이트는 CLI에서만 강제되고 데몬은 호출자를 구분하지 않는다(사용자 결정:
  사용자 셸의 즉시 실행을 유지한다). 그래서 기술적으로 열려 있는 우회 경로가
  있다 — `CLAUNCH_SESSION`을 지우고 실행, 토큰으로
  `/api/daemon/shutdown`·`/api/daemon/restart` 직접 호출, 스크립트로 감싸서
  실행. **이 경로들도 에이전트에게는 똑같이 금지다.** 열려 있다는 사실이
  권한이 있다는 뜻이 아니다. 재기동이 필요하면 사용자에게 요청한다.

## 중간 파일은 세션별 경로에 쓴다 — `/tmp`는 이 머신 전역이다

- Git Bash의 `/tmp`는 이 저장소 전용도, 세션 전용도 아니다. `cygpath -w /tmp`가
  `C:/Users/<user>/AppData/Local/Temp`를 내고 `$TEMP`·`$TMP`도 같은 곳을 가리킨다
  — **머신 전역 한 디렉터리**다. 이 머신에서는 세션이 스무 개 넘게 동시에 도는
  일이 흔하고, 서로 다른 워크트리에 서 있어도 `/tmp`는 하나다.
- 그래서 두 세션이 같은 파일 이름을 쓰면 **말없이 덮인다.** 에러도 경고도 없고,
  읽은 쪽은 남의 내용을 자기 것으로 읽는다. 잃는 것이 파일이 아니라 **근거**라서
  비싸다: 덮인 값 위에 낸 판정은 그럴듯하게 틀리고, 원인을 엉뚱한 데서 찾는다.
- 실제로 일어났다(2026-08-26, mesh-0824). 한 세션이 `/tmp/mine.txt`에 자기 변경
  파일 목록을 써 두고 다음 명령에서 읽었는데 내용이 남의 8줄로 바뀌어 있었고,
  그 위에서 낸 첫 교집합이 「자기가 만진 적도 없는 워크플로 yaml」이었다. 다른
  세션이 라운드 15에서 쓴 `/tmp/old.txt`·`/tmp/new.txt`는 지금도 그 자리에
  남아 있고, 무관한 세션에서 그대로 읽힌다 — 그 측정은 결과적으로 맞았지만
  덮이지 않은 것이 운이었을 뿐 방어는 아니었다.
- 규칙:
  - `/tmp/<고정이름>`을 쓰지 않는다. 데몬이 세션마다 만들어 환경변수
    `CLAUNCH_SCRATCH`로 내보내는 디렉터리에 쓴다
    (`<런처 홈>/daemon/sessions/<세션>/scratch`, `daemon/paths.session_scratch_dir`).
    경로가 세션 이름에서 나오므로 두 세션이 같은 자리를 잡는 일이 없고,
    세션이 시작되기 전에 이미 만들어져 있다. 하네스가 따로 주는 스크래치패드가
    있으면 그쪽도 같은 용도다.
  - 굳이 `/tmp`를 써야 하면 파일 이름에 세션을 넣는다: `/tmp/$CLAUNCH_SESSION-...`.
  - 테스트 산출물 중 pytest basetemp 밖의 것(브라우저 프로필, playwright 리포트,
    node 테스트 출력)은 `$CLAUNCH_TEST_DIR`(테스트 산출물 루트의 세션별 하위
    디렉터리, kill/아카이브 시 데몬이 회수)에 쓴다. 루트는 `daemon.test_output_dir`
    설정으로 명시한다(미설정 시 Windows `C:/t`, POSIX `<런처 홈>/basetemp`).
  - 저장소가 실행하는 파일에 고정 이름 `/tmp/<이름>`이 들어오면
    `uv run --no-sync python tools/check_tmp_paths.py`가 거절한다
    (대상: `tools/`, `src/claude_launcher/`의 스크립트와 워크플로의 명령 줄).
    산문은 검사 대상에서 빠진다 — 이 절이 그 형태를 인용하고 있고, 사고의
    기록을 위반으로 보고하는 검사는 기록을 지우는 것으로 응답된다.
  - 자기 워크트리 안에 임시 파일을 쏟지 않는다. 충돌은 피하지만 트리를 더럽혀
    미커밋 변경을 근거로 삼는 판정(preflight·스윕 대조군)을 오염시킨다.
  - 스윕이 도는 동안(`claunch window` 상태가 sweep 보유) 스윕의 basetemp
    (`<런처 홈>/basetemp/<세션>-<job>w`)와 다른 세션의 basetemp를 지우지 않는다.
    정리는 스윕이 비어 있는 구간에, 사용자 승인 범위(claunch-zrpa4)에서만 한다.
    pytest는 explicit basetemp 안의 테스트 디렉터리가 사라지면 `FileNotFoundError`로
    실패한다. 지운 주체는 `tools/changed_tests.py`의 `prune_basetemps`였다
    (claunch-sav1d): 이름 순서로 오래된 것부터 지우면서 살아 있는 실행을 가리지
    않았고, 트레인은 `CLAUNCH_SESSION`이 없어 `worker` 네임스페이스를 공유했다.
    두 규칙으로 고정한다 — 트레인 basetemp는 `train-<tid>` 네임스페이스를 쓰고,
    프루너는 mtime이 최근인 디렉터리와 `popen-gw*`가 살아 있는 디렉터리를 건너뛴다.
    데몬 리퍼는 지울 때마다 `basetemp-history.jsonl`에 남기므로, 이력 없는 소실은
    프루너가 지운 것이다.
  - **이미 `/tmp`를 왕복시킨 측정이 있으면 다시 잰다.** 값이 맞았는지가 아니라
    근거가 섰는지가 문제다.
  - 손으로 친 재현 스크립트는 `uv run --no-sync python tools/isolated_home.py --
    python <스크립트>`로 띄운다. 런처 홈·시드·`CLAUDE_CONFIG_DIR`를
    `$CLAUNCH_SCRATCH` 아래 임시 디렉터리로 돌리고 데몬 인스턴스 변수 여섯 개를
    지우며 `CLAUNCH_TEST_REAL_HOMES`를 세우므로, 실제 홈이나 설정 파일로
    해석되는 순간 `config.RealHomeInTest`로 멈춘다 — `store.save()`를 부르는
    재현이 실제 `~/.claude-launcher/.claunch.yaml`을 덮은 사고(claunch-wo1zj)가
    그 자리였다. pytest 안의 같은 격리는 `tests/conftest.py`의 autouse `home`
    픽스처가 맡는다.

## 테스트 계층 — T0·T1은 느린 꼬리를 제외하고 T2는 browser 하네스를 뺀 전체를 실행한다

**정책 전문은 prompt pack `test-policy`에 있다.** 계층 정의, 느린 꼬리 마커 규칙,
실행 모드, 표본 비율, 브라우저 하네스의 기본 skip 성질이 그 팩에 있고, 이 절은
이 저장소에만 해당하는 수치와 상태를 남긴다. 팩이 오프닝에 없으면 `prompt_pack`으로
읽는다.

테스트 규칙은 그 팩 하나가 아니다 — 격리는 `test-isolation`(이 저장소에서는 오프닝에
늘 실린다), pytest가 아닌 명령은 `non-pytest-project`, 산출물 경로는 `common`이
정한다. `test-policy`의 「이 팩이 정하지 않는 것」 절이 그 구분을 담는다.

- **새 워크트리에서는 표적 실행 전에 그 트리의 테스트 환경을 만든다.** `uv sync --extra test --directory <worktree>`로 그 트리의 `.venv`를 채운 뒤 표적 실행을 띄운다. 테스트 환경이 없는 트리에서 `uv run --no-sync`를 먼저 돌리면 의존성 없는 `.venv`가 서고, `changed_tests` 런치가 다른 체크아웃의 pytest를 가리켜 exit 2로 거절된다(claunch-mhgd3).

- 꼬리에 들어가는 테스트(`821da79b` 기준, 전체 수집 11,077건):

  | 원천 마커 | 건수 | 위치 | 상태 |
  |---|---|---|---|
  | `worktree` | 116 | `test_worktree.py` 73, `test_worktree_create_hook.py` 21, `test_worktree_inventory.py` 19, `test_cli_beads.py` 2, `test_migrate_session.py` 1 | 기존 마커 |
  | `slow_shim` | 31 | `test_routing.py` 21, `test_metering.py` 5, `test_routing_dynamic.py` 5 | 기존 마커 |
  | `browser` | 57 | `test_web_topology.py::test_browser_harness` (`BROWSER_CHECKS`) | 신규 마커. Playwright가 없으면 모두 skip |

  합계 204건이고 나머지 10,873건이 T0·T1 대상이다. 소요 시간 근거는 아직 없다.
  `--durations` 데이터가 도착하기 전까지
  위 세 마커 이외의 느린 테스트는 후보로만 두며 마커를 붙이지 않았다.
- T2(`tools/sweep.py`)의 명령은 `-m "not browser"` 하나를 단다(claunch-x221m, 사용자
  결정 d-browser). 표현식의 정본은 `test_tiers.SWEEP_EXPR`이다. 하네스는 착지 후
  `tools/browser_job.py --post-landing`만 판정한다. 근거는 claunch-nn4sa의 측정이다:
  shard 2의 초과분 287–462 s가 하네스 137건이었고, 같은 tip에서 post-landing이 같은
  하네스를 다시 실행했으며, 스윕 4건이 모두 하네스 실패로 failed였다. 스윕 영수증의
  `browser`(`excluded`, `expr`, `judged_by`)가 제외 사실을 적는다. 그래서 green 스윕
  영수증은 하네스에 대한 판정을 담지 않는다. `worktree`·`slow_shim`은 스윕에 남는다.
- `tests/test_test_tiers.py`는 `SOURCE_MARKERS`를 위 표의 세 마커
  (`worktree`, `slow_shim`, `browser`)에 고정한다. 마커를 더하거나 빼려면 이 표와
  테스트를 함께 바꾼다.
- 수정 필요 항목: `worktree.py`나 `routing` 코드를 고친 라운드는 같은 이름의
  테스트 모듈이 대부분 꼬리여서 T0에서 거의 아무것도 실행하지 않는다.
  이 경우 `--with-tail`로 실행하거나 T2 결과를 기다려야 한다. 직접 대응하는
  테스트 모듈을 변경한 경우 꼬리를 유지할지는 정책 결정이 필요하다.
- **하네스를 건드린 회차는 그 실행이 꼬리를 스스로 켠다**(claunch-swoah). 변경
  파일이 `tests/web/`, `src/claude_launcher/web/static/`,
  `tests/test_web_topology.py` 가운데 하나를 지나면 `test_tiers.promotes_tail`이
  참이 되고, `changed_tests.py`가 그 실행의 `-m`을 `LIFTED_EXPR`로 올린다. 조건 목록은
  `test_tiers.HARNESS_PATHS` 한 곳에 있고 `EXPLICIT_GUARDS`의 웹 항목과 같은 쌍을
  반대에서 읽은 것이다.
  - **승격된 sampling 실행은 표본을 유지한다**(claunch-3j2lj.1). 선택의 핵심 테스트는
    다른 sampling 실행과 같이 표본 1차(red면 2차 확장)로 돌고, 선택 안의 꼬리 테스트
    (`test_tiers.PROMOTED_TAIL_EXPR`, `slow_tail and not browser`)는 따로 수집해 1차에
    전부 넣는다. 2차와 그 base 비교도 꼬리를 올린 `-m`으로 돈다. 꼬리 수집이 실패하면
    선택 전체를 꼬리와 함께 한 번 돌리고 키는 `"tail"`이다. 손으로 준 `--with-tail`은
    지금처럼 sampling을 끄고 선택 전체를 돈다. 근거: 2026-11-12~26 표적 실행 시간의
    73%가 승격 실행이었고, 승격 실행 77개의 junit에 표본을 적용한 추정이 테스트 시간
    0.37배였다(claunch-3j2lj.1 ESTIMATE 코멘트).
  - **꼬리를 올린 실행도 `browser`는 돌리지 않는다**(claunch-ry8in). 올린 실행의
    `-m`은 `not browser`(`test_tiers.LIFTED_EXPR`)이고, 승격이 돌리는 것은
    `worktree`·`slow_shim`이다. 하네스의 판정은 이 머신에서 실행마다 바뀌어(15 s
    대기 예산, 원인 미상) 한 번의 실행이 착지 게이트를 정할 수 없다.
    착지 경로는 하네스를 기다리지 않는다(claunch-rq1x6, 사용자 결정 th-19b1e5).
    지연 스윕 job이 스윕 판정 뒤 같은 체크아웃에서 `tools/browser_job.py
    --post-landing`을 돌린다: sweep holder가 없고 window queue가 빈 때 시작하고(대기 상한
    1800 s, 넘으면 하네스 0회로 `cannot_tell`, claunch-1u6u6.3), 착지한 master tip만,
    하네스마다 1회, 재시도 없음, 대기 예산 15000 ms, 전체 시간 상한 3600 s. 시간
    초과로만 실패한 하네스는 게이트가 skip하고 영수증의 `timeout_skipped`에 적히며,
    비교·재확인·통지의 대상이 되지 않는다(2026-11-30 사용자 결정, 아래 브라우저 하네스
    절). 하네스별 직전 측정값(조상 커밋의 착지 후 실행 중 그 하네스를
    passed/failed로 잰 가장 늦은 값)이 통과였다가 실패한
    하네스는 그 하네스만 직전 tip과 이번 tip에서 3회씩 다시 돌려,
    직전 tip이 전부 통과하고 이번 tip이 전부 실패할 때만 `regressed`로 리더에게
    통지된다(claunch-1u6u6.2). 확인되지 않은 것은 `unstable`로 영수증에만 남는다. 그
    하네스를 잰 최근 5개 영수증 중 통지되지 않은 실패가 3개 이상이면 `persistent`로 한
    번 통지된다(claunch-1u6u6.4). 리더의
    handle-regression은 그 결과로 수정 이슈를 열지 않는다(claunch-kyyyf — 판정이
    실행마다 바뀌는 원인이 미상인 동안, 되돌림은 claunch-ayxtq). 체크아웃의
    `browser_job.py`에 `--post-landing`이 없는 옛 SHA의 job은 `skipped`로 기록된다.
    `merge_ready`의 exit 6과 `--browser-skip`은
    없어졌고, improv-worker-v2의 `browser-job`·`browser-skip-gate` 노드도 없다.
    착지 후 실행은 이 tip의 격리 목록 `tests/web/browser_quarantine.json`(하네스 →
    조사 이슈·근거, claunch-s2vtp)에 오른 하네스를 돌리지 않는다. 손으로 돌리는 반복
    판정(옵션 없는 `browser_job.py`)은 base와 tip이 모두 올린 하네스만 빼고, 그
    영수증은 착지 판정에 쓰이지 않는다.
    규칙 전문은
    `test-policy` 팩의 「브라우저 하네스는 착지 게이트를 정하지 않는다」 절이다. 아래 claunch-swoah 이력의
    「하네스가 표적 실행에서 돈다」는 서술은 이 변경 전의 것이다.
  - 예외는 **마커가 아니라 선택 규칙**이 만든다. `SOURCE_MARKERS`는 그대로이고
    `browser`는 여전히 꼬리다. 회차 2(claunch-q72iy)가 그 실측이다: 표적 1123
    green 인데 손댄 하네스는 빨갰고, 그 회차는 `NODE_PATH`를 세워 손으로 메꿨다.
  - 비용은 `-m`이 전역이라 선택 전체의 꼬리다. 수는 **하네스 수에 딸려 움직이므로
    여기에 박지 않는다** — 이 회차 하나에서도 master 가 하네스를 두 번 더해 86 → 89
    로 갔고, 박아 둔 수치는 그때마다 낡았다(두 번 고쳤고 세 번째에 규칙으로 바꿨다).
    읽는 법: 선택의 꼬리 건수는 `tests/test_web_topology.py` 하나면 하네스 수와
    같고, `app.js` 가 끄는 30개 모듈이면 하네스 수 + 5(다른 모듈의 느린 시험)다.
    웹 표면을 안 건드린 회차는 0건이다. 자기 실행의 실제 값은 영수증의
    `tail_counts` 에서 읽는다 — 그것이 이 산문 대신 재는 자리다.
  - 영수증이 그 사실을 스스로 싣는다: `tail_excluded`(이번 실행이 꼬리를
    뺐는가)와 `tail_counts`(선택 안의 꼬리 건수, 수집만 해서 센다). `tail_counts`
    가 `null` 이면 **모름**이고 0 과 다르다 — `r[...]`를 0 으로 접지 않는다.
  - `tail_reason` 은 **어느 문으로 들어왔는가**를 적는다: `"full"` / `"--with-tail"`
    / `"harness"` / `null`(뺐다). 손으로 켠 실행과 게이트가 승격한 실행을 나중에
    구분할 수 없으면 `tail_excluded: false` 만으로는 「누가 결정했는가」가 사라진다.
    네 갈래는 `changed_tests.tail_reason_for` 한 곳에 있고 `full` > `--with-tail` >
    `harness` > `null` 순서다.
  - 계수기는 `<repo>` 안에서 pytest 를 띄우므로 **그 트리를 건드리지 않는다**:
    `PYTHONDONTWRITEBYTECODE=1` 을 세운다. collection 이 모듈을 import 하면
    `__pycache__` 가 생기고, `.gitignore` 가 그것을 가리지 않는 저장소에서는
    **영수증 키의 트리 해시가 계측 중에 움직인다**(실측: 영수증은 `94b92b1d` 로
    접혔는데 계측 뒤 트리는 `fc46dde0` — 시험 37건이 빨개져 드러났다).
  - 표적 영수증 키가 꼬리 축을 갖는다: partial `""`, partial+tail `"tail"`,
    `full` `"full"`(꼬리를 내포하므로 안 움직인다), sampling `"sampling:0.3"`,
    하네스 승격 sampling `"sampling:0.3+tail"`(표본 실행이라 `"tail"` 실행의 판정으로
    쓰이지 않는다), `--with-tail` sampling `"tail"`(sampling을 끄고 선택 전체를 돈다).
    승격 sampling의 조회는 자기 키가 없을 때 `"tail"` 영수증도 읽는다 — 선택 전체와
    꼬리를 돈 green은 그 표본과 꼬리를 포함한다. 영수증의 `reuse.selection`은 파일
    이름의 variant로 기록되고(꼬리 수집이 실패해 선택 전체를 돈 승격 sampling 실행은
    `"tail"`), 조회는 찾은 영수증의 variant로 비교한다(`changed_tests.rekey`). 그래서
    `--with-tail`·승격 partial의 green과 그 폴백 영수증이 서로를 재사용한다.
    규칙은 `changed_tests.receipt_variant` 한 곳이다(claunch-3j2lj.1).
  - `count_tail_tests`의 수집 명령에 `-q`를 **두 번 넣지 않는다**. pytest는
    `-q`가 둘이면 `tests/test_x.py: 86` 형식으로 바꾸고 `collected` 낱말이 없어
    파싱이 「모름」이 된다. 그리고 `86/382 tests collected`의 꼬리는 앞 숫자다.

## T0·T1의 실행 모드 — sampling | partial | full

**정책 전문은 prompt pack `test-policy`에 있다** — 모드 셋의 실행 범위, 모드를 정하는
순서(`명령줄 인자` → `CLAUNCH_TEST_MODE` → `CI` → 기본 `sampling`), 표본 비율과 시드,
영수증 키의 모드 축. 이 절은 이 저장소의 선언 파일만 가리킨다.

- 테스트 트리 선언: `tests/test_tree.yaml`(형식: `src/claude_launcher/test_tree.py`).
  지금 선언은 게이트 자신의 테스트(`test_changed_tests.py` 등, 노드 `test-gates`)를
  `critical`로 두고, `when_changed`로 그 적용을 게이트 코드(`tools/changed_tests.py`,
  `tools/merge_ready.py`, `src/claude_launcher/test_tree.py` 등)와 그 테스트 모듈을
  바꾼 실행으로 한정한다(claunch-hnv43). 다른 실행에서 이 모듈들은 `normal`로 표본을
  뽑고 예산 선택에 들어간다.
- 마커 목록과 `-m` 표현식의 정본: `src/claude_launcher/test_tiers.py`.
- 표적 영수증의 `changed_paths`·`selection_rules`·`module_seconds`(claunch-va4j5)의
  뜻은 팩에 있다. 이 저장소의 크기 실측(최근 master 머지 중 선택 300–531모듈인 12건):
  세 필드가 영수증을 74–138% 늘린다. `selection_rules`가 모듈당 약 60바이트,
  `module_seconds`가 약 43바이트다.
- red 실행의 base 비교는 실패한 id만 base에서 돌린다(claunch-3j2lj.2). 규칙과
  영수증 필드 `base_scope`의 뜻은 팩에 있다. 이 저장소의 사전 측정(영수증 29건, base
  커밋 4개)에서 판정 차이는 0건이었고, base 실행은 634–1,293 s에서 6–14 s로 줄었다.
- sampling·partial 표적 실행은 시간 예산(기본 300 s, `--budget`·`CLAUNCH_TEST_BUDGET`)
  안에서 돈다(claunch-hnv43). 예산에 들어가지 않는 모듈은 실행하지 않고, 실패 없이
  예산이 끝난 실행은 exit 2 `cannot_tell`로 기록된다. 그 실행은 green이 아니며 착지를
  막지 않는다. 규칙 전문은 팩의 「시간 예산」 절이다. 이 저장소의 수치:
  - 예측의 기본값(테스트당 0.25 s, 모듈 13 s)은 스윕 `d289da65b` junit(9,837건,
    모듈 410개)의 테스트 평균 0.222 s와 모듈 p90 12.9 s에서 정했다. 단계마다 더하는
    고정 비용 15 s는 green 표적 영수증 416건의 (벽시계 − 모듈 시간 합/워커 수)
    중앙값 6.6 s, p90 24.5 s에서 정했다.
  - 그 실행에서 `critical`인 모듈은 예산과 무관하게 돈다. 최근 영수증 600건에서
    `critical` 모듈을 6개 이상 실은 61건의 `critical` 시간 합 중앙값은 179.7 s다
    (`test_changed_tests.py` 중앙값 76.5 s, `test_merge_ready.py` 67.5 s). 이 수치는
    `when_changed` 도입 전의 것이다. 도입 뒤에는 게이트 코드를 바꾸지 않은 실행에서
    `test-gates` 모듈이 `critical`이 아니다. 게이트 코드를 바꾼 넓은 선택은 워커 1개로
    돌 때 `critical` 모듈만으로 예산을 넘을 수 있고, 그 실행은 `cannot_tell`로 끝난다.
  - 최근 영수증 200건에 자기 `module_seconds`로 선택을 다시 맞춘 결과: 벽시계
    300 s 초과 49건, 예산이 모듈을 뺀 것 55건, 맞춘 뒤 예측 최댓값 513.5 s(남은
    모듈이 `critical`뿐인 실행).
  - 영수증 키: 예산이 모듈을 빼거나 실행을 끊은 영수증은 `+budget`이 붙은 키
    (`sampling:0.25+budget`, partial은 `budget`)에 기록되고 예산을 쓰는 조회만 읽는다.

## 브라우저 하네스는 playwright를 찾지 못하면 skip된다

**정책 전문은 prompt pack `test-policy`에 있다** — 왜 skip이 게이트를 눈멀게 하는지,
게이트가 playwright를 찾는 순서, 워밍업·재실행·프로세스 상한. 이 절은 이 저장소의
실측 이력만 남긴다.

- `tests/web/*_browser.cjs` 하네스(`tests/test_web_topology.py`의 `BROWSER_CHECKS`가
  선언하는 것)는 `test_browser_harness`가 playwright를 찾을 때만 실행된다. 이 저장소에는
  `package.json`도 `node_modules`도 없으므로, 아래 탐색이 아무것도 찾지 못하면 그
  하네스는 전부 `pytest.skip`이고 그 실행의 초록에는 그 결과가 들어 있지 않다.
  **개수를 여기 적지 않는다** — 하네스를 더할 때마다 바뀌고, 그 값을 재는 게이트가
  없어 낡은 채로 남는다. 세려면 `BROWSER_CHECKS`를 직접 센다.
- 게이트의 탐색 순서(`find_playwright_dir`, claunch-pti7f): `NODE_PATH`의 항목 →
  `npm root -g` → npx 캐시 `~/.npm/_npx/<해시>/node_modules`(최근 것부터). 찾은
  디렉터리를 `harness_env`가 `NODE_PATH` 앞에 붙여 게이트 검사
  (`require.resolve('playwright')`)와 하네스에 넘긴다. 그래서 전역 설치나 npx 캐시가
  있으면 `NODE_PATH` 없이 열린다(이 머신에는 npx 캐시에 1.64.1이 있다). 특정 설치를
  쓰려면 그 경로를 `NODE_PATH`로 준다.

  ```
  npm i -g playwright
  uv run --no-sync pytest tests/test_web_topology.py -k browser_harness
  ```

  Chromium은 `~/.cache/ms-playwright`에 있는 것을 쓰고, 없으면
  `npx playwright install chromium`이 받는다.
- `CLAUNCH_PLAYWRIGHT`(하네스 여럿이 `require(process.env.CLAUNCH_PLAYWRIGHT ||
  'playwright')`로 playwright를 찾고, `docs/search-anything.md`가 안내하는 변수)는 게이트의
  탐색에 들어가지 않는다. 이 변수만 주고 위 세 자리에 playwright가 없으면 하네스 자신은
  playwright를 찾지만 테스트는 skip된다(실측: 같은 경로를 이 변수로만 주면 게이트 검사는
  `Cannot find module 'playwright'`로 exit 1, 하네스의 `require`는 exit 0).
- 이 머신(WSL2)의 headless Chromium은 페이지에 첫 프레임을 늦게 주는 일이 있다(10회 중
  9회 3 ms 미만, 1회 51.4 s, claunch-0uwor.1.2. 원인 미상). 그래서 게이트는 하네스 전에
  빈 페이지의 첫 프레임을 최대 15 s 기다리고(pytest 프로세스당 1회), 오지 않으면
  `browser frames unavailable within 15s (host rAF starvation)`로 skip한다(2026-11-30
  이전의 상한은 120 s).
- **시간 초과로만 실패한 하네스는 skip한다**(2026-11-30 사용자 결정). 같은 트리의 같은
  하네스가 한 실행에서는 4 s에 통과하고 다른 실행에서는 30 s 대기에서 시간 초과로
  끝났고, Firefox에서도 같았다. 원인 미상이다. 그래서 이 머신에서 시간 초과는 판정
  불가이고 실패로 세지 않는다. 규칙은 `test_web_topology.timeout_skip` 한 곳이다:
  종료 코드가 0이 아니고 출력에 `AssertionError`가 없으며 `Timeout <n>ms exceeded`,
  `host rAF starvation`, `process tree killed` 중 하나가 있으면 skip이다
  (`browser_outcome` `timeout_skipped`, 프레임 없음은 `no_frames`). `AssertionError`가
  있으면 시간 초과와 함께 있어도 실패다. 기본 15000 ms 예산으로 한 번만 돌고 재실행은
  없다. `CLAUNCH_HARNESS_RETRIES`를 명시하면 그 횟수만큼 120000 ms 예산으로 다시
  돈다(`tools/browser_job.py`는 0).
- 첫 프레임 대기의 이력: 종전의 대기는 하네스와 다른 브라우저에서 돌아 하네스의
  프레임을 보장하지 않았다.
  2026-11-23 측정(claunch-0azlx, `chrome-headless-shell` 1248): 새 브라우저의 첫
  페이지는 5회 중 3회 첫 프레임이 94~102 s 늦었고, 오기 시작한 뒤에는 이어졌다.
  실행 플래그(`--disable-gpu`, `--disable-gpu-compositing`, `--in-process-gpu`,
  `channel: 'chromium'`)는 이 지연을 없애지 못했다. 그 동안 timelinecursor는 단독
  10회가 모두 실패했다. 그래서 게이트는 그 대기를 하네스와 같은 브라우저에서 한다:
  pytest 프로세스마다 `tests/web/browser_server.cjs`로 브라우저 서버를 한 번 띄워
  첫 프레임을 기다리고, 하네스는 `CLAUNCH_BROWSER_WS`로 그 서버에 connect한다
  (`harness_timeout.cjs`가 `chromium.launch`를 connect로 바꾼다). 실측: 서버 첫
  프레임 92.4 s 한 번, 그 뒤 하네스 다섯 번 1.9~17.3 s, 모두 통과. 서버는 pytest가
  쥔 stdin이 닫히면 브라우저를 닫고 끝난다. 그와 별도로 `budgeted()`가 넘기는
  페이지마다 첫 프레임을 `HARNESS_TIMEOUT`까지 기다리고, 오지 않으면
  `host rAF starvation`으로 끝낸다. 게이트는 그 실행을 skip한다
  (`browser_outcome` `no_frames`). 서버 없이 하네스를 손으로
  돌리면 그 대기가 하네스마다 붙는다(이 머신에서 하네스당 최대 ~100 s).
- 하네스 프로세스 상한은 예산에 비례한다(15 s 예산에 60 s, 120 s 예산에 480 s).
  `CLAUNCH_HARNESS_RETRIES`로 재실행을 켜면 재실행을 포함한 하네스 하나의 총 소요는
  600 s다(claunch-pti7f.3). 상한을 넘으면 node와 그 자손을 함께 종료한다 —
  Playwright는 POSIX에서 Chromium을 `detached: true`(별도 프로세스 그룹)로 띄우므로
  node의 그룹만 종료하면 Chromium이 남는다. 종료 절차는 `/proc` 자손 수집 → 그룹
  SIGTERM → 5 s 유예 → 재수집 → starttime이 같은 pid와 그 그룹에 SIGKILL이다. 실측:
  `vmtab_browser.cjs`·`stats_browser.cjs`를 12 s 상한에 걸리게 했을 때 수집한 자손
  6개(chrome-headless-shell 포함)가 종료 뒤 모두 사라졌다. junit 속성
  `browser_outcome`이 `passed`/`failed`/`timeout_skipped`/`no_frames`/`timeout`을
  적는다. `timeout`은 상한이 종료했고 출력에 `AssertionError`가 있어 실패로 남은
  경우만이다.
  `src/claude_launcher/cflow/engine.py`의 `_kill_tree`는 그룹 하나만 종료한다(같은
  누수, claunch-pti7f.3 코멘트).
- 이 목적을 위해 저장소에 `package.json`·lockfile을 들이지 않는다. `npm install`은
  브라우저 바이너리를 받지 않으므로 재현성이 늘지 않고, 파이썬 스위트가 node 툴체인에
  의존하게 된다.
- 켠 상태에서 빨간 하네스는 실제 회귀다. skip은 그 실패를 게이트에 보이지 않게 한다
  (부트 호출을 스트립하는 정규식을 깨져 네 하네스가 빨갰고, 하네스가
  skip되는 동안 아무 게이트도 그것을 보고하지 않았다).
- 선별 `-k browser_harness`가 모으는 것은 하네스 전부에, 이름에 같은 글자가 든
  `test_browser_harnesses_strip_the_real_boot_call`과
  `test_the_browser_harness_keyword_selects_every_harness`를 더한 만큼이다(그 키워드는
  이름의 부분 문자열로 걸리므로 세 테스트를 함께 고른다). **이 수치도 여기 적지
  않는다** — 하네스를 더할 때와 테스트 이름을 바꿀 때 함께 움직인다.
  이 절을 쓴 시점의 실측(2026-10-28, `8c13c594`, 당시 하네스 57건·선별 58건):
  **57 passed / 1 failed** — 실패 1건은 하네스 `spawngate_browser.cjs`이고,
  나머지 하네스 56건과 부트 스트립
  검사가 통과했다. 그러므로 이 수치는 「하네스 57건 중 1건 실패」가 아니다.
- 하네스가 알림 카드를 **손으로 놓는** 경우(`notify(...)` 직접 호출)에는 `booted` 가 선 뒤에
  놓는다. 로딩 중에 올린 알림은 기록 행으로만 가고 카드는 서지 않는다
  종전 `noticeplace_browser.cjs` 는 첫 세션 행을 기다렸는데 그 행은
  `boot()` 완료 전에 그려져 로딩 창에 걸렸고, 배치가 올바른 페이지에서도 8회 중 3회
  실패했다(`0a7d5cac4` 이 고침). 그 간헐 실패가 회차 변경과 무관한
  `PREEXISTING FAILURES` 로 관측된 기록이 있다. 로딩 중 알림 자체를 재는
  `noticeload_browser.cjs` 는 그 규칙을 재는 하네스이므로 이 절의 대상이 아니다.

--- 
Claude Code가 인간처럼 말하도록 만드는 인스트럭션
표준 용어를 사용하세요. 이미 널리 쓰이는 표현이 있는 개념은 새로 만들지 마세요.
비유를 사용하지 마세요. 독자가 의미를 추측해야 하는 표현이 있다면 직접적으로 설명해주세요.
표의 머리글과 분류명에는 “문제”, “현상”, “영향”, “결과”와 같은 중립적인 명사를 사용하세요.
“X이지 Y가 아니다”와 같은 대조적인 문장 구조는 사용하지 마세요.
표의 각 항목에 반드시 숫자나 결론이 포함되어야 하는 것은 아닙니다. 어떤 항목은 단순히 어떤 일이 일어났는지만 설명해도 됩니다.
원인이 밝혀지지 않은 문제는 “원인 미상”이라고 적어주세요.
구어체 표현은 사용하지 마세요.
의인화 표현은 사용하지 마세요.
규칙 1: 표준 용어 사용
너무 길다 / 길이 제한을 넘었는지 → 잘림 / 길이 제한 여부
Ray의 포트가 서로 충돌한다 → 여러 작업에서 Ray가 동일한 포트를 점유함
팔 → 방안/솔루션
길이만을 기준으로 판단한다 → 길이 기반의 휴리스틱 기준선
보상 최적화 → 보상은 개선되었으나 평가 지표는 향상되지 않음
아카이브 → 체크포인트
규칙 2: 용어로서의 비유 사용 금지
혈통 → 기반 모델의 출처
8가지 다른 혈통 → 8개의 서로 다른 기반 모델
크기 차이일 뿐 혈통 차이는 아님 → 기존 구간은 Qwen의 14B, 32B, 72B 모델으로 구성되며, 차이는 기반 모델이 아닌 파라미터 수에서 기인함
이미 절반 공간을 차지함 → 이미 절반 구간을 커버함
문제 인식 기능만 남은 검색기로 변함 → 학습 가치와 무관하게 문제 인식 기능만 남게 됨
선택된 문제들은 훨씬 양호해 보임 → 선택된 문제들의 잘림 비율이 더 낮음
오차 범위 내에 기준선이 포함됨 → 신뢰 구간이 기준선과 겹침
규칙 3: 표의 머리글과 분류명에 중립적 명사 사용
함정 / 대가 및 교훈 → 문제 / 영향
확신도 → 확인 정도
어떻게 했는지 → 실험 설정
다시 샘플링했을 때 중복되는 비율은? → 재샘플링 후 중복률
다양한 값이 존재함 → 값의 종류 수
아직 실행 중임 → 진행 중
꺼야만 하는 스위치 → 꺼야 하는 필터
섹션 상태 태그는 일관성을 유지해야 합니다.
앞서 다음과 같은 표현을 사용했다면:
완료됨
확인됨
기준선 미달
결론 미정
이후에는 다음과 같이 중립적인 상태 태그를 사용하세요:
해결됨
예상치 못한 결과 발견
수정 필요
원하는 결과 획득 실패
규칙 4: “X이지 Y가 아니다”와 같은 대조적 문장 구조 금지
그라디언트 정렬: 노이즈일 뿐 신호가 아님 → 그라디언트 정렬: 세 가지 검사 결과 모두 노이즈 범위 내에 있음
혈통적 다양성은 얻었으나 능력적 다양성은 얻지 못함 → 새로 추가된 모델들은 다양한 기반 모델을 커버하지만 정확도는 기존 구간의 하한선보다 낮음
평가 방식과 실제 사용법이 일치하지 않음 → 평가 기준은 쌍별 비교이나 실제 사용 방식과는 다름
안정성은 성능 저하를 대가로 얻음 → 값의 종류 수가 적은 지표일수록 중복률이 높음
안정적인 지표일수록 유의미한 차이를 찾기 어렵고, 유의미한 차이가 보이는 지표일수록 불안정함 → 중복률과 값의 종류 수는 반비례 관계임
규칙 5: 숫자나 결론이 없는 항목 허용
예시:
대조군은 무작위로 선정된 32개의 문제입니다.
이 내용만으로도 충분하므로 다른 방안이나 대조군과의 관계를 추가로 설명할 필요가 없습니다.
규칙 6: 원인 미상일 경우 “원인 미상”이라고만 기재
앞서 이미 “원인 미상”이라고 명시했다면, 이후에 검증되지 않은 설명을 덧붙이지 마세요.
이 점이 앞서 언급된 현상의 원인일 수 있음 → 이 현상과 잘림 현상 간의 관계는 아직 검증되지 않음
10장 “나중에 메커니즘이 밝혀짐” 이후의 내용은 이미 확인되었으므로 그대로 유지해도 됩니다.
규칙 7: 구어체 표현 금지
압도적인 차이로 승리 → 차이값은 0.030임
측정 정확도가 더 높음 / 더 낮음 → 추정 정밀도가 더 높음 / 낮음
선택 가능한 범위가 매우 좁음 → 후보 범위가 작음
거의 무작위 선택과 다름없음 → 무작위 선택에 가까움
원래부터 차이가 없음 → 실제 차이는 구별 가능한 범위 이하임
무의미한 실행 / 낭비된 자원 → 무효한 실행 / 자원 낭비
공짜로 얻은 것이 아님 → 79 GPU·시간이 필요함
치명적인 문제 → 주요 문제
나중에 결과를 보고 나서야 이런 식으로 나누게 됨 → 이 분할 방식은 결과 관찰 이후에 결정됨
원인은 단순함 → 삭제
예측이 불가능하니 한 단계 물러서기로 함 → 삭제 후 바로 실험 설정으로 넘어감
규칙 8: 의인화 표현 금지
수백에서 수천 번의 샘플링이 필수적임 → 이 신호를 얻기 위해 필요한 샘플링 횟수는 수백에서 수천 번임
제한을 넘으면 불균형이 발생함 → 잘림이 일어날 경우 보상의 분산도가 증가함
24단계 학습 후 0.05만 변동함 → 24단계 학습 후 정확도 변화폭은 0.05임
제한을 더 많이 적용할수록 오히려 안정적임 → 잘림률이 높을수록 보상 분산도가 낮아짐
답변의 질적 수준에 편차가 큼 → 답변 품질에 차이가 큼
---
