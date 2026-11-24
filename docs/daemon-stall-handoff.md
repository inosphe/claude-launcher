# 데몬 이벤트 루프 지연 최적화 — 인계 문서 (2026-11-20)

이 문서는 2026-11-20에 진행한 데몬 응답 지연 조사와 최적화 작업의 인계 기록이다.
남은 작업의 정본은 beads 이슈(에픽 `claunch-bbcux`, 하위 `.1`–`.3`)이고, 이 문서는 근거와 측정 방법을 담는다.
시각은 모두 `~/.claude-launcher/daemon/daemon.log`의 기록 시각이다.

## 1. 측정 방법

- 데몬의 `loop_lag` StallSampler가 이벤트 루프가 1초 이상 늦게 깨어날 때마다
  `event loop stalled: woke N s late`와 루프 스레드의 스택 샘플을 daemon.log에 남긴다.
- 데몬에는 HTTP 접근 로그가 없다. 어느 경로가 루프를 점유했는지는 스택 샘플의
  함수 이름으로만 판단한다. 1초 안에 끝난 처리는 기록에 남지 않는다.
- 집계 예시(분당 observer 스냅샷 샘플 수):

  ```
  awk '/^2026/{ts=substr($0,1,16)} /observer.py:[0-9]+ snapshot/{print ts}' \
      ~/.claude-launcher/daemon/daemon.log | uniq -c | tail
  ```

## 2. 측정 결과 (02:00–02:52)

stall 60건, 지연 합계 140초, 스택 샘플 1,240개.

| 원천 | 샘플 비중 | 상태 |
|---|---|---|
| `observer.snapshot` (`_dumps` 31%, search_records 행 조회 24%, DB 8%) | 약 60% | 임시 조치(폴링 주기 3600초). 근본 수정 필요 |
| `refgraph_store.Graph.add` (+ `count_unresolved` 2%) | 19% | 해결됨(`5e645955f`) |
| `spawn.make_worktree`의 git 호출 (spawn gate → `_spawn_child` → `stage_child`) | 8% | 해결됨(`5e645955f`) |

같은 시점의 다른 관측:

- `br list --all --limit 0 --json` 1회 실행에 79.42초, 최대 RSS 676MB, 출력 8.5MB.
  02:00 이후 br 시간 초과 269건. 보드 백엔드는 embedded dolt다.
- 데몬 RSS 7.3GB, 스레드 약 200개, 시스템 메모리 사용률 77%, load average 11–14.

## 3. 반영된 변경 (master, push 안 함)

| 커밋 | 내용 |
|---|---|
| `71d6d1e80` | observer 페이지 폴링 주기 10초 → 3600초(`observer.js`의 `OBSERVER_POLL_MS`). 임시 조치 |
| `5e645955f` | refgraph 스캔의 그래프 쓰기를 `asyncio.to_thread`로 이동. `SessionManager.stage_child_async` 추가: 워크트리 생성과 fork 대화 복사를 작업 스레드에서 실행하고, 이름 확정은 `_child_stage_lock`으로 직렬화. api.py의 호출 4곳(워크스페이스 동기화 시작, 자식 spawn, quick-fork, PR 모니터)이 이 함수를 사용 (claunch-8a2vp) |

적용 상태:

- 실행 중인 데몬은 02:56:52에 기동했다. `5e645955f`는 그 뒤의 커밋이므로 데몬 재기동 뒤에 적용된다.
  재기동은 사용자가 실행한다(CLAUDE.md).
- `71d6d1e80`은 정적 JS만 바꾼 것이라 브라우저 새로고침으로 적용된다.
  03:08 이후 observer 스냅샷 스택 샘플은 0건이다. 페이지가 닫혀 있는지는 확인하지 않았다.

검증:

- `tests/test_refgraph.py::test_a_scan_writes_the_graph_off_the_event_loop`,
  `tests/test_spawn_api.py::test_the_worktree_is_cut_off_the_event_loop`.
  두 테스트 모두 변경을 되돌리면 실패하는 것을 확인했다.
- 관련 회귀 7개 모듈(refgraph, spawn_api, reposync_workspaces, fork_affinity_api,
  spawn, workspec_workspace_cwd, session_seq): 364 passed.

## 4. 남은 작업

### 4.1 observer 스냅샷 비용 (우선순위 1, claunch-bbcux.1)

- 위치: `src/claude_launcher/daemon/observer.py`의 `Observer.snapshot`(730행 부근)과
  `install()` 안의 `snapshot` 라우트(816행 부근).
