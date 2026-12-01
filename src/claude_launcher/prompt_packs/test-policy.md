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

**스텝에 복사되는 절**: 제목 줄 끝의 `{#id}`가 절 id다. cflow v2 워크플로의 스텝은
`${pack:test-policy#<절 id>}`로 절을 참조하고, 컴파일러가 그 절을 스텝 문구에
복사한다(`docs/cflow-v2.md` 2.5.1). 스텝에 복사된 절은 데몬이 기동 때 고정한 판이다.
이 팩이 오프닝에도 실려 있으면 같은 절을 두 번 받는다. 두 문구가 다르면 그 스텝에서는
스텝에 복사된 문구를 따른다.

### 이 팩이 정하지 않는 것 — 다른 팩을 보라 {#other-packs}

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

### 세 계층 — T0·T1은 느린 꼬리를 제외하고, T2는 browser 하네스를 뺀 전체를 실행한다 {#tiers}

| 계층 | 시점 | 명령 | 느린 꼬리 |
|---|---|---|---|
| T0 | 작업 중 | `tools/changed_tests.py` (변경 표적) | 제외 |
| T1 | 머지 전 프리뷰 | `tools/preview_land.py`가 병합 트리에서 실행하는 `tools/changed_tests.py` | 제외 |
| T2 | 머지 후 | `tools/sweep.py`의 `pytest tests -m "not browser"` | `worktree`·`slow_shim` 포함, `browser` 제외 |

T0와 T1은 선택 규칙이 같고 실행 위치만 다르다. 워커는 **T0만** 돌린다 —
전체 스위트는 리더의 지속 큐가 머지 뒤에 격리된 스냅샷 워크트리에서 돌린다.

T2가 빼는 것은 `browser` 마커 하나다(claunch-x221m). 하네스는 같은 지연 스윕 job이
스윕 판정 뒤에 돌리는 착지 후 실행(절 「브라우저 하네스는 착지 게이트를 정하지
않는다」, `#browser-post-landing`)만 판정한다. 표현식의 정본은 `test_tiers.SWEEP_EXPR`이다. 스윕 영수증의
`browser: {excluded, expr, judged_by}`가 제외 사실을 적으므로, green 스윕 영수증을
하네스까지 통과한 것으로 읽지 않는다.

### 느린 꼬리 — 마커 하나로 정의한다 {#slow-tail}

- 마커 이름은 `slow_tail`이다. **테스트에 직접 쓰지 않는다.**
- `tests/conftest.py`의 `pytest_collection_modifyitems`가 원천 마커
  `worktree`, `slow_shim`, `browser` 중 하나를 가진 테스트에 `slow_tail`을 붙인다.
- 마커 목록과 `-m` 표현식은 `src/claude_launcher/test_tiers.py`가 한 곳에서 정한다.
- T0·T1의 차이는 `-m "not slow_tail"` 한 줄이다. 꼬리가 필요하면
  `tools/changed_tests.py --with-tail`로 포함해 실행한다. 꼬리를 올린 실행
  (`--with-tail`, 하네스 승격, `full`)도 `-m "not browser"`를 단다 — 꼬리 가운데
  `worktree`·`slow_shim`만 돌고 `browser`는 별도 job으로 간다(절 「브라우저 하네스는
  착지 게이트를 정하지 않는다」, `#browser-post-landing`).
- 누락이 없다는 확인은 `tests/test_test_tiers.py`가 한다: 수집된 모든 테스트가
  `slow_tail`과 `not slow_tail` 중 정확히 하나에 속하고, 원천 마커를 가진 테스트는
  모두 꼬리에 있고, `tools/sweep.py`의 명령이 거는 마커 필터는 `-m "not browser"`
  하나다. 그래서 T2는 T0·T1에서 제외한 테스트 가운데 `worktree`·`slow_shim`을
  포함해 실행하고, `browser`는 착지 후 실행이 맡는다.
- `SOURCE_MARKERS`는 위 세 마커에 고정된다. 마커를 더하거나 빼려면 저장소의 표와
  `tests/test_test_tiers.py`를 함께 바꾼다.

### 선택이 비었을 때 — exit 5를 통과로 바꾸는 조건 {#empty-selection}

선택된 모듈의 테스트가 모두 꼬리여서 pytest가 exit 5(수집된 테스트 없음)를 내면
`changed_tests.py`는 이를 통과로 기록한다. 통과로 바꾸기 전에 같은 선택(경로와
`--deselect`)을 `-m` 없이 `--collect-only`로 한 번 더 수집하고, 1건 이상 수집될
때만 바꾼다(`selection_is_all_tail`). 꼬리를 포함해도 0건이면(삭제된 모듈,
`--deselect`로 전부 빠진 선택) 이전처럼 실패로 기록한다. 영수증의 `command`에
`-m`이 있어 꼬리를 제외한 실행임을 확인할 수 있다. `--with-tail` 실행은 기존
영수증을 재사용하지 않는다.

### 실행 모드 — sampling | partial | full {#run-modes}

`tools/changed_tests.py`(T0, 그리고 T1에서 `preview_land.py`가 실행하는 같은 도구)는
세 모드 중 하나로 실행한다. **T2(`tools/sweep.py`)는 이 모드를 읽지 않으며 계속
`browser`를 뺀 전체를 실행한다.**

| 모드 | 인자 | 실행 범위 |
|---|---|---|
| `sampling` | `--sampling` | 선택된 모듈마다 대표 테스트와 중요도별 비율의 표본. 실패가 있으면 2단계로 실패한 모듈과 원래 선택 안의 같은 노드 모듈을 실행한다. 선언된 노드(`tests/test_tree.yaml`)가 실패 노드이거나 그 하위·의존 노드이면 그 노드의 모듈 전체를 실행한다. 파일 접두어로 만든 노드는 선택 밖으로 넓히지 않는다(claunch-bq56v). 영수증 `expansion_rules`가 모듈마다 `failed`·`selection-node`·`declared`를 적는다 |
| `partial` | `--no-sampling` | 선택된 모듈의 테스트 전체 |
| `full` | `--full` | `pytest tests` 전체, 느린 꼬리 포함. 측정 창은 sweep 클래스로 잡는다 |

