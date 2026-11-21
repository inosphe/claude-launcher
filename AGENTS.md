# AGENTS.md — 이 저장소에서 에이전트가 지키는 규칙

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
- 누가 만들고 누가 상태를 옮기는지는 워크플로 정본(improv-worker/leader/mid의
  intake에 있는 「beads(br) 규칙 — 공통」 절)이 말한다. 여기에 다시 적지 않는다 —
  두 자리에 적으면 갈린다.
- 데몬도 보드를 쓴다(`src/claude_launcher/daemon/beads.py`) — 에이전트가 자리에
  없는 세 순간만. (1) 생성: task를 가진 세션(new-session, 웹 폼, spawn)에 이슈를
  만들어 assignee로 배정하고 오프닝에 `issue: <id>`를 실어 준다. 요청이 기존
  이슈를 말하면(`--issue`/`issue` 필드/task의 `issue: <id>`, 위저드·웹 폼의
  Board 라디오) 새로 만들지 않고 `beads.adoption`이 소유권을 판정한다 — 비었거나
  이미 그 세션 것이거나 붙잡던 세션이 종료됐으면 assignee로 지정(take), 살아 있는
  세션이 붙잡고 있으면 assignee를 손대지 않고 참가만 시킨다(join: JOINED 코멘트
  + 오프닝에 "너는 assignee가 아니다" + 공유 메시가 있으면 보유 세션에 fyi).
  `issue` 필드(Board, `--issue`, spawn, 편입된 v2 입력)로 준 id가 보드에 없다고
  확인되면(오타, 다른 보드의 id) 세션을 만들지 않고 400으로 거절한다
  (`beads.IssueNotOnBoard`). task·context 산문에서 읽은 참조는 거절하지 않는다. 보드를 쓸 수 없으면(br 없음, 보드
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
  데몬 재기동은 exit가 아니라서 아무것도 쓸지 않는다. 설정 키는 `daemon.beads_auto_issue` /
  `beads_winddown` / `beads_winddown_grace`(store.DAEMON_DEFAULTS). 웹 UI의
  Beads 탭과 세션 레일의 Beads 블록이 이 매치(링크·assignee·created_by·task의
  `issue:` 참조)를 그대로 보여 준다.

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
    실패한다(claunch-zbu54.1: 스윕 job ca5e348e 원인 미상, 삭제 주체 미기록).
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

<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:46cd31e7 -->
## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for persistent knowledge — do NOT use MEMORY.md files

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/core-concepts/sync-concepts.md for details and anti-patterns.

## Agent Context Profiles

The managed Beads block is task-tracking guidance, not permission to override repository, user, or orchestrator instructions.

- **Conservative (default)**: Use `bd` for task tracking. Do not run git commits, git pushes, or Dolt remote sync unless explicitly asked. At handoff, report changed files, validation, and suggested next commands.
- **Minimal**: Keep tool instruction files as pointers to `bd prime`; use the same conservative git policy unless active instructions say otherwise.
- **Team-maintainer**: Only when the repository explicitly opts in, agents may close beads, run quality gates, commit, and push as part of session close. A current "do not commit" or "do not push" instruction still wins.

## Session Completion

This protocol applies when ending a Beads implementation workflow. It is subordinate to explicit user, repository, and orchestrator instructions.

1. **File issues for remaining work** - Create beads for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **Handle git/sync by active profile**:
   ```bash
   # Conservative/minimal/default: report status and proposed commands; wait for approval.
   git status

   # Team-maintainer opt-in only, unless current instructions forbid it:
   git pull --rebase
   bd dolt push
   git push
   git status
   ```
5. **Hand off** - Summarize changes, validation, issue status, and any blocked sync/commit/push step

**Critical rules:**
- Explicit user or orchestrator instructions override this Beads block.
- Do not commit or push without clear authority from the active profile or the current user request.
- If a required sync or push is blocked, stop and report the exact command and error.
<!-- END BEADS INTEGRATION -->

<!-- BEGIN BEADS CODEX SETUP: generated by bd setup codex -->
## Beads Issue Tracker

Use Beads (`bd`) for durable task tracking in repositories that include it. Use the `beads` skill at `.agents/skills/beads/SKILL.md` (project install) or `~/.agents/skills/beads/SKILL.md` (global install) for Beads workflow guidance, then use the `bd` CLI for issue operations.

### Quick Reference

```bash
bd ready                # Find available work
bd show <id>            # View issue details
bd update <id> --claim  # Claim work
bd close <id>           # Complete work
bd prime                # Refresh Beads context
```

### Rules

- Use `bd` for all task tracking; do not create markdown TODO lists.
- Run `bd prime` when Beads context is missing or stale. Codex 0.129.0+ can load Beads context automatically through native hooks; use `/hooks` to inspect or toggle them.
- Keep persistent project memory in Beads via `bd remember`; do not create ad hoc memory files.

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/core-concepts/sync-concepts.md for details and anti-patterns.
<!-- END BEADS CODEX SETUP -->
