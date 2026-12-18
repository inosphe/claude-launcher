# 세션 헤더바 — 세션 화면의 한 줄 헤더

이 문서는 대시보드의 「세션 헤더바」가 무엇을 가리키는지 확정한다. 이 이름은
여러 막대(rail 머리, 폰 상단 바, 알림 strip)와 섞여 쓰여 왔고, 그 구분이
없으면 「이 표시를 세션 헤더바에 둔다」 같은 지시가 어느 요소를 말하는지
정해지지 않는다.

## 정의

**세션 헤더바는 한 세션의 화면 맨 위에서 그 세션의 이름·정체·상태·조작을
담는 막대다.** 컨트롤은 항상 한 줄에 서고 줄바꿈으로 둘째 줄이 생기지 않는다.
한 줄짜리 상태 표시
(착지 진행 상세, 런 시작 실패 문장)는 이 막대 안이 아니라 **막대 바로 아래의
행 대역**에 선다(`claunch-y3fxf.1`, 2026-11-25 사용자 지시). 예전의
`landing-open` 둘째 줄 확장(`claunch-pens8`)은 없어졌다. 막대 높이가 늘어나는
예외는 하나다 — 리더 착지 큐 줄(`#term-landingq`)이 서는 동안(`landingq-open`)
그 줄이 메뉴 줄 아래 예약된 띠에 절대 배치되어 아래 여백이 `--lq-row`만큼
늘어난다. 컨트롤이 그 띠로 흐르지는 않는다. DOM에서는
`#term-header`이고, 세션 화면(터미널)과 그 세션의 트랜스크립트 화면 위에 선다.
캔버스(부유 창)의 타일은 같은 막대의 사본을 하나 더 마운트한다 — 타일 사본은
`term-*` id가 없어 화면의 행 대역(`#term-landing-row` 등)을 쓸 수 없으므로,
`landing-wait.js`가 그 타일 헤더 사본 안에 같은 모양의 행을 하나 만들고
(`.tile-landing-row`), sub procedure 줄도 `subprocs.js`가 같은 자리에
`.tile-subproc-row`를 만든다. 컨트롤의 크기와 동작은 두 사본이 같다
(`claunch-t7mqq.1`, `claunch-y3fxf.1`, `claunch-y3fxf.1.3`).

- 마크업의 정본은 `src/claude_launcher/web/static/index.html`의
  `<template id="term-header-template">` 안 `#term-header`다. 화면의 복사본은
  `#term-header-host`에, 타일의 복사본은 `web/static/session-header.js`가
  `data-sh` 이름으로 마운트한다(타일 사본은 `term-*` id를 갖지 않는다).
- 어느 페이지에서 서는지는 `app.js`의 `sessionLineOnPage`가 정한다: `terminal`
  페이지, 그리고 같은 로컬 세션을 읽는 `log`(트랜스크립트) 페이지. 다른 페이지,
  다른 세션의 트랜스크립트, 원격 shadow 트랜스크립트에서는 내려간다
  (`syncTermHeader`).

## 무엇을 담는가

한 줄 위에서 왼쪽부터, 대표적으로:

- `#term-title` — 세션 이름(클릭하면 복사). `#term-handle`은 메시가 부르는
  handle이 이름과 다를 때의 그 이름, `#term-note`는 읽는 사람이 단 메모의 유무.
- `#term-landing-strip` — 착지 관련 두 표시가 사는 컨테이너(아래 「착지 상태」).
- `#term-defupdate` — 실행 중인 런이 새 워크플로 정의를 받을 수 있을 때의 `⇧`.
- `#term-fatal` — 다음 런이 시작하지 못했을 때의 빨간 배지.
- `#term-subproc` — 어태치된 세션의 런이 sub procedure 안에 있을 때의 **아이콘
  버튼 하나**(`⤷`, 폴백이면 `⤷⚠`). 글자 라벨은 막대에 두지 않는다 — 절차 이름이
  라벨이던 시절 그 라벨이 막대 폭을 최대 260px까지 먹었다(`claunch-y3fxf.1.3`,
  2026-11-25 사용자 지시). 누르면 막대 아래 행(`#term-subproc-row`)이 서고 다시
  누르면 사라진다. 폰처럼 막대와 행 대역이 숨은 자리에서는 이 버튼이 예전
  동작(패널 열기)을 유지한다.
- 조작·상태: `#term-goto`(레일에서 이 세션 카드로 이동), `#term-pin`(탭 고정),
  `#term-status`, 그 밖의 pane·뷰·도구 버튼. 처리량과 상태 표시는 헤더가 아니라
  터미널 위 TPS 오버레이(`#term-tps-overlay`)가 맡는다.