`--mode sampling|partial|full`도 같은 뜻이다. `preview_land.py`는 `--test-mode`로 넘긴다.
`sampling`과 `partial`은 절 「시간 예산」(`#budget`)의 상한 안에서 돌고, 예산에 들어가지 않는
모듈은 실행하지 않는다. `full`에는 예산이 없다.

모드를 정하는 순서: **명령줄 인자 → 환경변수 `CLAUNCH_TEST_MODE` → 환경변수 `CI`가
참 값이면 `full` → 그 밖(로컬 데몬 세션)은 `sampling`.** `CLAUNCH_TEST_MODE`가 모드
이름이 아니면 실행하지 않고 exit 2로 끝난다. 실행 출력의 `mode    :` 줄이 고른
모드와 그 근거를 적는다.

### 표본 — 중요도 배수와 시드 {#sampling}

- 테스트 트리는 `tests/test_tree.yaml`에 선언한다(형식: `src/claude_launcher/test_tree.py`).
- 노드는 모듈 패턴, 중요도(`critical`·`high`·`normal`·`low`), 대표 테스트(`smoke`),
  `depends`, 하위 노드를 가진다. 선언에 없는 모듈은 파일 이름 접두사로 노드를 만든다
  (`tests/test_mesh_wire.py` → `mesh`, `normal`).
- 표본 비율은 `--sample-rate`(기본 0.25)에 중요도 배수를 곱한 값이다:
  `critical` 전부, `high` 2배, `normal` 1배, `low` 0.5배. 모듈마다 최소 1건(대표
  테스트)은 실행한다.
- `critical` 노드는 `when_changed`(경로 glob 목록)를 가질 수 있다(claunch-hnv43). 그
  노드는 실행의 변경 경로가 이 목록이나 노드 자신의 `modules` 중 하나에 맞을 때만
  `critical`이고, 다른 실행에서는 `normal`로 표본을 뽑고 예산 선택에 들어간다. 변경
  경로를 모르는 실행에서는 `critical`이다. `when_changed`가 없는 `critical` 노드는 모든
  실행에서 `critical`이다. 영수증의 `sample.critical`과 `budget.critical`이 선언된
  `critical` 노드마다 그 실행에서 적용됐는지(`true`/`false`)를 적는다. 적용 여부는
  선택(`selection`)을 정하는 것과 같은 변경 경로(`changed_paths`)에서 정해진다.
  변경 경로는 영수증 재사용 키의 `tree`(작업 트리)와 `base_commit`(merge-base)에서
  정해지므로 키가 같은 두 실행은 적용 여부도 같다. 예외는 HEAD만 다르고 그 경로의
  작업 트리 내용이 merge-base와 같은 경우이고, 그때 게이트 코드는 base의 것과 같다.
- 표본의 시드는 기본으로 **작업 트리 해시**다. 같은 트리에서는 같은 표본이 나오고,
  편집할 때마다 표본이 바뀐다. `--seed`로 고정할 수 있다.
- 영수증 키에 모드가 들어간다(`selection_key`의 `variant`). sampling으로 얻은 green은
  partial·full 실행의 판정으로 재사용되지 않는다. **`partial`의 키는 이전과 같다** —
  partial은 모드를 도입하기 전의 실행과 같은 판정이므로 그 영수증을 그대로 쓴다.
  `--with-tail`은 sampling을 끄고 partial로 실행한다. 하네스 승격은 sampling을 끄지
  않는다: 핵심 테스트는 표본으로, 선택 안의 꼬리(`worktree`·`slow_shim`)는 전부 1단계에
  넣고, 키는 sampling 키에 `+tail`을 붙인 것이다.
- sampling의 2단계 영수증은 선택의 sampling 키에 기록되고 `first_pass_failures`,
  `expanded_nodes`, `expanded_modules`, `expansion_rules`(모듈마다 2단계에 들어간 규칙.
  실패 id를 읽지 못해 선택 전체를 돈 경우 `null`)를 싣는다. 1단계의 빨간 영수증은 그 옆에 보존된다.
- `--list`는 sampling에서 수집만 해서 1단계가 실행할 건수를 모듈별로 출력한다.
- 표적 영수증은 모든 모드에서 선택의 근거와 모듈별 시간을 싣는다(claunch-va4j5).
  셋 다 실행을 설명하는 필드이고 영수증 키·재사용·판정·exit code에 들어가지 않는다.
  읽는 쪽은 이 필드가 없는 옛 영수증도 그대로 읽는다.
  - `changed_paths`: 선택을 만든 변경 경로 목록. 창 대기 뒤 선택을 다시 만들었으면
    그때의 목록이다.
  - `selection_rules`: `{모듈: [규칙]}`. 규칙 이름은 `tools/changed_tests.py`
    docstring의 번호(`1`, `2`, `2b`, `2c/3a`, `3b`)와 `include`(`--include`로만
    들어온 모듈)다. 선택과 같은 매핑(`map_one_rules`)에서 읽는다. `--full`·`--only`
    에서도 변경이 고른 것을 적고, 실제로 돈 목록은 `selection`이다.
  - `module_seconds`: `{모듈: 초}`, junit의 테스트별 `time`(setup·call·teardown)을
    모듈마다 더한 값이다. 같은 머신의 다른 부하가 섞인 값이고, `-n` 워커가 있으면 합이
    실행 벽시계 시간보다 크다. junit 보고가 없으면 `null`(모름)이고 `{}`와 다르다.

### 느린 테스트의 유입 기준 — 표시하고 리뷰에서 근거를 요구한다 {#slow-test-intake}

- 표적 실행은 이번 변경이 추가하거나 수정한 테스트 가운데 건당 junit 시간이 기준을 넘는
  것을 영수증 `slow_new_tests`와 출력의 `SLOW NEW TESTS` 블록에 적는다(claunch-dy7ze,
  정책 claunch-j27nu P5). 실행을 실패시키지 않고 exit code를 바꾸지 않는다.