- 현상: 한 응답이 등록된 세션 전부(약 4,800개, 대부분 종료됨)를 순회한다.
  세션마다 `load_session`, `meshes_for_session`, `session.info()`를 부르고,
  실행 중 세션은 `_recorded`(search_records SQLite 조회)와 이벤트 정렬까지 한다.
  JSON 직렬화(`json_response`의 `_dumps`)도 루프에서 실행된다.
- 제약: 라우트 주석에 따르면 행이 루프의 다른 작성자와 dict(usage 미터, 이벤트 상세)를
  공유하므로, 그대로 스레드에서 직렬화하면 갱신 중인 값을 읽을 수 있다.
- 검토할 방안:
  - 종료된 세션의 light row를 세션별로 캐시하고 변경 시에만 다시 만든다.
  - `_recorded`의 SQLite 조회를 루프 밖에서 미리 읽어 둔다.
  - 루프에서 얕은 복사본을 만든 뒤 직렬화만 스레드로 옮긴다.
  - 종료 세션을 기본 응답에서 빼거나 페이지 단위로 나눈다(화면 요구사항 확인 필요).
- 완료 뒤 `OBSERVER_POLL_MS`를 원래 값(10초)으로 되돌릴지 결정하고,
  `tests/web/observer_browser.cjs`·`observer_operator_browser.cjs`의
  `(ms===10000||ms===3600000)` 조건을 정리한다.

### 4.2 `br list --all` 79초 (우선순위 2, claunch-bbcux.2)

- 위치: `src/claude_launcher/daemon/beads.py`의 `issues()`(2953행 부근)가
  `["list", "--all", "--limit", "0"]`로 보드 전체를 읽는다. 주석상 대시보드가 2초마다 요청한다.
  `issues_or_stale()`이 TTL 안에서는 캐시를 돌려준다.
- 현상: 1회 79.42초, RSS 676MB, 출력 8.5MB. br 시간 초과 269건(02:00 이후).
- 검토할 방안:
  - 닫힌 이슈를 기본 목록에서 빼거나 증분 조회(`--updated-since` 류)로 바꾼다.
  - 동시 요청이 br 프로세스를 여러 개 띄우지 않도록 같은 키의 조회를 하나로 합친다.
  - embedded dolt 쪽의 실행 시간 원인은 원인 미상이다. 보드 크기와 dolt GC 상태부터 측정한다.

### 4.3 현재 남은 주기적 stall (우선순위 3, claunch-bbcux.3)

- 07:09–11:55 사이 약 20분 간격으로 2초 안팎의 stall이 반복된다.
- 스택: `ctxsum.ContextSummary.tick` → `scan` → `SessionManager.list` → `_by_creation`
  (전체 세션 정렬)과 `mesh._worker`.
- `SessionManager.list()`는 호출마다 전체 레지스트리를 `created_at`으로 정렬한다.
  호출하는 쪽이 많으므로 정렬 결과 캐시(레지스트리 변경 시 무효화)를 검토한다.
- 20분 주기의 원인은 원인 미상이다.

## 5. 관련 작업 (같은 날, 완료)

| 커밋 | 내용 |
|---|---|
| `a63945637` | 5개 이상 세션 대상 브로드캐스트 승인 게이트, 메모리 80%/90% 보호 |
| `4731ba5c2` | pinned hold (claunch-oq0a8) |
| `fab9e94e7` | 메모리 거절 시 자동 재기동 backoff, 상한 60분 (claunch-1q1km) |
| `ddbaf2d1f` | 재기동 실패 시 briefing·run·메시지 보존 (claunch-d2j6e) |

미결: 버그로 종료된 cflow2 런 7개(s7393, s7098, s7391, s7394, s7399, s7402, s29-fs)는
사용자가 직접 복구한다.

## 6. 작업 시 주의

- 데몬 재기동·정지는 사용자에게 요청한다. 에이전트는 실행하지 않는다.
- 데몬 창 없이 테스트를 돌릴 때:
  `CLAUNCH_WINDOW_GRANT_ID=disabled CLAUNCH_WINDOW_CLASS=targeted CLAUNCH_WINDOW_ADVISORY_N=6`.
- 브라우저 하네스: `NODE_PATH=$(npm root -g)` 또는 npx 캐시의 `node_modules` 경로.
- 루프 밖으로 옮긴 처리는 메인 스레드에서 실행되지 않음을 확인하는 테스트와 변이 확인(되돌리면 실패)을 함께 둔다.
