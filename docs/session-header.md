# 세션 헤더바 — 세션 화면의 한 줄 헤더

이 문서는 대시보드의 「세션 헤더바」가 무엇을 가리키는지 확정한다. 이 이름은
여러 막대(rail 머리, 폰 상단 바, 알림 strip)와 섞여 쓰여 왔고, 그 구분이
없으면 「이 표시를 세션 헤더바에 둔다」 같은 지시가 어느 요소를 말하는지
정해지지 않는다.

## 정의

**세션 헤더바는 한 세션의 화면 맨 위에서 그 세션의 이름·정체·상태·조작을
담는 막대다.** 평상시에는 한 줄이고, 착지 진행 상세(`#term-landing`)를 펼치면
`landing-open` 상태가 되어 막대가 둘째 줄로 늘어나 상세가 그 줄을 쓴다
(`claunch-pens8`). DOM에서는 `#term-header`이고, 세션 화면(터미널)과
그 세션의 트랜스크립트 화면 위에 선다. 캔버스(부유 창)의 타일은 같은 막대의
사본을 하나 더 마운트하며, 타일 사본은 `term-*` id가 없어 이 확장은 하지
않는다 — 대신 착지 줄 자체는 타일 헤더에도 서고, 상세는 띄운 패널이 맡는다
(`claunch-t7mqq.1`).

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
- 조작·상태: `#term-goto`(레일에서 이 세션 카드로 이동), `#term-pin`(탭 고정),
  `#term-status`, `#term-tps`(처리량), 그 밖의 pane·뷰·도구 버튼.

폭이 좁아지면 `web/static/toolbar.js`가 덜 중요한 컨트롤부터 `⋯` 메뉴로
접는다. `#term-goto`·`#term-landing-strip`·`#term-fatal`은 `ROW_PINNED`라
접히지 않는다. 착지 상세가 펼쳐진 동안(`landing-open`)에는 `toolbar.js`의
`rowItem`이 `#term-landing-strip`을 행 항목에서 빼, 그 줄이 폭 맞춤 대상이
되지 않고 둘째 줄 전체를 쓴다(`claunch-pens8`).

## 착지 상태 — 이미지의 그 줄

「리더 접수 대기 1/1(등록 순) · 예상 미정 · 큐 등록됨 · 리더 접수 대기」 같은
한 줄은 세션 헤더바 안 `#term-landing-strip`의 `#term-landing`(`<details>`)이
그린다. 값은 데몬이 rail 행에 싣는 `landing_wait`이고, `web/static/landing-wait.js`가
`<summary>`(상태·순번·예상 시작)와 펼친 `<pre>`(상세)를 쓴다. 방향은 「이 세션
자신의 착지 요청이 어디쯤인가」다.

`#term-landing`을 펼치면 막대가 둘째 줄로 늘어난다: `landing-wait.js`의
`syncOpenRow()`가 `<details>`의 열림 상태에 따라 `#term-header`에
`landing-open`을 토글하고, `style.css`가 그 상태에서 `#term-header`를
`flex-wrap: wrap`으로, `#term-landing-strip`을 `flex: 1 0 100%`로 두어
펼친 `<pre>`(상세)가 둘째 줄 전체를 쓴다(더 이상 헤더 위에 뜨는 팝업이 아니다,
`claunch-pens8`). `#term-landing`이 다른 세션의 것과 바뀌면 접힌 채로 그려지므로
(`landing-wait.js`가 `dataset.session`으로 비교한다) 확장도 함께 풀린다.

캔버스 타일 사본도 같은 착지 줄을 받는다(`claunch-t7mqq.1`). 그 사본은
`term-*` id가 없으므로 `landing-wait.js`가 `SessionHeader.mounts`의 id 없는
사본들을 돌며 `[data-sh="term-landing"]`을 찾아 채우고, 어느 세션의 것인지는
타일 노드의 `data-session`(`canvas-page.js`의 `addTile`)에서 찾는다 — 화면
사본이 선택된 세션의 값을 쓰는 것과 달리, 타일은 **자기 세션**의 값을 쓴다.
타일에는 `landing-open` 확장을 걸지 않는다(id 기반이라 사본에는 설 수 없다):
타일의 상세는 그 타일이 띄우는 패널이 보여 준다. 그 패널은 창에 잘리지
않도록 뷰포트에 고정되고(`style.css`의 `.canvas-tile-head .term-landing pre`
— 타일 창 `.float-win`은 `overflow: hidden`이라 절대 위치 패널은 창
가장자리에서 잘린다), 열릴 때 `placeTilePanel`이 뷰포트 안으로 밀어 넣는다
(아래에 자리가 없으면 줄 위로 뒤집는다). 밖을 누르면 닫힌다.

타일의 줄 자체는 **버튼 크기의 고정 크기 컨트롤**이다(`claunch-y3fxf`).
화면 사본이 「상태 · 예상 · 메시지 앞 80자」를 한 줄로 쓰는 반면, 타일은
짧은 상태 낱말과 순번(`미리보기 2/2`, `대기 3/7`)만 쓰고 메시지는 싣지
않는다 — 타일 폭에서 긴 문장은 옆 도구 버튼을 밀어냈다. 크기는
`style.css`의 `.canvas-tile-head .term-landing summary`가 고정 폭·높이로
잡고, 넘치는 글자는 말줄임으로 자른다. 전체 한 줄은 그 컨트롤의 `title`에
있고, 메시지 원문과 나머지 항목은 펼친 패널에 있다. 그 한 줄이 패널에는
빠지지 않는다 — 접힌 컨트롤이 줄인 것(처리 시작 예상, `갱신 필요`·`소유
세션 중지`·`연결 끊김`)은 패널 첫 줄이 그대로 싣는다(`claunch-y3fxf`
재작업, 1차 리뷰 지적). `title`만 두면 터치 기기에서는 그 정보를 읽을
자리가 없기 때문이다.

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
  쓰며, 착지 줄은 그 이름으로 찾아 채워지고 **버튼 크기 고정 컨트롤**(상태
  낱말 + 순번)로 줄어 서며 상세는 띄운 패널이 맡는다(`claunch-t7mqq.1`,
  `claunch-y3fxf`). `landing-open` 둘째 줄 확장은 이 사본에 서지 않는다.

## 근거와 시험

- 배치(착지 strip이 `#term-header` 안에 있고 두 착지 표시가 한 컨테이너를
  쓴다): `tests/web/landingstrip_check.js`(node 전용).
- 착지 줄의 상태 낱말·순번·만료·전환·텍스트 처리, 그리고 캔버스 타일
  사본이 자기 세션의 값을 받는지: `tests/web/landingwait_check.js`(node 전용)
  과 브라우저 하네스 `tests/web/landingwait_browser.cjs`.
- 정의의 출처: 같은 지시가 gds6 워크스페이스(`gds6-91km`, 세션 s7403)에서도
  있었고, 거기서 「세션 헤더바」를 세션 패널의 머리줄로 정의해 claunch의
  `landing-wait.js`를 이식했다(claunch-t7mqq).