- 기준: 기본 2.0 s. `--slow-test-seconds`가 `CLAUNCH_SLOW_TEST_SECONDS`보다 우선한다.
  시간 축은 junit의 테스트별 wall 시간(setup·call·teardown)이다. 실행이 이미 쓰는 보고를
  읽으므로 추가 실행이 없다.
- 대상: merge base 대비 작업 트리(커밋·미커밋·untracked 테스트 모듈)의 diff가 닿은
  테스트 함수. base 파일에 같은 이름이 없으면 `added`이고 자기 시간으로 판정한다.
  있으면 `modified`이고, merge base의 first-parent 조상 중 가장 가까운 스윕 junit에
  같은 node id가 있으면 그 값보다 기준 이상 늘었을 때만 적는다. base 값이 없으면
  `base_seconds: null`로 적는다. 데코레이터(`parametrize`)도 함수 범위에 들어간다.
  fixture만 바뀐 경우는 대상이 아니다.
- 필드: `{threshold_seconds, checked, functions, unseen, base_commit, tests: [{nodeid,
  seconds, change, base_seconds}]}`. `checked`는 보고에 있는 대상 케이스 수, `functions`는
  변경이 닿은 테스트 함수 수, `unseen`은 그중 이 실행의 보고에 케이스가 없는 함수
  (sampling 표본 밖, deselect, 선택 밖)다. skip·xfail 케이스는 시간을 재지 않은 것으로
  센다. `unseen_cases`는 sampling 1차 실행에서 표본을 뽑은 수집 node id 가운데 변경이
  닿았는데 보고에 없는 케이스 목록이다(parametrize 케이스 일부만 표본에 든 함수는
  `unseen`에 없고 여기에 있다). sampling 1차가 아닌 실행에서는 `null`이다. `tests`가
  비어도 `unseen`·`unseen_cases`의 테스트는 시간을 재지 않았으므로, 판정이 필요하면 그
  테스트를 따로 돌려 잰다.
- sampling 1차가 red이면 최종 영수증(2차)의 `slow_new_tests`는 2차가 돈 모듈의 junit만
  본다. 1차에서 표시된 테스트가 2차 모듈 밖이면 최종 영수증에는 `unseen`으로만 남고,
  표시는 옆에 보존된 1차 영수증에 있다. junit 보고가 없거나 merge
  base를 구하지 못하면 `null`(모름)이고 `tests: []`와 다르다.
- **표시된 테스트가 있으면 워커는 이슈 코멘트에 테스트마다 근거를 적는다**: 실제
  프로세스(git, bd, 데몬, node 등)가 필요한 이유, 대기·sleep이 있으면 그 시간의 근거,
  mock이나 fixture 공유로 줄일 수 없는 이유. **리뷰어는 그 코멘트가 표시된 테스트를
  모두 다루는지 확인한다.** 근거가 없으면 리뷰에서 수정을 요청한다.
- 같은 테스트의 시간은 머신 부하에 따라 바뀐다(스윕 두 번의 1 s 이상 테스트 524건에서
  max/min 비 p90 3.18). 기준 근처의 표시는 실행마다 달라질 수 있으므로, 근거를 적을 때
  `--durations`나 단독 실행 값을 함께 적는다.

### red 실행의 base 비교는 실패한 id만 base에서 돌린다 {#red-base-compare}

- 표적 실행이 red이면 게이트는 merge base의 detached worktree에서 **이 실행이 실패한
  node id만** 다시 돌린다(claunch-3j2lj.2). base에서도 실패한 id는 `preexisting`,
  나머지는 `new_failures`이고 exit code는 `new_failures`가 정한다.
- 실행 전에 base에서 그 id들의 모듈을 `--collect-only`로 수집한다. base가 수집하지
  않는 id는 실행하지 않고 새 실패로 센다. 이 브랜치가 만든 테스트, 이름(parametrize
  id 포함)이 바뀐 테스트가 여기에 해당한다. 모듈 단위 id(수집 오류)는 그 모듈 전체를
  돌린다. 수집 자체가 실패하면 종전처럼 선택 전체를 base에서 돌린다.
- 영수증의 `base_scope`가 어느 실행이 답했는지 적는다: `failed_ids`(id만 실행) 또는
  `selection`(선택 전체). 이 필드가 없는 옛 영수증은 `selection`이다.
- base 영수증 키: 선택 전체는 `base-<commit>-<선택 키>`, id 실행은
  `base-<commit>-ids-<id 집합 키>`이고 뒤에 꼬리·인터프리터 축이 붙는다. 선택 전체의
  캐시가 있으면 id 질문에도 그것을 읽는다. id 실행의 캐시는 같은 id 집합에만 쓰인다.
- 근거(사전 측정, 영수증 29건, base 커밋 4개): 종전 판정과 new_failures가 29건 모두
  같았고, 새 실패를 놓치는 방향(종전 new_failures id가 base 단독 실행에서 실패)은
  0건이다. base 실행 시간은 선택 전체 634–1,293 s, id만 6–14 s였다. base 전체
  실행에서만 실패하고 head에서 실패하지 않은 id 7건은 단독 실행에서 통과했다(원인
  미상). 이 id들은 판정에 쓰이지 않는다.

### 시간 예산 — 표적 실행의 테스트 시간 상한(claunch-hnv43) {#budget}

- 표적 실행(T0·T1, sampling·partial)은 측정 창을 받은 순간부터 예산 안에서 끝난다.
  예산 값의 순서: `--budget <초>` → 환경변수 `CLAUNCH_TEST_BUDGET` → 기본 300 s.
  `0`·`off`는 예산을 끈다. 실행 출력의 `budget  :` 줄이 값과 그 근거를 적는다.
- 예산이 적용되지 않는 실행: `--full`, 손으로 준 `--with-tail`, `tools/sweep.py`(T2).
  하네스 승격(`tail_reason: "harness"`)은 예산 안에서 돈다.