폭이 좁아지면 `web/static/toolbar.js`가 덜 중요한 컨트롤부터 `⋯` 메뉴로
접는다. `#term-goto`·`#term-landing-strip`·`#term-fatal`은 `ROW_PINNED`라
접히지 않는다. `toolbar.js`의 `rowItem`은 `#term-landingq` 하나만 행 항목으로
본다 — 그 줄은 `landingq-open`일 때 헤더의 아래 띠에 서는 줄이므로, fitter가
그 폭을 행 항목으로 세면 다른 컨트롤이 글리프·메뉴로 밀려난다
(`claunch-mlarx.1.3`). 착지 상세의 옛 `landing-open` 갈래는 없어졌으므로
`#term-landing-strip`은 행 항목이 아니다(`claunch-y3fxf.1`).

이름·정체·조작은 막대가 담고, **상태 한 줄은 막대 아래 행 대역이 담는다**:
`#term-fatal-row`(런 시작 실패)와 `#term-landing-row`(착지 상세)가
`#term-queued` 위에 나란히 서고, 둘 다 `status-row.js`가 그린다. 그 아래
`#term-subproc-row`가 한 줄 더 선다 — 막대의 `⤷` 버튼이 토글하며, 문장은
`sub procedure <이름> (call <id>) from task <노드> · mode: <모드>` 꼴이고
폴백이면 그 사유까지 싣는다(`claunch-y3fxf.1.3`). 순서는 이 회차의 결정
(`d-row-order`: 원인을 먼저 읽게 fatal을 위에)을 따르므로, 가장 급하지 않은
이 줄이 맨 아래다. 행의 `⤷ pane` 동작이 sub procedure 패널을 연다.

행을 하나 더할 때는 `app.js`의 `NOTICE_BARS`에 그 id를 함께 올린다 — 알림
카드는 그 목록을 훑어 마지막 bar 아래에 서므로, 빠진 행은 헤더 바로 아래에서
시작해 카드에 덮인다(`tools/web`의 `subprocrow_check.js`가 이 등재를 잰다).

## 착지 상태 — 이미지의 그 줄

「리더 접수 대기 1/1(등록 순) · 예상 미정 · 큐 등록됨 · 리더 접수 대기」 같은
한 줄은 세션 헤더바 안 `#term-landing-strip`의 `#term-landing`(`<details>`)이
그린다. 값은 데몬이 rail 행에 싣는 `landing_wait`이고, `web/static/landing-wait.js`가
`<summary>`(짧은 상태 낱말·순번)와 아래 행(전체 문장과 메시지)을 쓴다.
방향은 「이 세션 자신의 착지 요청이 어디쯤인가」다.

`#term-landing`을 누르면 **헤더바 아래 행**(`#term-landing-row`)이 서고, 다시
누르면 사라진다(`claunch-y3fxf.1`, 2026-11-25 사용자 지시). 착지 상세 토글은
헤더바의 높이를 바꾸지 않는다 — 예전의 둘째 줄 확장(`landing-open`,
`claunch-pens8`)과 헤더 안 인라인 `<pre>` 패널은 없앴다. 리더 큐 줄
(`#term-landingq`)이 서는 `landingq-open`은 다른 기능이고, 「정의」에 적은 대로
아래 띠를 예약한다. 행은 `status-row.js`가 그리고, 첫머리에
`summary` 전체(처리 시작 예상, `갱신 필요`·`소유 세션 중지`·`연결 끊김`)를,
이어서 메시지를 한 줄로 싣는다. 나머지 상세(담당·이슈·커밋·PR·시각)는 그
행의 `title`에 있다.

`#term-landing`은 **버튼 하나 크기의 고정 크기 컨트롤**이다 — 화면 사본과
캔버스 타일 사본이 같다. 라벨은 짧은 상태 낱말과 순번(`대기 3/7`,
`미리보기 2/2`)뿐이고, 전체 문장은 컨트롤의 `title`에 있다. 크기는
`style.css`의 `.term-landing summary`가 고정 폭·높이로 잡고 넘치는 글자는
말줄임으로 자른다. 폰에서는 같은 컨트롤이 `#mobile-landing`으로 서고 그
행이 `#mobile-landing-row`다.

`<details>`/`<summary>`를 그대로 쓰는 이유는 토글·키보드·`toggle` 이벤트가
플랫폼의 것이기 때문이다. `landing-wait.js`는 라벨과 `title`을 쓰고 행을
채운다. `#term-landing`이 다른 세션의 것과 바뀌면 접힌 채로 그려지므로
행도 함께 내려간다.

