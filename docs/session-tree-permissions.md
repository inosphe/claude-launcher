# 세션·워크트리 권한 층 (claunch-bxqxw)

> **측정 요약(2026-12-10).** 워크스페이스 게이트는 2026-10-12~12-01에 68회
> 열렸고, 답이 있는 67회는 모두 사람(`channel: human`)이 답했다. 소유 기록을
> 바꾸는 take-over·override 선택은 0회다(런 저널 12,229개에 `workspace_tree_effect`
> 0건). 그러므로 이번 결함(claunch-v3on9, claunch-5w4fg)은 「게이트 알림이
> 사람에게 닿지 않음」이 아니다. 결함은 **소유 거절(`tree_guard`) 경로에 사람이
> 처리할 요청이 없음**이다(2.2).

이 문서는 cflow v2 런이 작업 트리에 쓰는 것을 막거나 허용하는 장치를 한곳에
정리한다. 층마다 무엇을 막는지, 누가 어디서 바꾸는지, 사람이 그 사실을 어디서
보는지를 적는다. 설계의 정본 결정은 claunch-fnu6g(D·D3·D6·D7·D9, E)이고 이
문서는 그 결정을 바꾸지 않는다.

## 1. 층

| 층 | 저장 위치 | 막는 것 | 바꾸는 주체와 경로 |
|---|---|---|---|
| 세션 access `ro`/`rw` | 세션 정의 `SessionDef.access`; 기본값은 `tree_access.default_access`(quick-fork·reviewer·coordinator 역할·위치 기록) | `ro` 세션의 트리 쓰기 노드 전부(런 시작 검사와 `tree_guard` 진입) | 사람: 세션 상세 패널 Flags의 ro/rw 버튼 → `POST /api/sessions/<n>/access`. 쿠키 로그인만 받고 토큰·에이전트 요청은 403(`api.h_session_access_set`) |
| 워크트리 소유 기록 | `<daemon dir>/trees.json` 의 `owner`·`co_writers` (`daemon/tree_access.py`) | 소유자도 공동 작성자도 아닌 세션의 링크 워크트리 쓰기; 공동 작성자의 `git.commit`·`git.branch`(D6) | 데몬: 스폰·백필이 `record_owner`, 시작하지 못한 세션만 `release_owner`. 사람: 워크스페이스 게이트의 `take-over`(소유자 교체)·`override`(공동 작성자 부여) 답 → `runtime._gate_tree_effect`. 이 회차 전까지 이 두 함수의 호출자는 그 한 곳뿐이다 |
| `tree_guard` | 없음(판정만) — `cflow2/tree_guard.py` | 노드 진입: 위 두 층을 대조해 거절. 노드 종료: effects 밖의 HEAD·브랜치·index 변화 | 바꿀 것이 없다. 위 두 층을 바꾸면 판정이 바뀐다 |
| 워크스페이스 게이트 | 런 상태의 ask(`improv-worker-v2` `workspace-gate`) | 작업 위치가 이 회차의 일과 맞지 않을 때(점유·저장소·브랜치 축) 진행 | 사람(대시보드 대기 카드, `claunch cflow2 approve`), 또는 트리 소유자(D7 후보) |
| 그 밖의 승인 카드 | 데몬 각 gate 모듈 | spawn·resume·kill·adopt·goto·reposync·restart·broadcast·fleet·meshjoin·스펙 import 워크스페이스 | 사람: 알림 패널(`NOTICE_SOURCES`, `web/static/app.js`) |

메인 체크아웃에는 소유 기록이 없어 소유 검사를 건너뛰고 access만 본다(D9).
소유자가 종료돼도 기록은 남는다(D3, `manager.py`의 exit 경로) — 되찾는 길은
사람의 take-over다.

## 2. 확인한 사실

### 2.1 워크스페이스 게이트는 사람에게 닿았다. take-over는 한 번도 쓰이지 않았다

측정: `~/works/*/.cflow2/runs/*/journal.jsonl` 과 `~/works/*/.claude/worktrees/*/.cflow2/runs/*/journal.jsonl`
12,229개 중 `"workspace-gate"`가 나오는 저널 59개를 읽었다(2026-12-10).

- 게이트 진입 68회(2026-10-12 ~ 2026-12-01). 모든 ask가 `fallback ... route: ask -> human`으로 사람에게 갔다.
- 답이 있는 67회는 모두 `by: user`, `channel: human`. 답: approve 31, current 21, new-worktree 9, retry 5, decline 1. 1회는 답 없이 남았다.
- 2026-12-02 이후 진입 0회.
- 저널 12,229개 전체에서 `workspace_tree_effect` 이벤트 0건 — take-over·override가 한 번도 선택되지 않았다. 소유 기록을 사람이 바꾼 적이 없다.

그러므로 「사람이 게이트 알림을 본 적이 없다」는 진술은 이렇게 고쳐 읽는다:
게이트 질문은 사람에게 갔고 답을 받았다. 소유 기록을 바꾸는 선택지(take-over·
override)는 사람에게 보인 적이 없거나 고른 적이 없다. 그리고 claunch-v3on9·
claunch-5w4fg의 상황(소유자 종료 트리)에서는 게이트 자체가 열리지 않았다(2.2).

### 2.2 tree_guard 거절은 사람에게 3분짜리 경고 토스트만 남긴다

- `runtime._tree_guard_enter`가 거절하면 노드는 `fail`로 끝나고(`_enter_body`) 런 상태
  `tree_violations`에 기록이 남는다.