- **선택 단계**: 모듈마다 예측 시간을 매기고 예산에 들어가는 모듈만 실행한다. 빼는
  단위는 모듈이다. 예측의 출처는 순서대로 가장 가까운 스윕 junit의 테스트별 시간,
  최근 표적 영수증의 `module_seconds`, 그 스윕의 모듈 평균, 기본값(테스트당 0.25 s,
  수집하지 않은 모듈은 13 s)이다. 그 실행에서 `critical`인 노드의 모듈은 항상
  실행한다. 나머지는
  선택 규칙(`1`·`include` → `2` → `2b` → `3b` → `2c/3a`), 중요도, 시드 순서로
  넣는다. 같은 시드와 같은 시간 자료에서는 같은 목록이 나온다.
- sampling 1단계는 2단계 몫으로 60 s를 남기고, 마지막 단계는 base 비교 몫으로 20 s를
  남긴다. 2단계는 1단계 실패 모듈을 항상 넣고 남은 시간 안에서 `declared`,
  `selection-node` 순서로 넣는다. 2단계와 base 비교는 같은 예산을 나눠 쓴다.
- **중단**: 예산이 끝나면 pytest의 프로세스 그룹에 SIGINT를 보내고 20 s 안에 끝나지
  않으면 프로세스 트리를 종료한다. 종료한 실행의 junit은 지운다. base 비교도 같은
  시각에 끊는다(영수증 `budget.base: "cut off"`).
- **판정**:
  - 중단 전에 실패를 본 실행은 red다(exit 1, `budget.verdict: "red_at_cutoff"`).
    base 비교를 하지 못했으면 기존 실패도 새 실패로 센다.
  - 실패 없이 중단된 실행은 `cannot_tell`이다(exit 2, 영수증 `exit_code: 2`,
    `budget.verdict: "cannot_tell"`). green이 아니고 재사용되지 않는다. 착지는
    막지 않는다: `merge_ready.py`와 `preview_land.py`가 `budget: cannot tell ...`
    줄을 판정 출력에 남기고 진행한다. 그 실행의 판정은 착지 후 스윕이 맡는다.
    (사람의 창 skip은 이와 다른 사건이다 — 아래 「사람의 창 skip」 절.)
  - 예산이 모듈을 뺐지만 남은 실행이 통과하면 green이다(`budget.verdict:
    "trimmed"`). 판정 출력에 `budget: N module(s) left out ...` 줄이 붙는다.
- **영수증**: `budget`에 `seconds`, `source`, `passes`(단계마다 `target_seconds`,
  `predicted_seconds`, `actual_seconds`, `whole_seconds`, `dropped`), `dropped`(뺀
  모듈마다 테스트 수·예측 초·단계·이유), `cut_off`, `base`, `verdict`가 있다.
- **영수증 키**: 예산이 모듈을 빼거나 실행을 끊은 영수증은 원래 키에 `+budget`을
  붙인 키(`sampling:0.25+budget`, partial은 `budget`)에 기록된다. 예산을 쓰는 조회만
  그 키를 읽는다. 그래서 예산이 줄인 green은 `--full`·`--with-tail`·예산을 끈 실행의
  판정으로 쓰이지 않는다. 예산이 아무것도 빼지 않은 실행은 원래 키에 기록된다.

### 사람의 창 skip은 red도 초록도 아니다 {#window-skip}

- 사람이 창(Window)에서 표적 실행을 **skip**하면 그 실행은 exit 0으로 끝나고
  영수증에 `ran: false`, `human_verdict: {verdict: "skip", by, reason}`을 남긴다.
  **측정한 값이 없다** — `passed`·`failed`·`new_failed`를 0으로 적지 않는다.
  0으로 적으면 착지·정렬·리뷰가 초록으로 읽고, 비워 두면 수치로 판정하려는
  자리가 거짓이 되어 같은 실행을 다시 돌린다. 둘 다 막는 유일한 읽기는 그
  실행을 **`skipped`라는 별도 결과**로 내는 것이다.
- 읽는 자리와 값:
  - `targeted-test`(그리고 재측정을 걷는 `integration-validation`)가 보고에
    `skipped: true`·`skip_reason`·`skipped_by`·`receipt`·`done`을 싣고 수치
    칸을 비운다. 이슈에 `TESTS SKIPPED @ <해시>: user — <사유> — receipt: <경로>`
    마커를 남긴다.
  - tests 루프는 그 보고로 끝난다 — **다시 재지 않는다.** 항목은 결과 대기
    대기열(`pending_tests`)에 올라가고 회차 경계의 수집이 영수증을 읽어
    status `skipped`로 옮긴다. `skipped`는 settled다(수집이 끝났고 다시 재지
    않는다). green도 red도 아니다 — green은 land-only 회차가 착지시키고 red는
    수정 이슈를 만들지만, skipped는 둘 다 아니다(사람이 다시 돌릴지 정한다).
  - 예산이 남긴 `cannot_tell`(exit 2)은 위 「시간 예산」 절의 규칙 그대로다:
    재측정하지 않고 착지를 막지 않는다. skip과 cannot tell은 red가 아니다.
- skip을 「통과로 세고 마커를 남긴다」로 읽는 규칙은 claunch-fnu6g.9에서 없어졌다
  — 통과로 읽히는 순간 초록으로 접히고, 마커를 읽는 자리를 하나라도 빠뜨리면
  측정 없는 트리가 초록이 된다.

### 브라우저 하네스는 playwright를 찾을 때만 돈다 {#browser-playwright}

- `tests/web/*_browser.cjs` 하네스는 `test_browser_harness`가 playwright를 찾을 때만
  실행된다. 찾지 못하면 전부 `pytest.skip`이고, **그 실행의 초록에는 그 결과가 들어
  있지 않다.**
- 게이트는 playwright가 든 `node_modules`를 이 순서로 찾는다(`find_playwright_dir`):
  `NODE_PATH`의 항목 → `npm root -g` → npx 캐시 `~/.npm/_npx/<해시>/node_modules`
  (최근 것부터). 찾은 디렉터리를 `NODE_PATH` 앞에 붙여 게이트 검사
  (`require.resolve('playwright')`)와 하네스 양쪽에 넘긴다. 그래서 `NODE_PATH`를
  세우지 않아도 전역 설치나 npx 캐시가 있으면 열린다. 특정 설치를 쓰려면 그 경로를
  `NODE_PATH`로 준다 — 첫 순위다.

  ```
  npm i -g playwright      # 또는 npx playwright --version 으로 캐시에 받아 둔다
  uv run --no-sync pytest <선별>
  ```