캔버스 타일 사본도 같은 컨트롤과 같은 행을 받는다(`claunch-t7mqq.1`,
`claunch-y3fxf.1`). 그 사본은 `term-*` id가 없으므로 `landing-wait.js`가
`SessionHeader.mounts`의 id 없는 사본들을 돌며 `[data-sh="term-landing"]`을
찾아 채우고, 어느 세션의 것인지는 타일 노드의 `data-session`
(`canvas-page.js`의 `addTile`)에서 찾는다 — 화면 사본이 선택된 세션의 값을
쓰는 것과 달리, 타일은 **자기 세션**의 값을 쓴다. 타일에는 행 대역이 없으므로
`landing-wait.js`가 그 타일의 헤더 사본(`.canvas-tile-head`) 안에
`.tile-landing-row`를 하나 만들어 쓰고, 접으면 그 행도 내려간다.

타일의 컨트롤을 누르는 것은 **그 타일의 일**이다. 예전에는 타일 헤더의
press가 `forwardHeaderPress`로 넘어가 `location.hash`를 세우고 세션 화면으로
이동했다(사용자가 의도하지 않은 동작으로 지적했다). `landing-wait.js`가
캡처 단계에서 그 press를 멈추고, 기본 동작(접기/펼치기)은 그대로 둔다.


### 한 줄 상태 표시 — 한 컴포넌트

헤더바 아래 행 대역(`#term-timers`·`#term-cflow`와 같은 자리)에 서는 한 줄
상태는 모두 `status-row.js`가 그린다(`claunch-y3fxf.1`, 2026-11-25 사용자
지시 「전부 개별적으로 만들지 말고 추상화하자. 닫기 버튼등도 공통으로 하고
색상과 kind 정도면 바꿔서」). 호출은 `StatusRow.apply(box, {kind, tone,
text, title, dismiss, actions, ttl})`이고, 요소 자신의 클래스·자리는 부르는
쪽이 정한다. 색은 `tone` 하나에서만 나오고(`status-line-neutral|info|warn|
error|success`), 닫기는 `dismiss` 하나가 정한다(`click` 줄 전체 클릭,
`button` ×, `auto` ttl만, `none` 부르는 쪽이 닫는다).

런 시작 실패(`#term-fatal`)도 이 행을 쓴다: 배지는 `fatal: run start failed
(<워크플로>)`만 말하고, 실제 오류 문장은 `#term-fatal-row`에 상시 한 줄로
선다(사용자 선택 B). 행의 ×는 배지의 ×와 같은 레코드를 정리한다
(`POST /api/flow-nudges/<id>/resolve`).

터미널 위 띠(`#term-notice`)도 같은 컴포넌트를 쓴다 — 받은 문장을 싣고,
클릭하면 즉시 닫히며, 잘린 문장 전체는 `title`에 남는다.

**여러 줄을 그리는 strip 네 개는 `StatusRow.frame(box, {kind, tone, title,
dismiss, palette, role})`를 쓴다**(`claunch-y3fxf.1.2`): `#term-queued`(대기
알림 띠 + 펼침 목록 + `deliver now`), `#term-window`(창 행 + 판정 버튼 +
부하 줄), `#term-timers`(타이머 칩 여럿), `#term-cflow`(질문 + 답변 버튼).
이 넷은 각자 `#term-*` 규칙으로 배치되고 바뀐 부분만 다시 그리므로, 자식을
컴포넌트에 넘기면 배치가 바뀐다 — 그래서 `frame`은 furniture만 가진다:
`kind-<kind>` 클래스, `tone`이 정하는 role(`error`만 `alert`, `role: "keep"`은
마크업이 선언한 role을 그대로 둔다 — `#term-cflow`는 `region`이라 그 자리를
빼앗으면 랜드마크에서 빠진다), `hidden` 토글, `title`, 그리고 누르면 닫히는
배선(`dismiss: "click"`). 색은 각자의 `#term-*` 규칙이 정하므로 `frame`은
`palette: true`를 받았을 때만 `status-line-<tone>`을 붙인다 — 이 넷은 붙이지
않는다. 내리는 것은 `StatusRow.hide(box)`다.

