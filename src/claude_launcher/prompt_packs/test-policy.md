---
title: 테스트 정책 — T0·T1·T2 계층과 실행 모드
description: 이 저장소의 테스트를 언제 무엇으로 돌리는가. 계층(T0/T1/T2), 느린 꼬리 마커, sampling/partial/full 실행 모드, 브라우저 하네스의 기본 skip 성질을 정한다. 저장소별 수치와 이력은 저장소 문서에 남는다.
---
## 테스트 정책: 계층과 실행 모드

이 팩은 **언제 무엇을 돌리는가**를 정한다. 저장소별 수치(하네스 개수, 수집 건수,
꼬리에 든 테스트의 위치)는 그 저장소의 `CLAUDE.md`/`AGENTS.md`에 있고 여기로
옮기지 않는다 — 이 팩은 저장소 사이에서 이식되는 규칙만 담는다.

**읽는 자리**: cflow의 테스트 단계(`improv-worker-v2`의 `targeted-test`,
`improv-work-v2`의 `implement`)가 이 팩을 `prompt_pack`으로 읽는다. 오프닝에
실려 있지 않으면 그 이름으로 읽어라. 폼에서 기본 체크되지는 않는다
(`check_default`를 선언하지 않았다) — 테스트를 쓰거나 돌리는 세션에만 필요하고,
모든 세션의 오프닝을 이 정책으로 채우면 다른 일을 하는 세션의 컨텍스트만 먹는다.

### 이 팩이 정하지 않는 것 — 다른 팩을 보라

테스트에 관한 규칙은 이 팩 하나가 아니다. 아래는 이 팩의 범위 밖이고, 해당하는
상황이면 그 팩을 `prompt_pack`으로 읽어라(사용자 요청을 기다리지 않는다):

| 팩 | 언제 읽나 | 다루는 것 |
|---|---|---|
| `test-isolation` | 테스트가 홈·설정 파일·데몬 인스턴스에 닿을 때. 이 저장소에서는 오프닝에 이미 실려 있다 | 실제 `~/.claude-launcher`에 쓰지 않기, `home` fixture 이름 재정의 금지, 서브프로세스 env, `tools/isolated_home.py` |
| `non-pytest-project` | 저장소가 pytest가 아닌 명령(npm, cargo, go, make, 스크립트)으로 테스트할 때 | 그 명령을 측정 창 안에서 실행하는 절차 |
| `common` | 항상 오프닝에 있다 | 테스트 산출물 경로(`$CLAUNCH_TEST_DIR`)와 basetemp 밖 산출물 규칙 |

이 저장소처럼 pytest를 쓰는 곳에서는 `test-isolation`이 늘 함께 와 있으므로
따로 읽을 일이 드물다. **pytest가 아닌 저장소에 이 팩을 들여왔다면
`non-pytest-project`를 반드시 함께 읽어라** — 이 팩은 pytest 기준으로 쓰였고,
측정 창을 잡는 절차는 그 팩이 정한다.

### 세 계층 — T0·T1은 느린 꼬리를 제외하고, T2는 전부 실행한다

| 계층 | 시점 | 명령 | 느린 꼬리 |
|---|---|---|---|
| T0 | 작업 중 | `tools/changed_tests.py` (변경 표적) | 제외 |
| T1 | 머지 전 프리뷰 | `tools/preview_land.py`가 병합 트리에서 실행하는 `tools/changed_tests.py` | 제외 |
| T2 | 머지 후 | `tools/sweep.py`의 `pytest tests` (`-m` 없음) | 포함 |

T0와 T1은 선택 규칙이 같고 실행 위치만 다르다. 워커는 **T0만** 돌린다 —
전체 스위트는 리더의 지속 큐가 머지 뒤에 격리된 스냅샷 워크트리에서 돌린다.

### 느린 꼬리 — 마커 하나로 정의한다

