# 결정 타임라인 (claunch-al7b9)

모든 세션의 결정과 보고를 하나의 XY 캔버스에 그린다. 사용자가 처리할 결정은 하나의 직렬화된 메인 줄에 놓인다.
대시보드의 rail 메뉴 **Timeline**(`#/timeline`, Mesh 바로 앞)이 이 페이지를 연다.

## 위치와 실행 (claunch-al7b9.3)

- 데몬이 서빙한다. 별도 프로세스·relay 터널·데모 비밀번호는 없다(사용자 결정 2026-11-10, th-4c735a 「A로 바로 통합」).
- 페이지: `GET /timeline/`(정적, `/`와 같은 취급). 자산: `web/static/timeline/*`(기존 `/static` 경로).
  대시보드의 `#/timeline`은 이 페이지를 iframe으로 띄운다. relay로 대시보드를 열면 같은 prefix 아래에서 열린다.
- 데이터: `/api/timeline/*`. 대시보드와 같은 `/api/` 인증(로그인 쿠키 또는 Bearer)을 거친다.
- 수집기는 페이지가 열려 있을 때만 돈다. 첫 `/api/timeline/*` 요청이 시작하고, 요청이 `IDLE_STOP`초(600) 없으면 멈춘다.
- 원장: `<런처 홈>/daemon/timeline/ledger.sqlite3`(`paths.daemon_dir()` 아래).
- 코드가 바뀌면 데몬 재기동이 있어야 반영된다(재기동은 사용자 명령). 정적 파일만 바뀐 경우 페이지가 해시를 보고 스스로 새로고침한다.

## 구조 (CQRS)

| 부분 | 파일 | 역할 |
|---|---|---|
| 데몬 접근 | `timeline/client.py` | 데몬 자신의 `/api/*`를 loopback으로 부르는 클라이언트. 주소는 `daemon.json`, 토큰은 데몬이 넘긴다. 토큰은 브라우저로 나가지 않는다 |
| Query 쓰기 | `timeline/collect.py` | 데몬 API를 폴링해 사건 원장에 정규화해 쓴다. 출처와 사건 키의 표는 모듈 docstring에 있다 |
| 읽기 모델 | `timeline/ledger.py` | SQLite `events` / `sessions` / `issues` / `refs` / `commands` |
| 투영 | `timeline/projection.py` | 레인 트리(세션 위상 또는 이슈 L1 parent-child), 밴드(카테고리 또는 project·mesh), 분화·합류 연결선 |
| Command | `timeline/commands.py` | 허용 목록 `gate.answer`, `qa.answer`, `ask.answer`, `thread.reply`, `thread.ack`, `session.input`. 원장에서 대상이 열린 결정인지와 선택지를 검사한 뒤 데몬 경로를 직접 만든다 |
| 라우트·수명 | `timeline/service.py` | 라우트 등록(`install`), 수집기의 지연 시작과 유휴 정지 |
| 화면 | `web/static/timeline/` | 빌드 단계 없는 JS와 SVG |

데몬 API로만 읽고 쓰는 경계는 그대로 두었다. 수집기와 명령은 데몬을 API로만 보므로 프로세스 밖으로 다시 옮길 때 바꿀 것이 없다.
명령은 데몬 토큰(Bearer)으로 나가고 `X-Claunch-Actor`로 보낸 주체를 밝힌다. 페이지에서 보낸 명령은 `user`이고, `/api/timeline/cmd`를 부른 요청이 이 헤더를 실었으면 그 값을 그대로 넘긴다(`service.request_actor`).

## 확정된 규칙

- **D1 메인 타임라인**
  - 결정의 x 위치는 발생 시각이다. 앞 점과 14px보다 가까우면 오른쪽으로 민다(선형 탐사).
  - 기호: ◇ 대기, ● 사용자가 처리, ○ 다른 경로로 닫힘(에이전트·응답자의 답, 기한 초과 취소, 런 종료 등. 패널의 「닫힘」 줄이 실제 경로를 적는다). 게이트가 `resolved`로 닫히면 수집기가 그 노드의 저널(`/api/cflow2/node`)에서 응답·선택·취소 이유를 읽는다. 닫힌 결정의 패널은 같은 세션이 지금 기다리는 결정으로 가는 버튼을 보인다.
  - 11건 이상 몰린 구간은 묶음 하나로 그린다. 구간 시작 전부터 대기 중인 결정은 왼쪽의 별도 블록에 모은다.
  - 커서는 가장 오래된 대기 결정에 둔다.