- `CLAUNCH_PLAYWRIGHT`는 하네스 여럿이 `require`에 쓰는 경로이고, 게이트의 탐색은
  그 변수를 보지 않는다.
- 하네스를 돌리기 전에 빈 페이지의 첫 애니메이션 프레임을 최대 15초 기다린다
  (pytest 프로세스당 1회). 그 안에 프레임이 오지 않으면 하네스를 돌리지 않고
  `browser frames unavailable within 15s (host rAF starvation)`로 skip한다 —
  프레임을 공급하지 않는 호스트에서 하네스마다 시간 초과를 쌓지 않기 위해서다.
  15초는 하네스의 기본 대기 예산과 같다. 측정된 첫 프레임 지연은 3 ms 미만이거나
  51~102초였고, 그 사이의 어느 상한도 두 집단을 나눈다(2026-11-30 사용자 결정 이전의
  상한은 120초였다).
  이 대기는 `tests/web/browser_server.cjs`가 띄운 브라우저 서버에서 하고, 하네스는
  `CLAUNCH_BROWSER_WS`로 그 서버에 connect한다(`harness_timeout.cjs`가
  `chromium.launch`를 connect로 바꾼다). 그래서 첫 프레임 지연은 pytest 프로세스마다
  한 번만 든다. 그와 별도로 `budgeted()`가 넘기는 페이지마다 첫 프레임을
  `HARNESS_TIMEOUT`까지 다시 기다리고(`harness_timeout.cjs`의 `awaitFrames`),
  오지 않으면 `host rAF starvation`을 출력하고 끝낸다. 게이트는 그 실행을 skip한다
  (junit `browser_outcome` `no_frames`). 측정(claunch-0azlx): 새 브라우저의 첫 프레임이 5회 중 3회 94~102초
  늦었고, 프레임이 오기 시작한 뒤에는 이어졌다. 원인 미상이다.
  connect가 실패한 하네스는 자기 브라우저를 띄우고 stderr에
  `harness_timeout: connect to the shared browser failed`를 남긴다. 게이트는 그 줄 수
  (재실행 포함)를 junit 속성 `browser_connect_fallback`에 적고, `tools/browser_job.py`는
  그 합을 영수증의 `connect_failures`(junit에 속성이 없으면 null)에 싣고 0보다 크면
  `connect_warning` 한 줄을 영수증과 출력에 남긴다(claunch-0azlx.3).
- **시간 초과로만 실패한 하네스는 skip한다**(2026-11-30 사용자 결정). 같은 트리의
  같은 하네스가 한 실행에서는 4초에 통과하고 다른 실행에서는 30초 대기에서 시간
  초과로 끝났다. Firefox에서도 같았다. 원인 미상이다. 그래서 이 머신에서 시간 초과는
  판정 불가로 다루고 실패로 세지 않는다.
  - 판정 규칙(`test_web_topology.timeout_skip`): 종료 코드가 0이 아니고 출력
    (stdout+stderr)에 `AssertionError`가 없으며 다음 중 하나가 있으면 skip이다 —
    Playwright의 `Timeout <n>ms exceeded`, 프레임 없음 `host rAF starvation`
    (`browser_outcome` `no_frames`), 프로세스 상한 종료 `process tree killed`. 앞의
    것과 뒤의 것은 `browser_outcome` `timeout_skipped`를 적는다. skip 사유는 하네스
    파일 이름과 대기 예산(ms)을 적는다.
  - `AssertionError`가 출력에 하나라도 있으면 시간 초과가 함께 있어도 실패다. 그 밖의
    실패(부트 예외 등)도 실패다.
  - 기본 대기 예산(15000 ms)으로 한 번만 돌린다. 재실행은 없다.
    `CLAUNCH_HARNESS_RETRIES`를 명시하면 그 횟수만큼 대기 예산 120000 ms로 다시 돌고
    (`tools/browser_job.py`는 0), 마지막 실행이 시간 초과뿐이면 위 규칙대로 skip이다.
    재실행에서 통과하면 `browser_retry_note`에 `passed on retry #N`이 남는다.
- 하네스 프로세스 하나의 상한은 대기 예산에 비례한다(15000 ms에 60초, 120000 ms에
  480초). `CLAUNCH_HARNESS_RETRIES`로 재실행을 켠 경우 재실행을 포함한 하네스 하나의
  총 소요는 600초를 넘지 않는다 — 재실행은 남은 시간만 받고, 60초 미만이 남으면
  시작하지 않는다. 상한을 넘은 하네스는 node와 그 자손(Playwright가 별도 프로세스
  그룹으로 띄운 chromium 포함)을 함께 종료하고 `process tree killed`를 남긴다.
  junit 속성 `browser_outcome`은 `passed`/`failed`/`timeout_skipped`/`no_frames`/
  `timeout`을 적는다. `timeout`은 상한이 종료했고 출력에 `AssertionError`가 있어
  실패로 남은 경우만이다.
- 이 목적을 위해 저장소에 `package.json`·lockfile을 들이지 않는다.
- **켠 상태에서 빨간 하네스는 실제 회귀다.** 시간 초과는 위 규칙대로 skip이므로
  빨간 하네스는 assertion이나 그 밖의 실패다. skip은 그 실패를 게이트에 보이지 않게
  한다 — 하네스가 조용히 안 돌게 되는 사고가 이 저장소에서 실제로 있었다.
  착지 경로에서는 돌리지 않는다. 판정은 착지 후 실행(절 「브라우저 하네스는 착지 게이트를
  정하지 않는다」, `#browser-post-landing`)이 하네스별 직전 측정값과 비교해 한다.

### 표적 실행은 브라우저 하네스를 돌리지 않는다 {#browser-not-in-targeted}

표적 실행(`changed_tests`)은 하네스를 돌리지 않고 기다리지도 않는다. 모든 명령은
`-m`을 단다: 꼬리 제외(`not slow_tail`) 또는 꼬리를 올린 실행의 `not browser`.
`--list`가 출력하는 명령도 같다.