- 마커 이름은 `slow_tail`이다. **테스트에 직접 쓰지 않는다.**
- `tests/conftest.py`의 `pytest_collection_modifyitems`가 원천 마커
  `worktree`, `slow_shim`, `browser` 중 하나를 가진 테스트에 `slow_tail`을 붙인다.
- 마커 목록과 `-m` 표현식은 `src/claude_launcher/test_tiers.py`가 한 곳에서 정한다.
- T0·T1의 차이는 `-m "not slow_tail"` 한 줄이다. 꼬리가 필요하면
  `tools/changed_tests.py --with-tail`로 포함해 실행한다. 꼬리를 올린 실행
  (`--with-tail`, 하네스 승격, `full`)도 `-m "not browser"`를 단다 — 꼬리 가운데
  `worktree`·`slow_shim`만 돌고 `browser`는 아래 별도 job으로 간다.
- 누락이 없다는 확인은 `tests/test_test_tiers.py`가 한다: 수집된 모든 테스트가
  `slow_tail`과 `not slow_tail` 중 정확히 하나에 속하고, 원천 마커를 가진 테스트는
  모두 꼬리에 있고, `tools/sweep.py`의 명령에 `-m`이 없다. 그래서 T2는 T0·T1에서
  제외한 테스트를 포함해 전체를 실행한다.
- `SOURCE_MARKERS`는 위 세 마커에 고정된다. 마커를 더하거나 빼려면 저장소의 표와
  `tests/test_test_tiers.py`를 함께 바꾼다.

### 선택이 비었을 때 — exit 5를 통과로 바꾸는 조건

선택된 모듈의 테스트가 모두 꼬리여서 pytest가 exit 5(수집된 테스트 없음)를 내면
`changed_tests.py`는 이를 통과로 기록한다. 통과로 바꾸기 전에 같은 선택(경로와
`--deselect`)을 `-m` 없이 `--collect-only`로 한 번 더 수집하고, 1건 이상 수집될
때만 바꾼다(`selection_is_all_tail`). 꼬리를 포함해도 0건이면(삭제된 모듈,
`--deselect`로 전부 빠진 선택) 이전처럼 실패로 기록한다. 영수증의 `command`에
`-m`이 있어 꼬리를 제외한 실행임을 확인할 수 있다. `--with-tail` 실행은 기존
영수증을 재사용하지 않는다.

### 실행 모드 — sampling | partial | full

`tools/changed_tests.py`(T0, 그리고 T1에서 `preview_land.py`가 실행하는 같은 도구)는
세 모드 중 하나로 실행한다. **T2(`tools/sweep.py`)는 이 모드를 읽지 않으며 계속
전체를 실행한다.**

| 모드 | 인자 | 실행 범위 |
|---|---|---|
| `sampling` | `--sampling` | 선택된 모듈마다 대표 테스트와 중요도별 비율의 표본. 실패가 있으면 실패한 노드의 모듈 전체, 그 하위 노드, 그 노드에 의존하는 노드를 2단계로 실행한다 |
| `partial` | `--no-sampling` | 선택된 모듈의 테스트 전체 |
| `full` | `--full` | `pytest tests` 전체, 느린 꼬리 포함. 측정 창은 sweep 클래스로 잡는다 |

`--mode sampling|partial|full`도 같은 뜻이다. `preview_land.py`는 `--test-mode`로 넘긴다.

모드를 정하는 순서: **명령줄 인자 → 환경변수 `CLAUNCH_TEST_MODE` → 환경변수 `CI`가
참 값이면 `full` → 그 밖(로컬 데몬 세션)은 `sampling`.** `CLAUNCH_TEST_MODE`가 모드
이름이 아니면 실행하지 않고 exit 2로 끝난다. 실행 출력의 `mode    :` 줄이 고른
모드와 그 근거를 적는다.

### 표본 — 중요도 배수와 시드