- **D2 토픽 축**: 묶음(`group`)은 셋이다(사용자 지정 2026-11-12, th-b8af04 「세션 위상으로 정렬해줘」).
  - `session`(기본): 레인은 세션이고, 그 세션이 이슈를 맡아도 레인은 하나다. 밴드 안의 순서는 spawn 부모 → 자식 트리이며, 자식은 부모 아래에 들여쓰기된다(부모를 점유한 레인이 가장 먼저 놓이고, 그 자식이 이어 붙는다 — Kahn, 동률은 mesh 역할 → 가장 오래된 대기 결정 → 가장 이른 활동). 밴드는 카테고리 노드 경로이고, 세션의 `session:<name>` 항목 → 그 세션이 맡은 이슈(`session.issue`, fleet 링크)의 항목 순으로 찾고, 없으면 「미분류」(맨 뒤 정렬)다.
  - `pm`·`cat`(이슈 트리): 레인은 beads 이슈다. 이슈가 없는 세션은 세션 레인이 된다. `pm`의 밴드는 (project, mesh)이고 `cat`은 카테고리다. RAG 유사도는 아직 구현하지 않았다. project는 배경 띠, mesh는 경계선으로 그린다.
- **결정 등급**: 0 긴급·마감 임박(`fatal`·`urgent`·`expiring`), 1 기본(`blocking`), 2 미뤄도 됨(`deferrable`). 메인 줄 표시 한도는 등급 다음 오래된 순으로 채운다.
  - thread 보고(사용자 지정 2026-11-10): thread에서 사용자 글 사이의 에이전트 글 중 마지막 하나가 2등급 결정이다. 사용자가 그 뒤에 thread에 쓰면 닫히고, thread가 닫히면 다른 주체가 닫은 것으로 본다. 「읽음 처리」(`thread.ack`)는 데몬에 보내지 않고 이 원장에만 기록한다.
  - ←/→는 메인 줄의 모든 결정을 완료된 것까지 시간순으로, Shift+←/→(와 ◀ ▶ 버튼)는 응답할 대기 결정만(0~2등급 모두) 순회한다(사용자 지정 2026-11-10 11:20).
- **커서·포커스**(사용자 지정 2026-11-12, th-b8af04): 마지막 커서 위치(결정 키·레인·대기 목록 인덱스)를 `localStorage["claunch.timeline.cursor"]`에 저장하고, 페이지를 다시 열면 그 위치에서 시작한다. 항목이 사라졌으면 저장한 레인, 그것도 없으면 진입 포커스로 떨어진다. 커서 글리프에는 원판과 굵은 링을, 선택한 항목에는 옅은 원판을, 선택한 레인 행에는 배경과 강조 글자를 그린다. 버튼·셀렉트·확인 상자·세션 창 닫기 같은 상호작용 뒤에는 캔버스(`#canvas`, `tabindex=0`)로 포커스를 되돌려 화살표·`o` 단축키가 계속 닿는다. 세션 창이 떠 있는 동안과 포커스가 입력 필드에 있을 때는 빼앗지 않는다.
- **D3 범위**(2026-11-10 사용자 지시로 변경, th-4c735a: 「유사한 케이스도 항상 버튼이 표시되도록」): 대기 결정에는 항상 처리 버튼이 있다.
  - kill·spawn(resume 포함)·restart 승인 요청: 대시보드 알림 카드와 같은 데몬 경로로 답한다(`kill.answer`·`spawn.answer`·`restart.answer`). spawn의 Manual(폼)은 대시보드에 남는다.
  - 열린 승인 요청은 기본 필터(「내가 볼 세션만」)에서도 항상 메인 라인에 남는다. 요청이 가리키는 세션이 종료됐거나 필터 밖이어도 숨기지 않는다(`projection.ALWAYS_SHOWN`). 그 세션의 다른 결정(thread·gate·wrapup 등)은 계속 필터를 따른다.
  - 데몬이 더 이상 나열하지 않는 요청은 수집기가 닫는다(`주체 미기록`). 재기동 요청 슬롯은 하나뿐이고 경로에 id가 없으므로, `restart.answer`는 그 요청이 지금 슬롯을 가진 경우에만 보낸다(아니면 409).
  - plan·wrapup, 여기서 답할 수 없는 게이트 종류: 그 세션의 plan·wrapup·run 패널을 창으로 여는 버튼.