- 영수증에 `browser: {run: false, reason: "separate job", required: <변경이 하네스에
  닿는가>, command: <손으로 돌리는 명령>}`이 실린다. `required`가 `null`이면 모름이고
  `false`와 다르다.
- green 표적 영수증은 하네스에 대한 판정을 담지 않는다. 판정은 착지 후 job이 한다
  (절 「브라우저 하네스는 착지 게이트를 정하지 않는다」, `#browser-post-landing`).
- 손으로 돌린 하네스 결과는 착지 근거로 쓰지 않는다.
- 착지 절차는 하네스를 기다리지 않는다(사용자 결정 th-19b1e5).

### 브라우저 하네스는 착지 게이트를 정하지 않는다 — 착지 뒤에 판정한다 {#browser-post-landing}

하네스의 판정은 같은 트리에서도 실행마다 바뀐다(15 s `waitForFunction` 예산, 원인
미상). 그래서 T2 스윕(`tools/sweep.py`, claunch-x221m)은 하네스를 돌리지 않고, 착지 경로는
하네스를 기다리지 않는다(표적 실행의 규칙은 절 「표적 실행은 브라우저 하네스를 돌리지
않는다」, `#browser-not-in-targeted`). job은 워크플로를 세우지 않는다(claunch-rq1x6).
base 실행·3회 반복·재시도는 하지 않는다. 대기 시간에는 상한을 둔다.

- `merge_ready`는 하네스에 닿는 브랜치에 `browser: not run here ...` 정보 줄을 붙인다.
  이 줄은 종료 코드를 바꾸지 않는다. 종전의 exit 6(browser job 막힘)과
  `--browser-skip`은 없어졌다. `--browser-skip`은 옛 워크플로 사본을 위해 인자로만
  받고 아무 효과가 없다. 6은 다른 뜻으로 다시 쓰지 않는다.
- **착지 후 실행.** 지연 스윕 job(`src/claude_launcher/delayed_sweep.py` `run_one`)이
  스윕 판정을 낸 뒤(passed·failed·skipped) 같은 체크아웃에서
  `tools/browser_job.py --post-landing`을 한 번 돌린다.
  - 시작 조건(claunch-1u6u6.3): 창 부여를 요청하기 전에 `/api/window`를 30 s마다 읽어,
    sweep holder가 없고 queue가 비었을 때 시작한다. targeted holder는 있어도 된다.
    대기 상한은 `--idle-wait-s`(기본 1800 s)이고, 넘으면 하네스를 하나도 돌리지 않고
    `cannot_tell`(exit 2)이다. 창 상태를 읽지 못하면 기다리지 않는다. 영수증의
    `idle_wait`가 대기 시간·읽은 횟수와 끝난 시점의 holder 수·sweep 수·queue 수를 적는다.
    지연 스윕의 프로세스 상한과 stale 기준은 이 대기만큼 길다.
  - tip만 잰다. 하네스마다 1회, 재시도 없음(`CLAUNCH_HARNESS_RETRIES=0`), 하네스
    대기 예산 `CLAUNCH_HARNESS_TIMEOUT_MS=15000`(`--post-landing`의 `--timeout-ms`
    기본값. 2026-11-30 이전은 120000), 전체 시간 상한 `--budget-s`
    (기본 3600 s). 상한에 닿으면 프로세스 그룹을 멈추고, 그때까지 끝난 하네스의
    결과(`pytest -v` 출력)만 쓴다. 끝나지 못한 하네스는 `missing`이다.
  - 직전 측정값: 하네스마다 따로 정한다. 같은 저장소의 착지 후 영수증 가운데 이
    tip의 조상인 커밋의 것을 `finished_at` 순으로 읽어, 그 하네스를 `passed`나
    `failed`로 잰 가장 늦은 값을 쓴다. 아무것도 재지 못한 영수증(`cannot_tell`)과
    그 하네스가 `missing`·`skipped`인 영수증은 비교 기준이 되지 않는다.
  - 판정: 직전 측정값이 `passed`이고 이번에 `failed`인 하네스는 후보다.
    `skipped`·`missing`은 실패로 세지 않는다. 시간 초과로만 실패한 하네스는 게이트가
    skip하므로 `skipped`이고, 영수증의 `timeout_skipped`(하네스 목록)에 따로 적힌다.
    그래서 시간 초과는 후보가 되지 않고 재확인·`persistent`·리더 통지로 이어지지
    않는다. 이 필드가 없는 이전 영수증도 그대로 읽힌다.
  - 재확인(claunch-1u6u6.2): 같은 창 부여 안에서 후보마다 그 하네스만, 직전 측정값을
    낸 tip과 이번 tip에서 각각 `--confirm-repeats`회(기본 3) 돌린다. 각 쪽은 따로 만든
    detached 워크트리에서 돌고 착지 체크아웃은 바뀌지 않는다. 재실행 전체의 상한은
    `--confirm-budget-s`(기본 600 s)이고 본 실행의 남은 상한을 넘지 않는다. 직전 tip이
    전부 통과하고 이번 tip이 전부 실패하면 `regressed`(exit 1)다. 그 밖(재실행 통과,
    상한 소진, 직전 tip 체크아웃 불가)은 `unstable`(exit 0)이고 영수증에만 남는다.
    영수증의 `confirm`이 후보마다 양쪽 결과·실제 실행 횟수(`runs`)·사유를 적는다.
  - 지속 실패(claunch-1u6u6.4): `unstable`로 남은 실행은 `harnesses`에 `failed`로
    적히므로 다음 실행의 직전 측정값이 실패가 되고, 같은 하네스는 다시 후보가 되지
    않는다. 그래서 그 하네스를 잰 착지 후 영수증 최근 5개(이번 포함) 가운데
    `regressed`로 통지되지 않은 실패가 3개 이상이고 이번에도 실패했으면
    `persistent`(exit 0)다. 그 하네스를 실제로 돌리지 않은 영수증(`missing`·`skipped`,
    격리로 빠짐, 잰 것이 없는 실행)은 5개에 세지 않는다. 이 tip의 격리 하네스는
    판정하지 않는다. 직전에 그 하네스를 잰 영수증이 이미 `persistent`로 적었으면 다시
    통지하지 않는다. `regressed`가 있으면 그쪽이 verdict다. 영수증의 `persistent`가
    하네스마다 실패 수·창 크기·실패한 tip과 그 사유(`budget`·`checkout`·
    `passed_on_recheck`·`not_a_candidate`)를, `persistent_new`가 이번에 통지할 것을 적는다.
  - 직전 측정값이 하나도 없으면 `baseline`, 비교했고 후보가 없으면 `ok`, 잰 하네스가
    하나도 없으면 `cannot_tell`(exit 2).
  - 격리 목록은 이 tip의 것만 읽는다. 착지한 목록은 이미 리뷰를 거쳤다.
  - 영수증: `<receipts>/browser/post-<tip 커밋>.json`(`kind: browser_post_landing`).
    하네스별 결과(`harnesses`)가 다음 실행의 비교 기준이 된다.
  - 창은 `targeted` 폭 2, 우선순위 -1(배경)이다. 한 저장소에서 동시에 하나만 돈다.
    다른 job의 실행이 진행 중이면 그 job은 `skipped`로 기록되고, 다음 착지 tip이
    비교를 이어 간다.
  - 결과는 큐 행의 `browser`·`browser_receipt`·`browser_detail`에 기록되고 스윕의
    status는 바꾸지 않는다. `regressed`와 `persistent`만 소유 리더에게 `claunch
    delayed-sweep: browser regressed`(또는 `browser persistent failures`) 블록으로
    통지된다. 수정 이슈와 워커는 만들지 않는다
    (claunch-kyyyf, 사용자 결정 d-regressed): 같은 tip의 하네스 판정이 실행마다
    바뀌는 현상이 원인 미상이라, 1회 실행의 실패 한 번은 실제 회귀와 구별되지 않는다.
    리더는 회고 보고에 job id와 하네스를 적는다. 수정 이슈 생성을 되돌리는 일은
    claunch-ayxtq다.
  - 체크아웃의 `tools/browser_job.py`에 `--post-landing`이 없으면(claunch-rq1x6
    착지 전 SHA의 job) 실행하지 않고 `skipped`로 기록한다. 이유는 `browser_detail`에
    남고 통지는 없다. 체크아웃은 그 체크아웃의 코드로만 판정한다(claunch-kyyyf).