- 테스트 트리는 `tests/test_tree.yaml`에 선언한다(형식: `src/claude_launcher/test_tree.py`).
- 노드는 모듈 패턴, 중요도(`critical`·`high`·`normal`·`low`), 대표 테스트(`smoke`),
  `depends`, 하위 노드를 가진다. 선언에 없는 모듈은 파일 이름 접두사로 노드를 만든다
  (`tests/test_mesh_wire.py` → `mesh`, `normal`).
- 표본 비율은 `--sample-rate`(기본 0.25)에 중요도 배수를 곱한 값이다:
  `critical` 전부, `high` 2배, `normal` 1배, `low` 0.5배. 모듈마다 최소 1건(대표
  테스트)은 실행한다.
- 표본의 시드는 기본으로 **작업 트리 해시**다. 같은 트리에서는 같은 표본이 나오고,
  편집할 때마다 표본이 바뀐다. `--seed`로 고정할 수 있다.
- 영수증 키에 모드가 들어간다(`selection_key`의 `variant`). sampling으로 얻은 green은
  partial·full 실행의 판정으로 재사용되지 않는다. **`partial`의 키는 이전과 같다** —
  partial은 모드를 도입하기 전의 실행과 같은 판정이므로 그 영수증을 그대로 쓴다.
  `--with-tail`은 sampling을 끄고 partial로 실행한다.
- sampling의 2단계 영수증은 선택의 sampling 키에 기록되고 `first_pass_failures`,
  `expanded_nodes`, `expanded_modules`를 싣는다. 1단계의 빨간 영수증은 그 옆에 보존된다.
- `--list`는 sampling에서 수집만 해서 1단계가 실행할 건수를 모듈별로 출력한다.

### 브라우저 하네스는 기본으로 skip된다

- `tests/web/*_browser.cjs` 하네스는 `test_browser_harness`가
  `node -e "require.resolve('playwright')"`로 게이트를 열 때만 실행된다. 저장소에
  `package.json`도 `node_modules`도 없으면 기본 실행에서 전부 `pytest.skip`이고,
  **그 실행의 초록에는 그 결과가 들어 있지 않다.**
- 켜는 방법은 환경변수 하나다: playwright가 설치된 `node_modules`를 `NODE_PATH`에
  두고 같은 선별을 돌린다.

  ```
  npm i -g playwright
  NODE_PATH=$(npm root -g) uv run --no-sync pytest <선별>
  ```

- `CLAUNCH_PLAYWRIGHT`만으로는 게이트가 열리지 않는다 — 게이트 검사는
  `require.resolve('playwright')` 하나이고 그 변수를 보지 않는다.
- 이 목적을 위해 저장소에 `package.json`·lockfile을 들이지 않는다.
- **켠 상태에서 빨간 하네스는 실제 회귀다.** skip은 그 실패를 게이트에 보이지 않게
  한다 — 하네스가 조용히 안 돌게 되는 사고가 이 저장소에서 실제로 있었다.
  다만 한 번의 빨강으로는 판정하지 않는다. 판정은 아래 별도 job이 반복 실행으로 한다.

### 브라우저 하네스는 착지 게이트를 정하지 않는다 — 별도 job이 판정한다

하네스의 판정은 같은 트리에서도 실행마다 바뀐다(15 s `waitForFunction` 예산, 원인
미상). 그래서 착지 경로(`changed_tests` 표적 실행, self-merge 게이트, `merge_ready`)는
하네스를 돌리지 않고, 반복 실행으로 판정하는 별도 job이 그 몫을 맡는다.

- `changed_tests`의 모든 명령은 `-m`을 단다: 꼬리 제외(`not slow_tail`) 또는 꼬리를
  올린 실행의 `not browser`. `--list`가 출력하는 명령도 같다.
- 영수증에 `browser: {run: false, reason: "separate job", required: <변경이 하네스에
  닿는가>, command: <실행할 명령>}`이 실린다. `required`가 `null`이면 모름이고
  `false`와 다르다.