두 호출 모두 `typeof StatusRow.frame === "function"` 가드를 인라인으로 두고
`else`에서 예전처럼 `hidden`을 직접 만진다. 이유는 둘이다: 캐시된 옛
`status-row.js`를 쓰는 페이지에서도 띠가 서고 사라져야 하고, 이 네 렌더러를
함수 단위로 잘라 쓰는 하네스(`queued_check`·`termwindow_check`·
`termtimers_check`·`termcflow_check`)의 컨텍스트에는 `StatusRow`가 없다.
헬퍼 함수 하나로 묶지 않은 것도 그 하네스 때문이다 — 헬퍼를 쓰면 네 하네스의
의존 목록에 그것을 더해야 하고, 그러면 그 하네스들이 기준 커밋에서는 돌지
않는다(`statusframes_check.js`가 이 가드 자체를 잰다).

같은 strip의 옆자리 `#term-landingq`(버튼 `#term-landingqbtn`)는 반대 방향으로,
리더가 쥔 착지 요청 큐(「나에게 무엇이 쌓였나」)를 보여 준다 — `app.js`의
`renderTermLandingQ`가 rail 행의 `landing_queue`로 그린다. 두 표시를 한
컨테이너로 모은 것이 `claunch-mlarx.1`이다.

## 다른 막대와의 구분

- **rail 머리(`#rail-title`)** — 왼쪽 세션 목록(rail) 위의 앱 제목·전역
  버튼. 세션 하나의 헤더가 아니다.
- **폰 상단 바(`#mobile-top`)** — 폰에서 `#term-header`가 내려간 자리를 대신하는
  상태 줄(☰·세션 이름·배지). 폰에서는 착지 줄이 `#mobile-landing`으로 옮겨
  선다(`landing-wait.js`가 두 id를 함께 채운다).
- **알림 strip(`#notices`/`#notice-head`)** — 이벤트 카드가 쌓이는 곳. 세션의
  상시 상태를 보여 주는 막대가 아니다.
- **캔버스 타일 헤더** — `#term-header`의 사본이다. id 대신 `data-sh` 이름을
  쓰며, 착지 컨트롤은 화면과 같은 **버튼 크기 고정 컨트롤**이고 그 사본의
  헤더 안 `.tile-landing-row`가 상세 한 줄을 맡는다(`claunch-t7mqq.1`,
  `claunch-y3fxf`, `claunch-y3fxf.1`). 컨트롤을 눌러도 세션 화면으로
  이동하지 않는다.

## 근거와 시험

- 배치(착지 strip이 `#term-header` 안에 있고 두 착지 표시가 한 컨테이너를
  쓴다): `tests/web/landingstrip_check.js`(node 전용).
- 착지 줄의 상태 낱말·순번·만료·전환·텍스트 처리, 그리고 캔버스 타일
  사본이 자기 세션의 값을 받는지: `tests/web/landingwait_check.js`(node 전용)
  과 브라우저 하네스 `tests/web/landingwait_browser.cjs`.
- 한 줄 상태 컴포넌트의 계약(tone→클래스·role, title, dismiss 네 가지,
  action과 닫기의 구분, ttl 하나): `tests/web/statusrow_check.js`(node 전용).
- 여러 줄 strip이 쓰는 `frame`의 계약(자식·배치를 건드리지 않음, `kind-*`,
  tone→role, `role: "keep"`, `palette` opt-in, 누르면 닫기)과 네 렌더러가
  실제로 그 호출을 지나는지, `NOTICE_BARS` 등재가 유지되는지:
  `tests/web/statusframes_check.js`(node 전용). 네 strip의 동작 자체는
  `queued_check`·`termwindow_check`·`termtimers_check`·`termcflow_check`가
  계속 잰다 — 이번 변경은 그 넷의 단언을 고치지 않았고, 기준 커밋
  `44cbbf9c5`와 옮긴 뒤 트리에서 같은 파일이 green이다.
- `rowItem`이 리더 큐 줄(`#term-landingq`)을 행 항목에서 빼는지(그 줄이 선
  동안 fitter가 그 폭을 세지 않는지): `tests/web/toolbarreach_check.js`(node 전용).
- sub procedure 컨트롤이 **막대에 라벨을 두지 않는지**(글리프 2자 이하, 고정 폭,
  `max-width: 260px` 없음)와 그 버튼이 `#term-subproc-row`를 토글하는지, 캔버스
  타일 사본이 자기 세션의 값으로 같은 행을 그리는지: `tests/web/subprocrow_check.js`
  (node 전용). 컨트롤 자체의 계약(요약 문구·폴백·패널)은 `tests/web/subprocs_check.js`.
- 정의의 출처: 같은 지시가 gds6 워크스페이스(`gds6-91km`, 세션 s7403)에서도
  있었고, 거기서 「세션 헤더바」를 세션 패널의 머리줄로 정의해 claunch의
  `landing-wait.js`를 이식했다(claunch-t7mqq).