- **손으로 돌리는 반복 판정**(개발 중 확인). `tools/browser_job.py`를 옵션 없이
  돌리면 base와 tip을 각각 N회(기본 3) 돌려 판정한다. 착지 판정에는 쓰이지 않는다.
  - 하네스별 판정: F = ⌈2N/3⌉일 때 base green 수가 F 이상이고 tip green 수가 base보다
    F 이상 적으면 `regression`, 양쪽 모두 N/N이면 `pass`, 그 밖은 `unstable`, skip이나
    누락이 있으면 `cannot_tell`. base에 없는 새 하네스가 tip에서 0/N이면 `regression`.
  - 영수증은 `<receipts>/browser/tree-<tip tree>.json`. `--only`(부분 집합,
    `-subset`), `--tip-only`(`-tiponly`), `--quarantine`(격리 하네스만, `-quarantine`).
  - base에 `tests/web/harness_timeout.cjs`가 없으면 base는 15000 리터럴로 기다리고
    영수증이 `comparable: false`를 적는다.
- 하네스를 새로 쓸 때 대기 예산을 리터럴로 적지 않는다. `harness_timeout.cjs`의
  `HARNESS_TIMEOUT`을 쓴다(`tests/test_browser_job.py`가 리터럴을 거절한다).
- 하네스는 browser를 `budgeted(await chromium.launch(...))`로 띄운다(claunch-pti7f.2).
  `budgeted`는 그 browser가 여는 page·context의 기본 timeout을
  `atLeast(30000)` = `Math.max(HARNESS_TIMEOUT, 30000)`으로 둔다. 기본
  실행(`HARNESS_TIMEOUT` 15000)에서는 30000 ms이고, 손으로 돌리는 반복
  판정(기본 120000)에서는 120000 ms다. 기본값이 Playwright 자체 기본값 30000 ms보다 짧아지지 않게
  하려는 것이다.

  감싸지 않으면 timeout을 적지 않은 wait가 Playwright 기본값 30000 ms를 쓰고,
  올린 대기 예산(예: 120000 ms)이 그 wait에 적용되지 않는다. wait의 `timeout:`에 숫자를 적는
  경우는 두 가지뿐이고 같은 줄에 표시를 단다: 나타나지 않는 것이 정상 결과인 선택적
  대화상자 확인(`/* probe */`), 하네스가 내보내는 JSON fixture의 `timeout` 필드
  (`// not a wait budget: fixture data`). `tests/test_web_topology.py`의
  `test_every_harness_opens_its_browser_on_the_budget`와
  `test_no_harness_wait_names_a_literal_timeout`이 이 규칙을 하네스마다 검사한다.

### 테스트를 쓸 때의 규칙 {#writing-tests}

- **표적만 돌린다.** 전체 스위트는 워커의 몫이 아니다.
- **변이로 확인한다.** 새 가드·새 단언을 넣었으면 그것이 무는지 확인한다: 대상 하나를
  되돌려 새 테스트가 **그 자리에서** 빨강인지 잰다. 여러 자리를 한 번에 확인하고
  「다 문다」고 넘기지 않는다 — 자리마다 따로 잰다.
- **무엇이 바뀌면 빨강이어야 하는지 먼저 정한다.** 그 변화를 실제로 일으켜 새
  테스트가 빨강인지 확인한다. 문구만 바꿨을 때 빨강이 나는 테스트는 절 「산문 문구를 단언하는 테스트를
  쓰지 않는다」(`#no-prose-asserts`)의 대상이다.
- **검사가 무엇을 재는지 이름이 말하게 한다.** 「문서를 잰다」는 이름의 테스트가
  실제로는 실행을 재고 있으면, 다음 사람이 잘못된 것을 믿는다.

### 테스트는 호스트 벽시계의 순서를 단언하지 않는다 {#no-wallclock-order}