- **`merge_ready`는 `required`인 브랜치를 job 영수증 없이 통과시키지 않는다**
  (claunch-ry8in.3, 사용자 결정 A). 다른 판정이 ready일 때만 묻고, 그 tip 트리의
  영수증을 읽는다:

  | 영수증 | 종료 코드 | 출력 |
  |---|---|---|
  | 없음 | 6 | 첫 줄 `blocked: browser job no receipt`, 실행할 `browser_job.py` 명령 |
  | `regression` | 6 | `blocked: browser job regression`, 회귀 하네스 이름, 명령 |
  | `cannot_tell`(skip 포함) | 6 | `blocked: browser job cannot tell`, 하네스별 사유, 명령 |
  | `ok`에 `unstable` 있음 | 0 | `browser: unstable (passes; warning)`과 하네스 이름 |
  | `ok`, 전부 `pass` | 0 | `browser: pass`와 영수증 경로 |

  6은 이 막힘에만 쓰는 종료 코드다. 1(re-measure)에 싣지 않는다 — 리더의
  preflight·`merge.yaml`·v1 워커의 정렬 단계는 1을 프리뷰 재측정으로 읽는데,
  프리뷰는 browser 영수증을 만들지 않으므로 그 값으로 반복한다. 모르는 코드는
  각자의 판단 불가 갈래로 간다. 알 수 없는 판정도 `cannot tell`로 막는다. 부분 집합(`--only`)·`--tip-only` 영수증은
  착지 판정에 쓰이지 않는다. re-measure·rebase 답에는 종전처럼 `browser: required,
  not run here: separate job` 줄만 실린다.
- `--browser-skip <사유>`는 사람의 답이다. 세 막힘을 통과시키고, 출력에 그 사유와
  영수증의 cannot-tell 사유를 함께 싣는다. `merge_ready`는 보드를 읽지 않는다 —
  워크플로가 이슈의 `BROWSER SKIPPED @ <tip>: <사유>` 마커를 읽어 인자로 넘긴다.
  마커는 그 tip에만 적용된다.
- **`required: true`인 회차는 착지 요청 전에 `tools/browser_job.py`를 실행하고
  결과를 이슈 코멘트(`BROWSER JOB @ <tip>:`)로 남긴다.** improv-worker-v2에서는
  착지 절차의 정렬 루프가 이 일을 한다: `merge-ready`가 6을
  보고하면 rebase 대신 `browser-job` 노드가 job을 돌리고, `regression`·`cannot_tell`
  이면 `browser-skip-gate`가 사람(또는 부모)에게 skip·fix를 묻는다.
  - base(기본 `merge-base(master, HEAD)`)와 tip(기본 `HEAD`)을 detached 워크트리로 만들고
    하네스 전부를 각각 N회(기본 3, 최소 3) 실행한다. 커밋된 내용만 잰다.
  - 대기 예산은 `CLAUNCH_HARNESS_TIMEOUT_MS=120000`이다. 하네스는 그 값을
    `tests/web/harness_timeout.cjs`로 읽는다(미설정 시 15000).
  - 하네스별 판정은 고정이다: F = ⌈2N/3⌉일 때 base green 수가 F 이상이고 tip
    green 수가 base보다 F 이상 적으면 `regression`(exit 1, 착지 요청을 내지
    않는다). N=3이면 F=2라서 3→1·3→0·2→0은 `regression`이고 3→2·2→1은 아니다
    (사용자 결정 B, claunch-ry8in.2). 양쪽 모두 N/N이면 `pass`, 그 밖은
    `unstable`(기록만 하고 막지 않는다). skip이나 누락이 있으면 `cannot_tell`(exit 2)이고, 영수증의
    `cannot_tell`에 하네스별 사유(`tip skipped 3/3` 등)가 실린다. 임계값 인자는 없다.
  - 영수증은 tip 트리로 찾는다: `<receipts>/browser/tree-<tip tree>.json`.
    tip·base의 커밋과 트리는 영수증 안에 적힌다(`tip`, `base`, `tree`,
    `base_tree`). 트리가 같으면 커밋이 달라도(메시지 수정, 같은 내용의 rebase)
    같은 측정이다. 종전의 `<base12>-<tip12>.json` 영수증은 읽기만 한다.
    `--only`는 `-subset`, `--tip-only`는 `-tiponly`를 붙여 따로 둔다.
  - 격리 목록 `tests/web/browser_quarantine.json`(하네스 → 조사 이슈·근거,
    claunch-s2vtp)은 base와 tip 커밋에서 각각 읽는다. 두 쪽이 모두 올린 하네스만
    판정에서 빠지고(`quarantine_excluded`), tip만 올린 하네스는 판정한 뒤
    `quarantine_added`로 남긴다 — 하네스를 깨뜨린 변경이 같은 커밋에서 격리해 판정을
    피하지 못한다. 격리 하네스는 `--quarantine`(tip 단독, `-quarantine` 영수증)으로
    따로 돌리고, 그 영수증은 착지 판정에 쓰이지 않는다. 판정 규칙 자체는 바뀌지 않는다.
  - 창은 `targeted` 클래스, 폭 2다. 하네스마다 Chromium을 띄우므로 폭이 곧 동시
    브라우저 수다. 기본 폭 4로 돈 첫 전체 실행에서 시간 초과가 이어져 창 예산이
    12에서 6으로 줄었다(claunch-ry8in.1). worker lane(claunch-xavjh: A targeted
    전용 4, B sweep 전용 4, C 공용)에서 폭 2는 lane A의 절반을 다른 세션에 남기고
    lane B에 닿지 않는다.