## 미룬 일

| 이슈 | 내용 |
|---|---|
| `claunch-al7b9.1` | 폴링을 이벤트 구독으로 바꾸기 |
| `claunch-al7b9.2` | 남은 승인(reposync, mesh join/wire)을 타임라인에서 처리하기 |
| `claunch-al7b9.4` | 범위가 제한된 토큰 |

## leader 착지 큐와 테스트 대기 창 (claunch-mlarx)

사용자 요청(2026-11-12): 각 leader-role 에이전트의 머지 요청/대기/큐/완료 이벤트와, leader-role을 포함해 모든 세션의
테스트 수행 waiting window를 타임라인에 표기한다.

- **착지 큐 사건**(`collect.landing`, 사건 kind `landing`, key `land:<run>:<issue>:<status>:<stamp>`)
  - 출처는 cflow v2 런의 `landing` 컬렉션이다. 현재 레코드(`/api/cflow2/run`의 `collections.landing.items`)는
    「지금 무엇이 기다리는가」만 말하고, 「언제 그 상태로 들어갔는가」는 런 저널의
    `collection_pushed`/`collection_set`/`collection_removed`에만 있다. 그래서 저널을 읽어 전이마다 사건 하나를 만든다.
  - key의 `<stamp>`는 컬렉션 레코드가 싣는 기록자의 epoch(`at`, 마이크로초)이다. 저널 꼬리는 흘러가므로
    배열 순번을 key에 넣으면 같은 전이가 매 주기 새 key가 되어 중복된다(실측: 순번 key로 4건이 13건이 됨).
  - 읽는 런: 메시 로스터(`meshes` 수집기가 원장에 쓴 것)가 `role: leader`로 부르는 세션의 런. 로스터가 아직 비었으면
    워크플로 이름에 `leader`가 든 런으로 대신한다. **런 상태(`done`)는 거르지 않는다** — 라운드가 끝난 리더 런도
    착지 큐를 쥐고 있고, 그 대기 항목이 사용자가 보려는 것이다.
  - 저널 꼬리(200건)가 이미 흘러간 레코드는 현재 레코드의 `since`로 표시 하나만 남긴다(`from_record`).
  - `session`은 리더의 세션이라 표시가 리더 레인에 놓인다. 프로젝션은 `leaders`(메시 로스터의 leader 세션 목록)를
    함께 내보내고, 페이지가 그 레인 라벨에 `leader`를 적는다.
- **테스트 창 구간**(`collect.window`, 사건 kind `span`, key `win:<grant>:<wait|hold>`)
  - `/api/window`(지금의 holders·queue)와 `/api/window/history`(7일 보관)를 함께 읽는다. history가 기록이고,
    현재 상태는 아직 끝나지 않은 구간을 열린 채로 보이게 한다.
  - 실행 하나가 구간 둘을 만든다: 대기(`requested_at`→`acquired_at`)와 점유(`acquired_at`→`ended_at`).
    끝나지 않은 구간은 `t_close`가 NULL이고 페이지가 「지금」까지 그린다. 대기하다 포기한 실행은
    `gave_up`으로 표시한다.
  - 레인은 실행의 `session`, 없으면 `requested_by`다. 지연 스윕은 세션이 없지만 리더의 실행이고,
    그 대기가 다른 모든 세션을 막는 바로 그 구간이라 아무 레인에도 두지 않으면 안 보인다.
- **그리기**: 대기 구간은 빗금, 점유 구간은 실선 띠로 그 세션 레인 위에 그린다. 착지 전이는 상태색 사각 글리프다
  (`LANDING_LABEL`: requested 요청, waiting 대기, deferred 보류, landed 완료, rejected 거절). 둘 다 결정이 아니라
  레인 표시이므로 메인 결정 줄에 올라가지 않는다. 헤더의 「테스트 대기 창」·「leader 착지 큐」 토글로 끌 수 있다.
- 두 사건 종류는 `events`가 아니라 `landings`·`spans`로 따로 실린다 — 한 표시가 두 번 그려지지 않게 한다.