- 사람 쪽 표시는 `cflow2_clock._tree_cards`의 `session.notify(text, ttl=180.0, level="warn")`
  하나다. 버튼이 없고 180초 뒤 사라지며, gate registry(`gates.db`)에도 알림 패널의
  대기 목록에도 오르지 않는다.
- 워크스페이스 게이트는 `workspace-check` 프로브의 불일치에서만 열린다. 프로브의
  점유 축은 소유 기록을 읽지만, v3on9에서는 그 프로브가 합치로 끝나고 그 뒤
  `branch-reuse`(`git.branch`) 진입에서 `tree_guard`가 거절했다. 거절과 게이트가
  서로 다른 단계에 있어 거절이 게이트를 열지 않는다.

### 2.3 거절 문구가 틀린 길을 안내했다

`tree_guard.entry_refusal`의 소유자 불일치 문구는 끝에 `tree_access.CHANGE_HOW`
(「세션 상세 패널의 ro/rw 토글」)를 붙였다. 그 토글은 세션 access를 바꾸고 소유
기록은 바꾸지 않는다. 그래서 s7487(claunch-5w4fg)과 s6451-ii(claunch-v3on9)는
access=rw인 채 같은 거절을 반복했다.

### 2.4 소유 기록을 고칠 사람용 API가 없다

`/api/trees`는 GET만 있다. `take_over`·`grant_co_writer`의 호출자는
`runtime._gate_tree_effect` 하나다. 공동 작성자를 해제하는 함수는 없다.

## 3. 바꾸는 것 (이 회차)

세부 모양은 plan decision(패널 모양, 요청 목록 범위, 거절 뒤 런의 동작)의 답을
따른다. 결정과 무관하게 지키는 것:

- 권한을 넓히는 동작(take-over, 공동 작성자 부여, rw)은 대시보드 쿠키 로그인만
  받는다 — `h_session_access_set`과 같은 검사(토큰 요청 403, 에이전트 actor 403).
- 거절 문구는 거절 사유에 맞는 길을 안내한다: access 거절은 ro/rw 토글, 소유
  거절은 상세 패널의 워크트리 권한(take-over·공동 작성자 부여), 공동 작성자의
  커밋 거절은 take-over.
- 소유 거절은 사람이 누를 수 있는 요청으로 남는다(토스트만으로 끝나지 않는다).

### 3.1 사용자 결정

| 결정 | 답 |
|---|---|
| d-panel | 상세 패널 Flags 아래 「권한」 절, 그리고 별도 「권한」 탭 |
| d-requests | 워크트리 권한 요청과 이 세션 런의 사람 대기 게이트. 두 목록은 따로 표시한다 |
| d-after-refusal | 요청을 만들고 노드는 지금처럼 실패한다. 승인되면 세션에 재시도 알림을 보낸다 |

### 3.2 구현

| 위치 | 내용 |
|---|---|
| `cflow2/tree_guard.entry_check` | 거절 문구와 함께 `reason`(`read-only`·`not-owner`·`co-writer`), `tree`, `owner`를 돌려준다. ro 거절은 `tree_access.CHANGE_HOW`(ro/rw 토글), 소유 거절은 `tree_access.TREE_CHANGE_HOW`(권한 절, `POST /api/trees/action`)를 안내하고 "ro/rw 토글은 소유 기록을 바꾸지 않는다"고 적는다. `entry_refusal`은 문구만 돌려주는 이전 이름이다 |
| `cflow2/runtime._tree_guard_enter` | 위 구조 필드를 위반 기록(`tree_violations`)에 함께 남긴다. 노드 실패 동작은 그대로다 |
| `daemon/tree_requests.py` | 요청 저장소(`<데몬 디렉터리>/tree-requests.json`). 세션·워크트리 쌍마다 대기 요청 하나. 승인(`take-over`·`co-writer`, 공동 작성자의 커밋 거절은 `take-over`만)은 `tree_access`로 기록을 바꾸고 세션에 `[claunch tree-request <id>]` 블록을 보낸다. 세션이 종료됐으면 `told: false`와 사유를 기록한다 |
| `daemon/cflow2_clock._tree_cards` | 소유 거절(`not-owner`·`co-writer`)을 읽으면 요청을 만들고 토스트 문구에 요청 id와 위치를 붙인다 |
| `daemon/tree_access` | `revoke_co_writer`, `related_to`(세션이 서 있거나 소유하거나 공동 작성하는 워크트리) |
| `daemon/api.py` | `POST /api/trees/action`(take-over·grant·revoke, 기록 있는 linked worktree만, 메인 체크아웃은 400), `GET /api/sessions/<n>/permissions`, `GET /api/permissions`, `GET /api/tree-requests`, `POST /api/tree-requests/<id>/approve|reject`. 쓰는 경로는 모두 쿠키 로그인만 받는다(토큰 403, 에이전트 actor 403) |
| `web/static/permissions-page.js` | 상세 패널 권한 절과 `#/permissions` 페이지를 그린다. 대기 목록은 ① 워크트리 권한 요청, ② 런의 사람 대기 게이트로 나눈다. ②의 답은 app.js의 `runGateButtons`(기존 approve/select 경로)를 쓴다 |
| `web/static/app.js` | Details 하위 탭 「권한」(All에는 다시 그리지 않는다), 알림 종류 `treereq`(카드와 패널 행), `#/permissions` 라우트 |

「별도 권한 탭」은 Details 하위 탭으로 구현했다. 모든 세션의 요청·게이트·소유 기록을 한 화면에 보는 `#/permissions` 페이지도 함께 두었다.