- **base와 tip의 예산이 다르면 비교가 성립하지 않는다.** base에
  `tests/web/harness_timeout.cjs`가 없으면(claunch-ry8in 이전의 커밋) base 하네스는
  15000 리터럴로 기다리고 tip만 120000으로 기다린다. 영수증은 이를
  `budgets_ms`·`comparable: false`로 적는다. 그 회차의 착지 증거에는 판정 대신
  「tip 120000 ms에서 N/M green」(`tip_all_green`)을 적고, base와의 비교는 예산이
  달랐다고 명시한다. `--tip-only`는 base 없이 tip만 돌려 그 수를 낸다.
- 개발 중 확인은 `--only <하네스>`(반복 가능)로 부분 집합만 돌린다. 전체 실행은 1회에
  10분 이상 걸리므로(128개 기준 실측 약 12분) 착지 직전 한 번이면 된다.
- base에 없는 새 하네스가 tip에서 0/N이면 `regression`이다(사용자 결정 D6: base
  쪽 잡음이 없으므로 그 변경이 만든 실패로 본다). 1/N 이상이면 `unstable`이다.
- 하네스를 새로 쓸 때 대기 예산을 리터럴로 적지 않는다. `harness_timeout.cjs`의
  `HARNESS_TIMEOUT`을 쓴다(`tests/test_browser_job.py`가 리터럴을 거절한다).

### 테스트를 쓸 때의 규칙

- **표적만 돌린다.** 전체 스위트는 워커의 몫이 아니다.
- **변이로 확인한다.** 새 가드·새 단언을 넣었으면 그것이 무는지 확인한다: 대상 하나를
  되돌려 새 테스트가 **그 자리에서** 빨강인지 잰다. 여러 자리를 한 번에 확인하고
  「다 문다」고 넘기지 않는다 — 자리마다 따로 잰다.
- **문자열 일치 검사는 행위 검사가 아니다.** 문서 문구나 소스 문자열의 존재를 재는
  단언은 그 문구를 고치면 빨강이 난다. 무엇이 바뀌면 빨강이어야 하는지 먼저 정하고,
  그 변화를 실제로 일으켜 확인한다.
- **검사가 무엇을 재는지 이름이 말하게 한다.** 「문서를 잰다」는 이름의 테스트가
  실제로는 실행을 재고 있으면, 다음 사람이 잘못된 것을 믿는다.