호스트의 벽시계(`time.time()`, `datetime.now()`)는 뒤로 갈 수 있다. 이 저장소의
머신(WSL2)에서는 약 32 s마다 0.55~0.61 s 뒤로 이동했다(원인 미상, claunch-qf4vx.1,
claunch-gkdp7). 그래서 아래 두 모양의 단언은 코드 변경 없이 결과가 바뀐다.

- 제품이 벽시계로 찍은 값과, 테스트가 그 앞이나 뒤에 잰 벽시계 값의 순서
  (`recorded >= before`, `recorded <= datetime.now()`).
- 제품이 잇따라 남긴 두 기록의 순서(`second > first`). 초 단위로 자른 값은 역행이
  초 경계에 걸리면 앞 기록보다 이른 초가 된다.

실측(claunch-gkdp7): 방문 시각의 양 모서리를 재는 테스트가 red 영수증 10건, 박동
갱신을 재는 테스트가 1건 실패했다. 박동 건은 제품의 `now - last < 간격` 판정이 역행
때문에 음수 경과를 읽어 두 번째 쓰기를 건너뛴 것이었다.

쓰는 법:

| 상황 | 단언 방법 |
|---|---|
| 제품 모듈이 벽시계를 읽는다 | 그 모듈의 시계(`time`, `datetime`, `_utcnow` 같은 모듈 전역)를 테스트가 정한 시계로 바꾸고 정확한 값을 단언한다. 이 저장소의 도우미는 `tests/_wallclock.py`의 `set_wall_clock`이다 |
| 제품 함수가 `now`를 인자로 받는다 | 테스트가 `now`를 넘기고 그 값으로 단언한다 |
| 주입하려면 제품 서명을 바꿔야 한다 | 「기록 시각 >= 먼저 잰 시각 - 허용 오차」 한 방향만 둔다. 허용 오차는 관측 최대 역행(이 저장소는 `_wallclock.BACKSTEP_S`)이고 근거를 주석에 적는다. 상한 단언과 「시각이 기록된다」 검사는 그대로 둔다 |
| 경과·대기를 잰다 | `time.monotonic()`이나 `time.perf_counter()`로 잰다 |

벽시계가 다음 초로 넘어가기를 기다리는 루프(`while wall_seconds() == stamp`)는 이
문제를 해결하지 않는다. 루프가 끝난 뒤에 역행이 오면 같은 초로 돌아간다.

### 산문 문구를 단언하는 테스트를 쓰지 않는다 {#no-prose-asserts}

사람이나 에이전트가 읽는 글(워크플로 노드의 prompt·instructions·title·done_when,
프롬프트 팩 본문, 스킬 문서, `CLAUDE.md`·`AGENTS.md`·`docs/`, YAML 주석)에 어떤
문장·구절·숫자가 있는지를 재는 단언을 만들지 않는다(사용자 결정, claunch-3rngj).
이런 단언은 문구를 고치면 실패하고, 기능이 깨져도 문장이 그대로 있으면 통과한다.
문구 수정 하나가 스윕 실패, 수정 이슈, 문서 숫자만 고치는 회차로 이어졌다
(claunch-sbfsi.1.1: `CLAUDE.md`의 하네스 수 72→73).

측정(claunch-3rngj): 배포되는 문서·팩·워크플로 150개 파일에서 단어 사이 공백을 두 칸으로
바꾸기만 한 변이본에서 264개 테스트가 실패했다. 공백을 정규화한 뒤 비교하는 테스트
(`" ".join(s.split())`, `_flat`)는 이 변이에서 통과했고, 블록 스칼라에 폭 없는 공백을
넣은 두 번째 변이에서 174개가 더 실패했다. 공백 정규화는 산문 단언을 문구 변경으로부터
보호하지 못한다.

대신 재는 것:

| 대상 | 단언 방법 |
|---|---|
| 스텝 그래프 | 노드·스텝 id, 간선(next·goto), 선택지 이름, `returns` 스키마, 규칙 id가 노드에 전달되는지 |
| 실행되는 문자열 | `verify`·`run`·`probe`·`check`·`awaits`·`restart`의 명령, guard·`when`·`if` 식. 엔진이나 셸이 실행하므로 고정해도 된다 |
| 코드가 읽는 표지 | 다른 코드가 grep·파싱하는 줄 머리(예: `NO LANDING TARGET:`). `git grep`으로 `src/`에 읽는 쪽이 있는지 먼저 확인한다. 읽는 쪽이 없는 표지는 산문이다 |
| 조건부 렌더링·치환 | 기대 조각을 정의 파일에서 읽는다. 해당 갈래의 텍스트나 `${...}` 참조가 든 줄을 가져와 렌더 결과에 그 조각이 있는지(또는 없는지) 확인하고, 문장을 테스트에 다시 타이핑하지 않는다 |
| 사본 사이의 일치 | 두 사본(패키지 레이어와 프로젝트 레이어, 여러 워크플로가 공유하는 블록)을 서로 비교한다. 어느 한쪽 문장을 테스트에 적지 않는다 |
| 팩·도구의 존재 | 팩이 등록돼 있는지, `on_demand` 값, 도구 스키마. 본문 문장은 재지 않는다 |

프롬프트 안에 적힌 CLI 철자(`claunch beads close` 등)도 에이전트가 읽는 산문이다.
프로그램이 그 줄을 꺼내 실행하거나 파서로 검사하는 테스트만 남긴다.

문서에 수치(하네스 수, 수집 건수)를 적으면 그 수를 재는 테스트가 따라 생긴다.
수치는 문서에 적지 않고, 읽는 법(어느 목록을 세는지)을 적는다.

**스스로 점검하는 법**: 새로 쓴 테스트가 산문을 붙잡고 있는지 의심되면, 대상 문서의
단어 사이 공백 하나에 폭 없는 공백(U+200B)을 넣고 그 테스트를 돌린다. 빨강이면 산문
단언이다. 명령·식이 든 줄은 건드리지 않는다. 그 줄을 바꾸면 컴파일 단계에서 실패해
산문 단언과 구별되지 않는다.
