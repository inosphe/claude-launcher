# 세션 쓰레드

claunch-doj98. 한 세션과 여러 서브토픽 대화를 터미널과 분리해서 하는 기능이다. 세션의 터미널은 하나의
스크롤백이라서, 본 작업 중에 다른 주제를 물으면 두 대화가 한 화면에 섞인다. 쓰레드는 주제마다 따로 저장되는
대화이고, 사용자는 세션의 분할 패널에서, 에이전트는 `thread_*` MCP 도구로 같은 쓰레드에 쓴다.

## 구성

| 부분 | 위치 | 내용 |
|---|---|---|
| 저장소 | `src/claude_launcher/threads/store.py` | 데몬 SQLite `daemon_dir()/threads.sqlite3`. 표 `threads`(세션, 제목, open/closed, 연 쪽, 마지막 seq, 에이전트가 읽은 seq, 사용자가 읽은 seq와 그 시각 `user_read`·`user_read_at`, 닫힌 순간의 seq `closed_seq`)와 `messages`(전역 seq, author `user`/`agent`, 본문, 첨부 이미지) |
| HTTP | `src/claude_launcher/daemon/threads_api.py` | `/api/threads` 라우트. 사용자 메시지를 세션 터미널에 전달 |
| MCP | `src/claude_launcher/threads_mcp.py` | `thread_list` / `thread_read` / `thread_reply` / `thread_ask` / `thread_open` / `thread_close` / `thread_invite` / `thread_uninvite` |
| 웹 | `src/claude_launcher/web/static/threads-pane.js` | 터미널 헤더 `▦ panes ▾` 목록의 `🗪 threads` 항목, 분할 영역(`#term-wf`)의 쓰레드 목록·대화·입력창 |

## 흐름

1. 사용자가 `🗪 threads` 패널에서 「+ 새 쓰레드」로 주제와 첫 메시지를 쓰거나, 기존 쓰레드에 메시지를 보낸다.
2. 데몬이 다음 블록을 세션에 전달한다(`queue_delivery`, 보류된 세션은 `wake_soon`으로 깨운다).

   ```
   [claunch thread th-1a2b3c "주제"] The user wrote in this thread:
     > 메시지
   Answer in the thread, not the terminal: thread_reply(thread_id="th-1a2b3c", text=...). ...
   ```

3. 에이전트는 `thread_reply`로 그 쓰레드에 답한다. 주제를 다시 이어갈 때는 `thread_read`로 읽는다 — 인자가 없으면 아직 읽지 않은 메시지와 그 앞 5개만 돌아오고, 더 앞은 `before`/`limit`로 읽는다(아래 「MCP 응답 크기」).
   에이전트가 먼저 주제를 열 때는 `thread_open`을 쓴다.
4. 패널은 3초마다 목록과 열린 쓰레드의 새 메시지를 읽는다. 에이전트의 마지막 메시지를 이 브라우저가 아직 보지
   않은 쓰레드에는 점(●)이 붙고, 헤더 버튼은 `has-news` 표시를 단다. 패널을 열면 표시가 지워진다.

## 규칙

- 사용자는 모든 세션의 쓰레드에 쓸 수 있다. 세션은 자기 쓰레드와 게스트로 초대된 쓰레드에만 쓸 수 있다(그 밖의 쓰레드는 403).
  게스트는 메시지만 쓸 수 있고 닫기·이름 변경·초대는 할 수 없다(아래 「게스트」).
- 누가 썼는지는 요청이 스스로 밝힌다(claunch-lgpaw): `X-Claunch-Actor: <kind>[:<name>]`가 정본이고,
  그다음 `X-Claunch-Session`(세션의 MCP 전송과, MCP를 잃은 에이전트가 직접 HTTP로 부를 때 싣는 헤더),
  그다음 본문 `session`이다. 두 헤더가 함께 와서 다르면 Actor를 쓰고 `actor-mismatch` 한 줄을 남긴다.
  메시지를 남기는 요청(`POST /api/threads/{id}/messages`)에서 헤더도 본문 세션도 없는 **베어러**는 400으로
  거절한다 — 조용히 사용자 글로 남기지 않는다. 이 판정은 글의 작성자를 기록하는 그 라우트에만 적용하고,
  나머지 쓰기 라우트(초대·닫기·음소거 등)는 그대로 둔다: 사람 셸의 `claunch thread mute`는 세션이 없어
  액터 헤더를 싣지 않으므로(`actors.env_header`), 거기서 거절하면 사람의 정상 조작이 막힌다.
  대시보드의 쿠키 글은 그대로 사용자다.
- 닫힌 쓰레드를 다시 여는 것은 **사용자의 글뿐**이다(claunch-8aw16.16). 소유 세션의 답장과 게스트의 메시지는
  기록되고 쓰레드는 닫힌 채로 남는다(게스트는 claunch-mgh8x). 닫힘은 사용자가 목록을 정리하는 수단이고, 에이전트의
  답장은 그 쓰레드의 메시지이지 목록에 다시 올릴 이유가 아니다 — MCP `thread_reply`는 그때 응답에
  `stayed_closed`(와 `closed_note`)를 실어 그 사실을 알린다.
- 닫힌 뒤 들어온 글은 숨기지 않는다: 쓰레드 행이 `closed_seq`(닫힌 순간의 `last_seq`)와 `new_posts`
  (`last_seq - closed_seq`, 열린 쓰레드는 0)를 싣고, 패널·쓰레드 페이지의 목록은 `new_posts > 0`인 닫힌 쓰레드를
  접힘 구역에 넣지 않고 「닫힘 · 새 글 N」 칩과 함께 항상 보여 준다. 그 밖의 닫힌 쓰레드는 목록 아래
  「닫힌 쓰레드 N개」 접힘 구역(기본 접힘)에 모인다.
  원격 게스트 쓰레드(다른 데몬이 소유한 쓰레드의 `remote_guests` 포인터)도 같은 규칙을 따른다: 호스트가
  포인터/meta에 싣는 `closed_seq`·`last_seq`로 이쪽에서 `new_posts`를 계산한다(claunch-b4myo). 호스트가 그 두 값을
  보내지 않았으면(구버전 데몬, 또는 두 컬럼이 생기기 전에 쓴 행) `new_posts`는 `0`이 아니라 `null`이고, 목록은
  `null`을 「모름」으로 읽어 그 행을 접지 않는다 — 모르는 수를 0으로 접으면 새 글을 가린다.
- 세션 하나당 열린 쓰레드는 50개까지다(`MAX_OPEN_PER_SESSION`).
- 세션이 종료(exited) 상태면 메시지는 쓰레드에 남고, 전달 블록은 세션별 journal
  `<세션 디렉터리>/thread-notices.jsonl`(`daemon/thread_notices.py`)에 `queued`로 쌓인다. 그 세션이 respawn되거나
  데몬 restore로 다시 launch되면 launch 훅이 큐를 오래된 순서로 타이핑하고 `sent`(또는 `failed`)로 기록한다.
  데몬이 재기동돼도 journal이 큐 그대로라 남는다. 응답은 `delivered`가 `true`, `hold`가 `"exited"`이고, 패널이
  「다시 시작하면 전달된다」고 표시한다. 잠든(held) 세션은 자동으로 깨어나므로 큐에 넣지 않고 `hold`가 `"asleep"`이다.
  보낸 응답의 `hold`는 그 순간의 값이라 세션이 깨어나 메시지를 받은 뒤에도 패널의 안내가 남았다(claunch-pb2gk).
  그래서 목록 응답 `GET /api/threads?session=<세션>`이 `hold`를 요청 시점에 다시 계산해 싣는다 — 보류가
  없으면 `null`이고 필드는 항상 있으며, 패널은 폴링마다 그 값을 대조해 보류가 풀리면 안내를 지우고 사유가
  바뀌면 문구를 바꾼다. 이 필드를 답하지 않는 데몬에서는 보낸 응답의 문구가 그대로 남는다(회귀 없음).
  `hold`가 `"exited-unqueued"`인 안내는 이 대조에서 빠진다(claunch-pb2gk.2): 그 메시지는 대기열에 들어가지
  못했으므로 세션이 재개돼도 전달되지 않고, 목록 응답이 `null`을 답하는 순간까지 지우면 「다시 보내기」 지시가
  사라진다. 안내는 새 전송이 응답을 대체할 때만 풀린다.
  세션 디렉터리를 지우면(`clear-sessions --logs`, 또는 archive) 그 디렉터리와 함께 큐도 사라진다.
- 목록 폴링의 변경 커서(claunch-8aw16.9, claunch-6vnkx): `GET /api/threads?session=<세션>`은
  `rev`를 싣고 `ETag` 헤더도 보낸다. `rev`는 응답을 만들지 않고 잴 수 있는 값들의 해시다
  (`threads_api.list_cursor`): 스레드 저장소 `stamp()`와 `list_stamp()`(행이 그리는 값 가운데
  `updated_at`을 일부러 건드리지 않는 것들 — `muted`, `topic_summary`/`topic_by`/`topic_at`, `agent_read`,
  로컬 `guests.read_seq`, 열린 ask의 nudge 상태 — 을 세션 단위로 센 집계), 열린 게이트 ask id와
  `thread_gates.signature_of`, 그리고 응답이 그리는 QA 링크 행·원격 게스트 행·`hold`. 커서가 클라이언트의 `since`와 같고 런 상태 캐시가
  모든 슬롯을 답할 수 있으면(`reused`) 서버는 `settled_gate_asks`(게이트마다 런 읽기)도 `threads.list`(행 조립)도
  부르지 않고 `{session, rev, unchanged: true}`만 답한다. 캐시가 빗나가거나 한 조각이라도 잴 수 없으면
  전량 답하고, 그 `rev`가 같으므로 다음 폴이 단락한다. 패널은 그 답을 받으면 화면과 캐시를 그대로 두고, 값이 바뀌면
  전체 목록으로 통째로 교체한다. 그래서 닫힘·삭제가 행 단위 병합 없이(tombstone 없이) 반영된다.
  **short answer의 근거는 `since` 하나다.** 사본을 들고 있지 않은 클라이언트는 커서를 보낼 수 없으므로
  short answer를 받을 일이 없고, `unchanged`를 「쓰레드 없음」으로 읽는 경로가 생기지 않는다.
  `If-None-Match`는 브라우저 자신의 재검증으로 다룬다 — 그 값이 지금 rev와 같으면 **304**와 `ETag`를 답하고,
  브라우저는 자기가 캐시한 본문을 쓴다. 패널도 사본 없이 short answer가 오면(프록시·스텁이 그럴 수 있다)
  그 답을 목록으로 쓰지 않고 커서 없는 전체 읽기를 한 번 더 한다.
  `since` 없는 요청의 응답은 이전과 같고 필드 `rev`가 더해질 뿐이다 — `threads-history` 화면처럼 커서를 쓰지
  않는 소비자는 영향받지 않는다. 이 변경이 줄이는 것은 전송·클라이언트 재렌더와, 단락 폴의 서버 작업
  (게이트 런 읽기와 행 조립)이다(측정: 같은 DB·같은 핸들러에서 48쓰레드 전체 답변 204,460 B → unchanged 답변 66 B;
  단락 경로의 서버 시간은 합성 저장소 50쓰레드×20메시지에서 0.1 ms 안쪽, 빠지는 몫은 `settled_gate_asks`와
  `threads.list`).
- 화면에 들어오는 읽기(claunch-az31y): 대시보드는 한 틱의 읽기를 묶음(batch)으로 보내고, 데몬은 그 묶음의
  경로를 순서대로 처리한 뒤 한꺼번에 답한다(`daemon/api.py` `_control_read`). 세션 페이지에 들어갈 때 패널의
  읽기가 그 묶음에 들어가면 같은 페이지의 다른 읽기가 모두 끝나야 답을 받는다. 그래서 패널이 화면에 들어오는
  읽기 — 마운트, 사람이 고른 쓰레드(`select`, 목록 클릭), 브라우저 탭이 다시 보일 때(`visibilitychange`) — 는
  묶음 밖 개별 요청(`noBatch`)으로 보낸다. 3초 폴링은 묶음에 남는다(페이지의 HTTP 동시 요청 상한
  `HTTP_BUDGET`). 이미 본 세션으로 다시 마운트하면 남겨 둔 목록·대화를 먼저 그리고(claunch-m793w), 목록과
  「마지막으로 가진 메시지 뒤」 읽기(`after=<seq>`)를 함께 보내 새 글을 왕복 한 번에 받는다. 숨은 탭에서는
  읽지 않는다. 응답을 기다리는 동안에도 레이아웃은 먼저 선다(th-2319e5): 목록이 아직 없거나 고른 쓰레드의
  대화가 아직 없으면 두 칸을 유지하고(`th-solo`를 붙이지 않는다) 각 칸에 「불러오는 중…」을 그린다. 목록을
  클릭하면 응답 전에 그 행을 선택 표시하고 오른쪽 칸을 다시 그린다. 하네스: `tests/web/threadsinstant_check.js`.
- 쓰기 뒤의 화면(claunch-u03er): 생성·닫기·다시 열기·뮤트·이름 바꾸기·게스트 초대/제거/역할 변경·보내기는
  `act()`를 지난다. 쓰기 응답이 실은 `thread`(status, muted, title, guests, updated_at)를 목록 행과 대화
  머리글에 곧바로 반영해 그리고, 그 뒤의 재읽기는 묶음 밖 개별 요청(`noBatch`)으로 보낸다. 측정(2026-12-03,
  라이브 데몬): 쓰기 POST 5–252 ms, 목록 단독 읽기 37–82 ms, 같은 읽기가 세션 페이지 묶음에 실리면
  0.5–38 s(중앙값 21 s). `act()`는 쓰기 응답을 받은 뒤 쓰기 순번(`wrote`)을 올리고, `loadThread`는 자기
  load가 시작될 때의 순번과 비교해 쓰기 응답 전에 출발한 대화 읽기의 응답을 버린다. 폴링은 응답을 기다리지
  않고 3초마다 load를 시작하므로 load 순번(`seq`)으로 비교하면 겹친 틱이 앞선 응답을 버려 새 메시지가
  반영되지 않는다(리뷰 th-b9635a). 하네스: `tests/web/threadswrite_check.js`.
- 게스트 행은 포커스가 있어도 다시 그린다(claunch-w5i49): `render()`는 `.th-guests`에 포커스가 있으면 그
  행을 통째로 건너뛰었다. 초대 박스가 열리면 자기 안에 포커스를 두므로(열 때와, 그린 뒤의 지연 포커스),
  박스가 열려 있는 동안의 모든 재그리기가 막혔다 — 페이지의 첫 역할 편집기는 `/api/threads/guest-presets`
  응답 전에 그려져 select가 빈 채로 남았고, 초대 응답이 새 게스트를 실어 와도 칩이 서지 않았다. 지금은
  포커스된 `<select>`(브라우저 팝업이 그 노드에 속한다)에만 건너뛰기가 걸리고, 텍스트 필드는 재그리기 뒤
  포커스·캐럿을 되돌린다(`guestFieldOf`/`restoreGuestField`). 프리셋 응답은 화면의 select를 제자리에서
  채우고(`fillPresetSelect`), 초대·역할 저장 버튼의 진행 상태도 제자리에서 바뀐다(`paintBriefButtons`).
  프리셋 없이 그린 select는 「불러오는 중…」을 비활성 항목으로 보여 준다. 하네스: `tests/web/threadspane_check.js`.
- 게스트 전달은 `asyncio.to_thread`를 지나므로 `Session.queue_delivery`가 워커 스레드에서
  불린다. 그 함수는 보내기 task를 세션 자신의 이벤트 루프에 만들고, 루프가 없거나 닫혀
  있으면 메시지를 접수하지 않고 `False`를 돌려준다 — 조용히 접수해 두고 아무도 타이핑하지
  않는 상태를 만들지 않는다(claunch-0ccn4.1). 전달이 예외로 실패하면 핸들러가 그것을
  데몬 로그에 `threads: delivering to <세션> raised`로 남긴다.
  루프를 고르는 순서는 **세션의 `_loop` 먼저, 없으면 호출자가 도는 루프**다. 그래서 세션
  루프가 닫혔고 호출자 루프가 살아 있는 조합에서는 호출자 루프로 가지 않고 거절한다 —
  닫힌 루프에 붙이느니 기록을 남기고 거절한다는 판단이고, 이 조합에서는 이 함수가 전달
  가능성을 닫는 쪽으로 작용한다. 세션 루프가 살아 있으면 호출자가 어느 스레드에 있든
  그 루프에 예약되므로 게스트 전달은 도착한다.
- 에이전트의 읽음 위치(`agent_read`)는 소유 세션이 `thread_read`로 읽거나 `thread_reply`로 답할 때 이동한다.
  `thread_list`의 `agent_unread`는 그 뒤의 사용자·게스트 메시지 수다.
- 사용자의 읽음 위치(`user_read`)는 데몬이 기록한다(th-e526d4). 대시보드의 thread 패널(`threads-pane.js`)과
  thread 기록 화면(`threads-history.js`)이 `GET /api/threads/{id}?mark_read=1`로 읽을 때 그 요청의 마지막 seq로
  움직인다. `mark_read` 없는 읽기 — 에이전트의 문맥 조회, 재전송 — 는 읽음이 아니고, 에이전트가 `mark_read=1`을
  붙이면 403이다.
- 사용자가 아직 읽지 않은 것(`user_unread`, claunch-8aw16.6)은 그 저장된 `user_read`를 기준으로 센다:
  `messages` 가운데 `seq > user_read`이고 작성자가 `user`가 아닌 행의 수다. 저장된 값과의 비교뿐이라
  화면을 그릴 때 다시 계산하지 않고, 시각·렌더 순서는 보지 않는다. 그래서 두 브라우저가 같은 수를 본다.
  - `GET /api/threads/index`의 각 쓰레드와 `GET /api/threads`(패널 목록)·`GET /api/threads/{id}`(상세)의
    `thread`가 `user_unread`를 함께 싣는다. 메시지별 읽음 여부는 응답의 `thread.user_read`와 각 `seq`를
    비교해 정한다 — 메시지 레코드에는 읽음 필드를 따로 두지 않는다.
  - 쓰레드 기록 화면(`threads-history.js`)은 그 수로 목록 행을 강조하고(`.thh-unread`) 「N 안 읽음」을 적으며,
    대화 안의 안 읽은 메시지에 `.thh-unreadmsg`를 붙인다. 작성자가 `user`인 메시지는 언제나 읽음이다.
    「안 읽은 것만」 토글은 이미 받은 목록 답을 걸러 그리므로 데몬에 다시 묻지 않는다.
  - 대화 안 표시의 기준은 **그 방문이 연 시점의 위치**다. 읽음 표시를 만드는 응답은 커서를 이미 옮긴 뒤라
    `seq > user_read`로는 아무것도 안 읽음으로 남지 않으므로, 그 응답이 옮기기 전 위치를 `user_read_before`로
    함께 싣고(옮긴 것이 없으면 그 키가 없다) 화면이 그 값으로 표시한다. 화면은 그 값을 한 번 연 동안 고정해
    폴링 응답으로 덮지 않는다 — 폴링의 읽기는 곧바로 새 커서를 주므로, 따라가면 표시가 한 번 보이고 사라진다.
    고정은 `open()`마다 새로 선다: 다른 쓰레드로 옮겨도, 같은 쓰레드를 목록에서 다시 열어도 그 방문의 첫 상세
    응답이 기준이 된다.
  - 목록의 「N 안 읽음」은 `stamp()`가 읽음 위치(`SUM(user_read)`)를 집계에 넣어, 읽기가 폴링에 보이는 변경이
    된다. 상세 응답을 받은 화면은 그 행을 응답이 실은 `user_unread`로 그 자리에서 다시 그린다 — 읽기가 커서를
    옮겼으면 배지가 바로 지워지고, 숨은 탭처럼 `mark_read` 없이 읽은 응답(서버 값이 그대로 3)에서는 배지가
    그대로 남는다. `user_unread`를 답하지 않는 구버전 데몬에서만 `user_read_before`의 있고-없음으로 지운다.
    화면이 0을 스스로 지어 넣지 않는 이유가 이것이다 — 한 화면이 행에서는 「읽음」, 말풍선에서는 「안 읽음」을
    그리면 어느 쪽이 서버 값인지 알 수 없다.
  - 대시보드 thread 패널(`threads-pane.js`)의 새 글 점은 이제 이 서버 값(`user_unread > 0`)을 쓴다.
    브라우저가 본 마지막 seq를 두던 `claunch_threadread:<세션>` localStorage 항목은 더 이상 읽지 않고
    (지우지도 않는다 — 구버전 데몬은 `user_unread`를 답하지 않으므로 그때는 그 값으로 되돌아간다).
  - 숨은 탭은 커서를 옮기지 않는다(`mark_read`를 빼고 읽는다). 그래서 숨은 동안 연 대화는 서버에
    읽음으로 남지 않고, 폴링도 그것을 고치지 않는다 — 폴링은 행이 움직였을 때만 대화를 다시 읽고,
    마킹 없는 읽기는 아무것도 움직이지 않는다. 탭이 다시 보이면 열려 있는 대화를 한 번 더 읽는다
    (`visibilitychange`, claunch-8aw16.6.1). 「보이는 탭만 커서를 옮긴다」는 규칙은 그대로다 —
    금지되는 것은 숨은 동안의 마킹이고, 보인 뒤의 읽기는 그 규칙의 대상이 아니다.

## 메시지 재전송·revert (claunch-tpbqz)

데몬이 메시지를 접수했다(`delivered`가 `true`)는 것은 그 세션이 받았다는 뜻이지 터미널에 타자됐다는 뜻이 아니다. 하네스 프로세스가 먹통이 되거나 데몬이 재기동되는 동안 그 사이를 지나간 메시지는 유실되고, 접수 기록만 남는다. 사용자는 그 메시지를 다시 보낼 수 있다.

|동작 |경로 |비고 |
|---|---|---|
|재전송 |`POST /api/threads/{id}/messages/{seq}/resend` — 사용자만 |저장된 메시지 본문으로 전달 블록을 다시 만들어 멘션 라우팅·이미지 붙여넣기·hold 판정까지 원래 게시와 같은 경로로 전달한다. 사용자의 메시지만 가능하고(나머지는 403), 없는 seq는 404다. 읽음 위치는 움직이지 않는다 |
|revert |`POST /api/threads/{id}/messages/{seq}/revert` — 사용자만 |같은 재전송에 메시지 `data`에 `reverted_at`을 기록하고, 재전송 블록 앞에 「이전 전달분은 무시하고 이쪽을 따르라」는 한 줄을 실어 보낸다. 컨텍스트에 이미 쓰인 말을 지울 수는 없으므로, 명시적인 revert 기록 + 이전 사본 무시 안내가 revert의 전부다 |

- 마크는 메시지 `data`에 있다: `resent_at`은 재전송할 때마다 누적되고, `reverted_at`은 첫 revert
  시점 하나만 남는다(`ThreadStore.record_delivery`). 마크가 달려도 메시지 본문·seq는 바뀌지 않는다.
- 패널(`threads-pane.js`)은 대화 머리 우상단의 「재전송」로 마지막 사용자 메시지를, 사용자 말풍선의
  hover 액션(재전송·revert)으로 그 메시지를 다시 보낸다. revert된 메시지는 「reverted」 표시를, 재전송된
  메시지는 횟수를 표시한다.
- 증분 렌더(keep) 서명(`entrySig`)에 ask 답변과 재전송·revert 마크가 들어 있어, 새 메시지 없이 달린
  마크도 다음 폴의 redraw에 반영된다.
- 종료된 세션으로의 재전송은 시도마다 고유 알림 id(`<쓰레드 id>:m<seq>:r<k>`, k는 그 메시지의 누적
  재전송 횟수)로 `thread-notices` 대기열에 들어간다. 저널은 같은 id의 기록이 있기만 하면 다시 쓰지
  않는데, 정리된(failed·sent) 기록까지도 그 대상이므로 원래 게시의 알림 id를 그대로 쓰면 재전송이
  대기열에 닿지 못한 채 `delivered: true`만 돌아오기 때문이다. 알림이 실제로 대기열에 들어가지 못한
  종료 상태 타깃은 `hold: "exited-unqueued"`로 보고한다.

## 포크 모드 (claunch-uaxp8)

새 쓰레드를 이 세션의 대화 사본에서 시작한다. 생성 폼의 **포크 모드** 체크박스를 켜고 시작하면:

1. 데몬이 이 세션의 quick-fork(`<세션>-qf<n>`)을 만든다. 사본은 원래 세션과 같은 디렉터리에서
   서고, 열린 대화를 그대로 이어받는다.
2. **사본이 그 쓰레드의 주인**이 된다. 원래 세션은 그 쓰레드의 **게스트**로 앉는다 — 소유자 행과
   게스트 행은 한 트랜잭션으로 함께 쓰인다(`ThreadStore.open`의 `guest`).
3. 쓰레드에 쓴 첫 메시지는 사본에게 전달된다(`delivered`, 사본 터미널에 블록으로 도착).
4. 패널은 곧바로 **사본 세션 화면으로 이동**하고 그 쓰레드를 열어 둔다(`app.js`
   `claunchOpenThread`). 포크의 목적이 그 대화이므로 사본으로 넘어가는 것이 기본 동작이다.

사본의 개시 블록에는 자기가 어느 쓰레드의 주인인지와 원래 세션이 게스트라는 사실이 적힌다.

### 누가 맡는가 — A·B (claunch-x0q1f)

체크박스를 켜면 폼에 카드 두 장이 펼쳐지고, 쓰레드를 어느 쪽이 맡을지 고른다. 요청 바디의
`fork_owner`가 그 값이다(`copy` | `origin`, 생략하면 `copy`).

| 선택 | 쓰레드 소유자 | 게스트 | 첫 메시지 | 패널 |
|---|---|---|---|---|
| A `copy`(기본) | 사본 `<세션>-qf<n>` | 원래 세션(검토·조언) | 사본에 전달 | 사본 화면으로 이동 |
| B `origin` | 원래 세션 | 사본(조사·리뷰) | 원래 세션에 전달(사본이 게스트로 앉았다는 줄 포함) | 원래 세션에 머무름 |

- B의 사본 개시 블록은 게스트 안내다: `thread_read`로 쓰레드를 읽고, `thread_reply`로 원래 세션을
  `@`로 지명해 답하며, 쓰레드의 작업(수정·커밋·명령·자식 세션)은 하지 않는다. 지명 없는 메시지는
  게스트에게 타이핑되지 않으므로 사본은 `thread_list`의 `guest_threads` 행으로 새 메시지를 확인한다.
- 응답의 `fork.owner`가 고른 쪽을 알린다. 패널은 `owner`가 `origin`이면 이동하지 않고 새 쓰레드를
  그 자리에서 연다.
- `fork_owner`가 두 값이 아니면 400, `fork` 없이 `fork_owner`만 오면 400이다.

제약:

- 체크박스는 quick-fork이 가능한 세션에서만 켜진다. 판정은 `GET /api/threads/forkable?session=<세션>`
  (`{ok, why}`)이고, 불가능하면 사유를 함께 보여 준다. 사유의 근거는 `spawn.can_fork`(대화가 디스크에
  있는 Claude/Codex 세션인가), 세션 종료 여부, spawn 정책의 `blocked_by`다.
- **QA 질문에 연결된 쓰레드는 포크할 수 없다.** 질문은 원래 세션 소유이고 사본으로 옮길 수 없다.
  폼은 그 경우 체크박스를 끄고 사유를 적는다.
- **포크는 사용자의 조작이다.** 에이전트가 자기 쓰레드 하나를 열려면 `deep_think`를 쓴다. MCP
  `thread_open`에 `fork`를 실으면 400이다.
- 이름은 새 규칙을 만들지 않고 quick-fork의 기존 규칙(`<원래 세션>-qf<n>`)을 따른다.

## 에이전트의 질문 — thread_ask (claunch-etw0s)

에이전트가 `thread_ask`로 쓰레드에 간단한 질문을 올리면, 사용자는 패널에서 답한다. operator 대화의 ask
(`operators_v2.py`)와 같은 모양이다.

| 동작 | 경로 | 비고 |
|---|---|---|
| 질문 | MCP `thread_ask(thread_id, text, type, choices?)` → `POST /api/threads/{id}/asks {session, text, type?, choices?}` | `type`은 `approve`(승인/거절, 기본)·`choice`(선택지 2~10개)·`text`(자유 답변). 메시지 `kind`가 `ask`고 `data`에 `type`·`choices`·`answer`가 있다 |
| 답변 | `POST /api/threads/{id}/asks/{seq}/answer {decision?, text?}` — 사용자만 | 답변은 entry의 `data.answer`(`{decision, text, at}`)에 기록되고, 소유 세션에는 한 블록으로 전달된다. 같은 답변 재전송은 무시하고, 다른 답변은 409다 |
| 취소·재논의 | `POST /api/threads/{id}/asks/{seq}/withdraw {kind?, text?, session?}` — 사용자, 또는 질문을 낸 세션 | `kind`는 `cancel`(질문 취소) 또는 `rediscuss`(질문을 취소하고 세션이 이 주제를 다시 논의하도록 요청, 코멘트 필수). entry의 `data.withdrawal`(`{kind, text, at, by}`, `by`는 `user`·`agent`)에 기록되고, 소유 세션에는 `[claunch thread th-… "주제"] The user withdrew your ask…` 블록이 전달된다(claunch-c6wtt). 이미 답한 질문은 409, 런 게이트 질문은 400(런의 것이므로 패널이나 런 화면에서 처리한다). 같은 kind 재전송은 무시하고 다른 kind는 409다. 질문을 낸 세션(쓰레드 소유자)도 MCP `thread_ask_withdraw`(메시지 id와 사유)로 취소할 수 있다(claunch-8aw16.14): `cancel`만, 사유(`text`) 필수, `{seq}` 자리에 메시지 id(`m-…`)를 받는다. 이 취소는 조용하다 — 세션에 블록을 다시 보내지 않고 알림도 만들지 않으며, 카드는 「에이전트 질문 취소」와 사유로 바뀐다. 다른 세션·손님은 403이다 |
| 미답변 상한 | `MAX_OPEN_ASKS`(50, `store.py`) | operator 대화와 같은 상한. 넘기면 400. 취소된 질문은 세어지지 않는다. 런이 더 기다리지 않는 게이트 ask도 세어지지 않는다(claunch-8aw16.1 — 답할 수 없는 질문이 슬롯을 영구히 잡지 않는다) |

- 질문 자체는 에이전트 터미널에 전달되지 않는다(자기 글은 돌아오지 않는다). 답변이 달리면 소유 세션에
  `[claunch thread th-… "주제"] The user answered your ask:` 블록이 전달된다(QA 답변 블록의 대칭). 종료된
  세션은 `thread-notices` 큐에 쌓인다.
- 패널(`threads-pane.js`)은 미답변 질문을 「답변 대기」로 표시하고, 승인/거절·선택 버튼 또는 자유 답변
  입력창을 그린다. 소유 세션의 창에서만 답할 수 있고, 게스트(다른 세션의 쓰레드를 본 경우)와 전체 쓰레드
  페이지는 읽기만 한다. 미답변 질문에는 답변 버튼 옆에 「질문 취소」와 「재논의 요청」이 있다(런 게이트
  카드에는 없다 — 질문이 런의 것이므로 런 화면에서 처리한다). 「재논의 요청」은 위 칸의 코멘트가 있어야
  눌린다. 답변은 메시지 추가 없이 entry를 갱신하므로, 패널은 쓰레드의 `updated_at` 변화를
  보고 대화를 다시 읽어 답변 상태를 반영한다(`entrySig` — ask 답변·취소와 재전송·revert 마크를 담는다).
- QA 도구와의 구분: `thread_ask`는 QA pane 레코드도 개정도 없이 쓰레드 안에서 한 쌍으로 끝나는 경량
  질문이다. QA pane에 기록되어야 할 결정은 `qa_ask`를 쓴다(안내는 팩 `mcp-threads`).

### 미답변 ask 모아 보기 — 패널의 ask 탭 (claunch-6djkn)

`GET /api/threads?session=` 응답과 MCP `thread_list`는 `asks`를 싣는다: 그 세션의 미답변·미철회 ask 가운데
**런이 더 기다리지 않는 게이트 ask를 뺀** 것을 오래된 순으로 한 줄씩(`thread`·`title`·`status`·`seq`·`id`·`at`·`type`·`choices`·`gate`·`text`) 담는다
(claunch-8aw16.1 — 사용자: 처리 완료된 쓰레드가 「답변 대기」에 보이지 않아야 한다). 술어는
`open_asks`가 세는 것과 같으므로, 목록의 길이가 `MAX_OPEN_ASKS`(50)가 세는 수와 같다 — ask를 더 올릴
수 없는 세션은 슬롯을 잡고 있는 카드를 이 목록에서 그대로 본다.

패널 왼쪽 열은 「쓰레드 N」·「답변 대기 N」 탭을 두고, ask 탭에서 카드(스레드 제목, 종류 또는 게이트
칩, 시각, 본문 한 줄)를 고른다. 카드를 누르면 그 쓰레드를 열고, 대화는 끝에서부터 읽히므로 ask가 첫
페이지보다 오래됐으면 앞 페이지를 더 읽어 그 메시지까지 내려간 뒤 잠깐 강조한다(`.th-jump-hit`).
게이트 카드의 상태는 이 목록에서 주석하지 않는다 — 패널이 3초마다 읽는 응답이라 scope마다 런 상태를
읽는 비용이 크고, 카드를 열면 그 쓰레드의 게이트 카드가 상태를 보여 준다. 다만 **닫힌 게이트 ask를
목록과 개수에서 빼는 데는 그 판정이 필요해서**(claunch-8aw16.1) 서버가 후보(게이트가 붙은 미답변 ask)만
모아 `(cwd, scope)` 쌍마다 런 상태를 한 번씩 읽고(`daemon/thread_gates.py`의 `states_of`) 닫힌 것을
뺀다. 런을 읽지 못한 게이트는 「닫혔다」로 세지 않는다 — 판정할 수 없으면 그 ask는 목록에 남는다.
그 판정은 **폴마다 런을 다시 읽지 않는다**(claunch-52tf7): `states_of`는 그 런의 파일(chart·state·
checkpoint)의 `(dev, inode, size, mtime_ns)`가 그대로인 동안 앞서 읽은 답을 재사용하고, 그 서명이
움직였을 때만 다시 읽는다. 그래서 다른 프로세스가 런을 옮기면(게이트가 닫히거나 ask가 생기면) 다음
폴이 그것을 보고, 이 데몬이 스레드에서 답한 게이트는 `thread_gates.apply`가 그 슬롯을 즉시 버린다.
폴당 재읽기가 상한을 두는 유일한 경우는 서명을 못 믿는 파일 시스템이고, 상한은 한 시간이다
(`RUN_STATE_MAX_AGE`). `exclude_asks`(어느 ask를 뺄지)는 이와 무관하게 폴마다 새로 계산한다.

카드는 **답변 컨트롤**을 직접 싣는다(claunch-6djkn.2): 선택지 버튼·텍스트 입력·「질문 취소」가 카드
안에 있고, 답은 말풍선과 같은 `POST /api/threads/<id>/asks/<seq>/answer`·`/withdraw`로 간다. 선택지
ask의 옵션은 목록의 `choices`로 오므로 카드가 스레드를 다시 읽지 않고 답한다. 게이트 ask만 예외다 —
그 선택지는 런에서 오고(`thread_gates.resolve`가 게이트 dict에 실어 저장된 `data.gate`의 `options`;
읽기에서 붙는 것은 `thread_gates.annotate`의 `state`뿐이다) 이 목록은 게이트의 `kind`·`scope`·`child`만
싣는 패널의 폴링이므로, 게이트 카드는 「카드로 이동해 답하기」를 눌러 메시지로 가서 답한다.

### 전체 쓰레드 페이지의 「답변 대기 N」 (claunch-8a47v)

전체 쓰레드 페이지(`threads-history.js`)는 대화를 마지막 20건만 그린다. 그래서 그보다 위에 있는 미답변
ask 카드는 첫 화면에 없고, 이 페이지에는 패널의 ask 탭에 해당하는 목록도 없었다. 이제 스레드마다 대기
수를 실어 행과 머리글에 표시한다.

| 축 | 값 |
|---|---|
| 서버 | `GET /api/threads/index`의 스레드 행이 `open_asks`(수), `open_ask_seq`·`open_ask_id`(가장 오래된 미답변 ask)를 싣는다. 술어는 패널의 `asks`와 같다(답변 없음·철회 없음, `author = 'agent'`, 닫힌 게이트 ask 제외 — claunch-8aw16.1) |
| 화면 | 목록 행(`.thh-rowsub`)과 대화 머리글에 `.thh-ask-open` 칩「답변 대기 N」 |
| 이동 | 칩을 누르면 그 쓰레드를 열고 위 페이지를 최대 20번 읽어 가장 오래된 미답변 ask 카드로 내려간 뒤 잠깐 강조한다(`.th-jump-hit`). 패널의 `jumpToAsk`와 같은 한도다 |
| 답변 | ask 카드가 답변 컨트롤(선택지·텍스트·질문 취소)을 직접 싣고, `POST /api/threads/<id>/asks/<seq>/answer`·`/withdraw`로 답한 뒤 그 스레드를 다시 읽는다(claunch-6djkn.2 — 사용자가 두 화면 모두에서 답하기로 결정). 게이트 ask는 읽을 때 붙는 런의 선택지로 같은 컨트롤을 그린다 |
| 이전 페이지 버튼 | 메시지 목록 **위**에 둔다(claunch-6djkn.2). 대화는 오래된 것부터 아래로 쌓이므로 이전 페이지는 위쪽에 붙고, 세션 패널의 `threads-pane.js`도 같은 자리다 |

## 답변 대기 ask의 반복 알림과 「nudge 끄기」 (claunch-8aw16.2)

답변을 기다리는 ask는 한 번 카드가 서고 나면 잠잠해진다. 사용자가 그 순간 화면을 보고 있지 않았으면
질문은 며칠씩 묻힌다. 이제 미답변 ask는 fibonacci 간격으로 다시 알린다.

| 축 | 값 |
|---|---|
| 간격 | 기준 30분 × fib(n) — ask 뒤 30, 60, 120, 210, 360분에 알림(간격 30·30·60·90·150분), 상한 6시간(`threads/store.py` `NUDGE_BASE`·`NUDGE_MAX`). 수열은 cflow2의 `paced_seconds`(claunch-az237.15)를 그대로 쓴다 |
| 저장 | ask 엔트리의 `data.nudge = {count, last_at, next_at, stopped_at}`(epoch 초). 데몬을 재기동해도 일정과 「끄기」가 남는다 |
| 보내는 자리 | 데몬의 `daemon/ask_nudge.py`가 1분마다 훑어 due인 ask에 다음 시각을 도장 찍는다. 도장이 곧 발송이다 — 대시보드는 쓰레드 rail(`GET /api/threads/rail`)의 `nudges`로 그 ask의 `count`를 읽어 알림 카드를 세운다(기존 thread reply 카드와 같은 경로, 알림 기록·벨 포함). 그 ask가 `nudges`에서 빠지면(답변·철회·중지·게이트 닫힘·세션이 끝남) 그 ask의 카드는 같은 poll에서 내려간다 — nudge 카드는 재구성 뒤에도 서는 standing 사실이 아니다. `nudges`는 세션당 미답변 ask 상한(`MAX_OPEN_ASKS`, 50)까지 싣는다 — 카드를 내리는 판정이 「응답에 없음」이라, 그보다 작은 상한은 오래된 ask의 카드를 조용히 내린다 |
| 읽지 못한 poll | rail이 nudge 목록을 읽지 못하면(`nudges_error: true`) 그 poll에서는 카드를 내리지 않는다. 읽기 실패는 그 ask가 정착했다는 증거가 아니고, 내리면 다음 nudge(최대 6시간 뒤)까지 질문이 조용해진다. 그 poll은 실패를 기억해 두고, **다음 성공 poll은 rail 행이 앞 poll과 같아도 `threadNoticeSync`를 반드시 지나간다**(`threadsRailNudgeStale`) — 실패한 응답에는 `nudges` 키가 없어 그 모양이 「정착한 ask」의 모양이 아니고, 서명 비교가 그 poll을 건너뛰면 그 사이 답한 ask의 카드가 그 세션의 rail 행이 다른 이유로 바뀔 때까지 남는다(claunch-7fad0) |
| 끄기 | 카드의 「nudge 끄기」가 `POST /api/threads/<id>/asks/<seq>/nudge-stop`. 질문 자체는 계속 대기하고, 끈 ask는 버튼 대신 「nudge 꺼짐」을 보인다. 답변·철회된 ask는 409. 게이트 ask도 끌 수 있다 — 중지는 알림만 멈추고 런의 게이트는 그대로이므로, 알림에 off 스위치가 없는 카드를 만들지 않는다(쓰레드 카드·「답변 대기」 탭·전체 쓰레드 페이지 셋이 같은 규칙) |
| 멈추는 조건 | 답변(`answer.at`)·철회(`withdrawal`)·끈 ask(`nudge.stopped_at`)에는 나가지 않고, 게이트 ask는 런이 더 기다리지 않으면(닫힘) 나가지 않는다 — 판정은 `thread_gates.annotate`와 같다. 세션이 **paused·killed·archived·failed**면(카테고리는 `daemon/session.session_category`) 그 세션의 ask도 나가지 않는다 — 이미 답할 수 없는 세션이라 카드만 다시 세운다(claunch-evjml, failed는 claunch-dq4e5). 이 경우 ask에는 아무것도 도장하지 않으므로 질문은 그대로 대기하고, 세션이 다시 살아나면 원래 시각 기준으로 다시 알린다. rail도 같은 lookup으로 세션 category를 조회해 끝난 세션의 ask를 `nudges`에서 빼므로, 카드가 뜬 뒤에 세션이 끝나도 다음 poll에서 내려간다. running·hold·delayed 세션과, 레지스트리가 해석하지 못한 이름은 지금처럼 알린다(모르는 것은 기다리는 것으로 본다) |
| 이전에 올라온 ask | 이 기능 전에 올라온 ask에는 `nudge` 블록이 없다. 그 카드들이야말로 가장 오래 기다린 것이다 — 메시지 시각을 일정의 기준으로 삼아(`nudge_due_at`, `at + 30분`) 다음 주기에 한 번 알리고, 그때부터 수열이 이어진다 |
| 런을 읽지 못할 때 | 게이트 ask의 런을 읽지 못하면 **여전히 기다리는 것**으로 본다(claunch-8aw16.1의 `states_of`가 그 상태를 `unknown`, `still_waited`가 대기로 읽는 것과 같은 규칙). 읽지 못한 것을 닫힘으로 읽으면 데몬이 곤란할 때 정확히 알림이 멎는다 |

- 서버 술어와 화면 표시가 어긋나지 않게, ask 목록(`_open_ask_list`)이 `nudge`(count·stopped_at)를 함께 싣는다.
- 하네스: `tests/web/threadspane_check.js`(버튼·끄기 표시·실패 poll 다음 성공 poll의 정착), `tests/web/noticehistory_check.js`(count별 카드 한 번·읽기 실패 시 유지), `tests/test_ask_nudge.py`(간격·재기동·제외·rail 상한), `tests/test_threads_api.py`(`nudges_error`).

## 게이트 카드 접기 (claunch-jljmw)

게이트 카드는 접을 수 있다. 접히는 것은 질문 본문(`.th-msg-body`)뿐이고, 메타 줄·게이트 칩·답변
영수증·선택지 버튼은 접혀도 남는다 — 처리된 카드는 무엇을 물었고 어떻게 답했는지의 기록이고, 대기 중인
카드는 접힌 상태에서도 답을 누를 수 있어야 한다.

| 축 | 값 |
|---|---|
| 완료 판정 | `gateSettled(gate, answer, withdrawal)` — `answer.at`(답변됨) · `withdrawal`(취소·재논의) · `gate.state !== "open"`(런이 지나감, claunch-1kd6q) 가운데 하나라도 참 |
| 최초 기본값 | 완료된 카드는 접힘, 답변을 기다리는 카드는 펼침. 사용자 문장의 「완료된 게이트는 folded」를 그대로 옮긴 것이다 |
| 저장 | `localStorage`의 `claunch_gatefold` 한 키에 `{<메시지 id>: "folded"\|"open"}`. 사용자가 직접 누른 값이 기본값을 덮고, 다음 방문에도 유지된다. 키가 없거나 `private mode`면 기본값이 쓰인다 |
| 공유 범위 | 스레드 패널(`threads-pane.js`)과 전체 쓰레드 페이지(`threads-history.js`)가 같은 키를 쓴다 — 한 화면에서 접은 카드는 다른 화면에서도 접혀 보인다 |
| 접힌 모양 | `style.css`의 `.th-ask.folded` — 본문을 세 줄 프리뷰로 자르고 코드 블록·표는 숨긴다 |

- 토글 라벨은 다음 누름이 무엇을 하는지 말한다(`▸ 자세히` / `▾ 접기`), `aria-expanded`가 함께 움직인다.
- 두 화면이 판정·저장·그리기를 각자 구현하지 않는다: `threads-pane.js`가 `gateSettled`·
  `gateFoldedOnArrival`·`gateFoldSet`·`gateFoldRemember`를 내보내고, `threads-history.js`가 그것을
  `pane()`으로 빌려 쓴다.
- 하네스: `tests/web/threadspane_check.js`와 `tests/web/threadshistory_check.js`가 접힘·펼침·보존·기본값과
  두 표면의 공유 키를 검증한다.

## cflow 게이트를 쓰레드로 (claunch-1kd6q)

에이전트가 `thread_ask(gate=...)`로 자기 cflow v2 런의 열린 게이트를 쓰레드에 올린다. 게이트의 설명과
버튼은 런에서 오고, 사용자의 선택은 런 패널·알림 카드와 같은 사람 응답 경로로 런에 적용된다.

| 동작 | 경로 | 비고 |
|---|---|---|
| 게이트 게시 | MCP `thread_ask(thread_id, gate)` → `POST /api/threads/{id}/asks {session, gate, cwd}` | `gate`는 ask id(`ask2-…`) 또는 `chooser: user` choice의 instance. text/type/choices는 함께 줄 수 없다(400) |
| 게이트 해석 | `src/claude_launcher/daemon/thread_gates.py` `resolve()` | `runtime.status(tick=False)`에서 게이트를 읽어 `data.gate`(run·cwd·scope·ask/instance·label·prompt·options·unavailable)를 만든다. 런이 살아 있지 않거나 그 게이트가 없으면 400. `gate`를 `{gate, cwd, scope}` 객체로 줄 수 있고, 그 `scope`는 부른 세션 자신의 슬롯(`<세션>@<데몬>`, 그 side·nested 런)만 받는다 — 다른 세션의 런을 이름으로 지정하면 400이다(claunch-1kd6q.1) |
| 답변 적용 | `POST /api/threads/{id}/asks/{seq}/answer {decision?, text?}` — 사용자만 | `thread_gates.apply()`가 ask면 `asks.human_approve`, choice면 `runtime.select(caller=USER)`를 호출한다. 런이 거절하면(이미 닫힘·이유 필요 등) 409이고 entry에는 아무것도 쓰지 않는다. 런이 받은 뒤 `threads.answer`가 실패하면(디스크·잠금) 한 번 재시도하고, 그래도 실패하면 200으로 `{recorded: false, run_applied: true, gate_result, error}`를 돌려준다 — 누름이 사라진 것처럼 보이지 않게 하고, 패널의 다음 읽기가 런에서 카드 상태를 다시 주석한다(claunch-1kd6q.2) |
| 결과 기록 | `data.gate.result` | 답변 기록과 같은 쓰기에서 `{kind, decision, ask, run, run_status}`를 남긴다. `data.answer`는 기존과 같다 |
| 현재성 | `GET /api/threads/{id}`의 `thread_gates.annotate()` | 게이트 entry마다 `data.gate.state`를 `open`/`closed`/`answered`로 응답 사본에 적는다. 런 패널에서 이미 답한 게이트는 버튼을 그리지 않는다(저장하지 않음) |

- 도구 설명·지침은 팩 `mcp-threads`와 `threads_mcp.py`의 `thread_ask` 스키마에 있다.
- ask의 `options`가 `approve`/`decline` 두 개면 쓰레드 `type`은 `approve`(승인/거절 버튼), 그 밖에는
  `choice`다. 선택지가 1개거나 10개를 넘거나 이름이 300자를 넘으면 쓰레드 카드로 그릴 수 없으므로 400으로
  거절하고 런 패널에서 답하라고 알린다.
- 옵션이 `input: required`를 선언하면(claunch-9wghc, `docs/cflow-v2.md`의 「옵션의 입력 선언」) 카드의 그 버튼은
  덧붙일 말 칸이 비어 있을 때 보내지 않고 칸 아래에 `input_label`을 안내한다. 서버도
  `threads_api._gate_answer_check`에서 같은 경우를 400으로 거절하고, 런(`runtime._option_input_check`)도
  사람의 답이라도 받지 않는다. `optional`은 칸이 비어도 보낸다.
- 다루지 않는 게이트: move 요청, loop/visit limit. 각자의 런 페이지 조작으로 답한다.
- 데몬 코드 변경이므로 라이브 대시보드에서의 확인은 데몬 재기동 뒤에 가능하다(재기동은 사용자 명령).

## 자식 세션의 게이트를 부모가 쓰레드로 (claunch-sfyz8)

부모 세션이 자기 자식의 대기 게이트를 사용자 쓰레드에 올린다. 사용자가 그 카드로 답하면 자식 런이
움직이고, 게이트가 다른 표면(세션 헤더바·알림 카드·CLI)에서 먼저 해소돼도 쓰레드를 읽을 때 카드가
`answered`/`closed`로 주석되어 버튼을 그리지 않는다.

| 동작 | 경로 | 비고 |
|---|---|---|
| 자식 게이트 게시 | MCP `thread_ask(thread_id, gate, scope=<자식 세션>)` → `POST /api/threads/{id}/asks {session, gate, scope, cwd}` | `scope`를 주면 그 슬롯의 게이트를 읽는다. 계약은 자기 게이트 게시와 같다 — text/type/choices 동시 지정은 400 |
| 게시 권한 | `thread_gates.children_of(manager, actor)` + `_child_scope()` | 자식은 `flow_gates`가 나열하는 범위와 같다: 살아 있는 자식, 또는 exited이지만 held인 자식(claunch-7vf2z). 그 밖의 세션·종료된 자식의 런은 400. 자식의 main 런만 받는다(side·nested 슬롯은 400) |
| 게이트 해석 | `thread_gates.resolve(..., children={자식: cwd})` | 게이트는 **자식의 디렉터리**에서 읽는다(부모의 cwd가 아니다). `data.gate`에 `child`가 실려 패널과 카드가 어느 세션이 기다리는지 보여 준다 |
| 답변 적용 | 자기 게이트와 같음 | `apply()`가 자식 런의 `cwd`/`scope`로 `asks.human_approve` / `runtime.select(caller=USER)`를 호출한다 — 자식이 held여도 `human_approve`의 nudge가 그 세션을 깨운다 |
| 현재성 | 읽기 시 `thread_gates.annotate()` | 자식 게이트 entry도 `(cwd, scope)`로 묶여 그 자식 런의 상태에서 `open`/`answered`/`closed`를 받는다. 다른 표면에서 먼저 답한 경우가 이 경로로 반영된다 |

## 게스트 (claunch-p9wes)

쓰레드 하나에 다른 세션을 게스트로 초대할 수 있다. 게스트의 역할은 게스트마다 저장되는 역할 지시문(brief)이
정한다(claunch-c6uni). 지시문이 비어 있으면 리뷰·조언 역할이다: 게스트는 그 쓰레드의 작업을 직접 수행하지
않고(파일 수정·커밋·명령·자식 세션 없음), 그 쓰레드에 관해 QA 도구(`qa_*`)를 쓰지 않는다. 지시문과 무관하게
저장소가 모든 게스트에게 강제하는 제한은 그대로다 — 닫기·제목 변경·초대·`thread_ask`는 게스트가 할 수 없다.

- 프리셋(`threads/guest_brief.PRESETS`): `reviewer`(리뷰·조언, 기본), `investigator`(조사·측정 — 읽기 전용
  명령·측정·재현으로 근거를 모아 보고, 소유 세션 체크아웃은 고치지 않음), `collaborator`(협업 — 요청받은 부분을
  자기 워크트리·브랜치에서 직접 구현·커밋하고 브랜치·커밋을 보고), `custom`(직접 입력). 프리셋 문구의
  `{owner}`는 블록을 만들 때 소유 세션 이름으로 바뀐다. 지시문은 최대 `MAX_BRIEF`(4000)자다.
- 정규화(`guest_brief.normalise`): 지시문 없이 프리셋만 주면 그 프리셋 문구가 저장되고, 프리셋 없이 지시문만
  주면 `custom`이다. 모르는 프리셋, 문자열이 아닌 지시문, 길이 초과, 지시문 없는 `custom`은 400이다.
- 지정: 초대 요청의 `brief`·`preset`(웹 패널의 초대 상자, MCP `thread_invite`). 변경: `POST
  /api/threads/{id}/guests/{guest}/brief {session?, brief?, preset?}`, MCP `thread_guest_brief` — 사용자와 소유
  세션만 할 수 있고 게스트 자신은 403, 게스트가 아닌 세션은 404다. 둘 다 비우면 리뷰·조언으로 돌아간다.
- 변경 전달: 지시문이 바뀌면 게스트 세션에 이전·새 역할 이름과 새 역할 문단이 담긴 블록이 전달되고, 그 블록은
  이후 이 역할을 따르라고 적는다. 사용자가 바꿨으면 소유 세션에도 블록이 전달된다. 같은 내용으로 저장하면
  아무것도 전달하지 않는다(`changed: false`). 이후 게스트에게 가는 멘션 블록도 저장된 지시문을 싣는다.
- 목록: 게스트 항목(`guests[]`, 게스트 자신의 `guest_threads[].guest`)은 `brief`, `preset`, `role`(한국어 이름),
  `brief_by`, `brief_at`을 싣는다. 프리셋 목록은 `GET /api/threads/guest-presets`(`presets`, `default`,
  `max_brief`)이다.
- 저장: 스키마 v12에서 `guests`에 `brief`·`preset`·`brief_by`·`brief_at`(모두 빈 문자열 기본) 열이 생긴다. v11
  표는 열을 더하기만 하므로 기존 게스트는 리뷰·조언으로 읽힌다.
- 포크·자식 게스트 경로는 지시문 없이 초대하므로 그 게스트는 리뷰·조언이다. 원격 데몬 게스트의 `thread_list`
  행(`remote_guests` 포인터)은 지시문을 싣지 않는다. 원격 게스트도 변경 블록은 받는다.
- 첫 요청(claunch-8aw16.13): 초대에 `first_request`를 함께 주면, 게스트가 자리에 앉은 **뒤에** 그 문구가
  `@<게스트>`를 부르는 **초대한 쪽의** 메시지로 쓰레드에 남는다(사용자가 초대했으면 사용자 메시지, 소유
  세션이 MCP로 초대했으면 그 세션의 메시지). 게스트는 그 멘션으로 한 번 전달받고, 소유 세션·다른
  게스트·나중에 읽는 세션은 이력에서 그 요청을 읽는다. 초대 알림 블록은 문구를 싣지 않는다. 빈 문구면 메시지가
  서지 않고, 이미 게스트인 세션을 다시 초대하면(`added: false`) 아무것도 쓰지 않으며 응답의
  `first_request_skipped`가 그 사실을 알린다. 새로 앉힌 초대의 응답은 `first_request_message`(메시지 id)와
  `first_request_delivered`를 싣는다. 원격 게스트(`<세션>@<데몬>`)도 같은 경로다 — 본문 `@sb@pcB <문구>`는
  한 멘션으로 파싱되고, 초대 알림에는 원격 노트가 붙지만 문구는 실리지 않는다.

| 동작 | 경로 | 할 수 있는 쪽 |
|---|---|---|
| 초대 | `POST /api/threads/{id}/guests {session?, guest, brief?, preset?, first_request?}`, MCP `thread_invite` | 사용자, 소유 세션 |
| 역할 변경 | `POST /api/threads/{id}/guests/{guest}/brief {session?, brief?, preset?}`, MCP `thread_guest_brief` | 사용자, 소유 세션 |
| 해제 | `POST /api/threads/{id}/guests/{guest}/remove {session?}`, MCP `thread_uninvite` | 사용자, 소유 세션, 게스트 자신(나가기) |
| 읽기·쓰기 | `thread_read` / `thread_reply` | 게스트(메시지 `author`가 `guest`, `guest`에 세션 이름) |

- 저장: 표 `guests`(쓰레드, 세션, 초대한 쪽, 초대 시각, 게스트의 읽음 위치 `read_seq`). 쓰레드 하나의 게스트는
  `MAX_GUESTS`(5)명까지다. 소유 세션 자신, operator, operator 쓰레드는 초대할 수 없다. 스키마 v6에서 `messages`에
  `guest` 열이 생기고 `author`에 `guest`가 추가된다(v5 표는 행과 seq를 유지한 채 다시 만든다).
- 읽음 위치(claunch-2ybw3.10): 게스트의 인자 없는 `thread_read`(`threads_mcp._read_recent`)는 먼저
  `reader` 없는 `GET /api/threads/{id}?before=0&limit=1`로 쓰레드 주인을 확인하고(읽음 위치를 옮기지 않는다),
  게스트이면 위치를 읽고 옮기는 요청
  `GET /api/threads/{id}?reader=<게스트>&unread=1&context=5&tail=10&limit=50`을 한 번 보낸다 — 로컬 게스트는
  두 요청이다. 응답에 `window`가 없으면(창을 모르는 구 데몬) 최신 10건을 읽는 요청이 하나 더 간다. 저장소가 한 쓰기
  트랜잭션에서 `read_seq`를 읽고, 그 앞 5건과 그 뒤 최대 50건을 돌려준 뒤 `read_seq`를 돌려준 마지막 메시지로
  옮긴다(`read_seq`가 0이면 최신 10건). 응답의 `window`가 모양(`tail`/`unread`)과 건수를, `more`가 상한에 걸려
  남은 것이 있음을, `thread.guest.read_seq`가 읽은 뒤 위치를 싣는다. 원격 게스트는 같은 인자가
  `/peer/shadow/guest/read`로 전달된다. 게스트가 글을 쓰면 `read_seq`는 쓰기 직전까지 다 읽었을 때만 자기 글로
  옮겨진다. 소유 세션의 `agent_read`는 지금처럼 자기 글로 옮겨진다.
- 건수 설정(claunch-2ybw3.16): 위의 5·10·50과 `thread_list` 발췌 길이 160은 기본값이다. 데몬 설정
  `thread_read_context`·`thread_guest_tail`·`thread_guest_unread`·`thread_list_excerpt`가 그 값을 정하고,
  `thread_reply_brief`가 `full`을 주지 않은 호출의 응답을 축약할지 정한다. `threads_mcp.policy`가 도구 호출마다
  설정 파일을 읽으므로 Settings ▸ Session usage에서 바꾼 값은 재기동 없이 다음 호출부터 적용된다.
- 전달:
  - 초대되면 게스트 세션에 역할을 적은 블록이 전달된다. 사용자가 초대했으면 소유 세션에도 한 줄이 전달된다.
  - 메시지 본문의 멘션이 전달 대상을 정한다(아래 「멘션」 절, claunch-p9wes.1.1).
  - 멘션이 없는 사용자 메시지는 소유 세션에만 전달된다. 게스트에게는 전달하지 않는다 — 게스트는
    `thread_read`로 읽고, `thread_list`의 `guest.owner_unread`가 읽을 것이 있다고 알린다.
  - 멘션이 있는 메시지는 멘션된 세션에만 전달된다. 소유 세션도 멘션되지 않았으면 받지 않는다.
  - 게스트 메시지는 소유 세션에 조언으로 전달된다(멘션 0건일 때). 다른 게스트에게는 멘션하지 않으면 전달되지
    않는다. 사용자에게만 답할 때는 `@user`를 적는다 — 멘션이 있는 메시지로 판정되어 소유 세션에 전달되지
    않는다(claunch-ikcvw).
  - 소유 세션의 답은 멘션하지 않으면 게스트에게 전달되지 않는다. 게스트는 `thread_read`로 읽는다. 두 에이전트가
    서로의 답에 응답하는 반복을 막기 위한 규칙이다. `@<게스트>`나 `@all`로 이름을 적으면 그 게스트의 터미널에
    전달된다.
  - 해제되면 게스트에게 한 줄이 전달된다. 스스로 나간 경우에는 전달하지 않는다.
- 종료: 게스트 세션이 종료되면 데몬의 종료 훅이 그 세션의 `guests` 행을 모두 지운다(claunch-tee5g). 칩, 전달 대상,
  `MAX_GUESTS` 자리에서 빠지고, 그 세션이 쓴 메시지는 쓰레드에 남는다. 데몬 재기동은 종료가 아니므로 지우지 않는다.
  훅은 그 세션이 게스트였던 쓰레드마다 `author`가 `system`인 메시지를 하나 남기고(닫힌 쓰레드는 닫힌 채로 둔다),
  소유 세션에 그 사실을 한 줄로 전달한다(claunch-p9wes.1). 소유 세션이 이미 종료됐으면 전달만 생략된다.
- 일시 정지: `paused_at`이 선 세션(usage-limit 자동 pause, 운영자 pause)은 종료가 아니다 — 레코드는 재개로 돌아오므로
  종료 훅이 `guests` 행을 지우지 않고 자리를 유지한다(claunch-nfj9a). 대신 그 세션이 게스트인 쓰레드마다 **silent
  모드** 메시지를 하나 남긴다: `author`·`kind`가 `system`이고 `data`에 `silent: true`와 그 pause를 식별하는
  `pause: {session, at}`를 싣는다. silent 메시지는 저장만 되고 어떤 세션 터미널에도 타이핑되지 않으며 알림 카드도
  세우지 않는다(레일의 카드는 `author='agent'` 행만 읽는다) — 참여자가 `thread_read`나 패널에서 수동으로 읽는다.
  같은 pause(`pause.at`)에 대해서는 쓰레드마다 한 번만 쓰고, 데몬 재기동 뒤 다시 불려도 두 번 쓰지 않는다.
  자리는 pause가 실제 종료가 될 때 회수된다: 운영자의 kill(`unpause`), archive, remove가 `manager.settle_hooks`의
  훅을 태우고, 그 훅이 종료 훅과 같은 회수·소유자 통지를 한다. 문구는 `guest_paused_text`(`daemon/threads_api.py`)가
  만든다. hold된 세션은 종료 훅 자체가 돌지 않아 같은 효과로 자리가 유지된다(변경 없음).
- 목록: `GET /api/threads?session=<게스트>`와 `thread_list`는 게스트로 초대된 쓰레드를 `guest_threads`에 따로 싣는다.
  각 항목의 `guest`에 초대한 쪽, 초대 시각, 읽지 않은 메시지 수(`unread`, 자기 메시지와 system 메시지 제외),
  그중 소유 세션이 쓴 수(`owner_unread`, 게스트의 `read_seq` 뒤의 소유 세션 메시지)가 있다.
  모든 쓰레드는 `guests`(게스트 목록)를 싣는다.
- 웹 패널: 목록 아래 「초대된 쓰레드」 구획에 `guest_threads`를 소유 세션 이름과 함께 표시한다. 대화 머리의
  「게스트 초대」가 세션 이름 입력 상자와 역할 편집기(프리셋 선택 + 지시문 textarea)를 열고, 게스트마다 칩과
  ×(해제)를 표시한다. 칩의 역할 버튼이 그 게스트의 역할 편집기를 열고 「역할 저장」이 변경 경로를 부른다. 입력 상자 옆에는 쓰레드 소유
  세션의 부모와 자식 세션이 「부모 · <이름>」「자식 · <이름>」 버튼으로 나오고, 누르면 그 세션을 바로 초대한다
  (claunch-y8fxa). 후보는 웹 UI의 세션 목록에서 읽으며 종료·보관된 세션, 소유 세션, 이미 게스트인 세션은 빠진다.
  일시 정지·hold된 세션도 빠진다: `Session.pause`·`Session.hold`가 `paused_at`·`held_at`을 세운 뒤 프로세스를
  내리므로 그 레코드의 `status`는 `exited`이고, 후보를 고르는 `threadGuestKin`(`app.js`)은 `status`와
  `archived_at`만 본다.
  게스트 메시지는 게스트 이름으로
  표시된다. 「초대된 쓰레드」의 행은 게스트의 `unread`가 0보다 크고 마지막 메시지가 사용자의 것이 아니며 이
  브라우저가 아직 보지 않은 메시지가 있으면 새 메시지 점(●)을 표시한다(claunch-v8plo). 같은 행은
  `owner_unread`가 0보다 크면 「답글 N」 칩을 표시한다(claunch-p9wes.1).
- 서버가 강제하는 범위: 게스트의 쓰기는 메시지로 제한된다(닫기·이름 변경·초대는 403). QA 질문을 쓰레드에 연결하는
  `qa_ask thread=`는 쓰레드 소유 세션만 할 수 있어 게스트는 400을 받는다. 그 밖의 「작업을 직접 하지 않음」,
  「QA 도구를 쓰지 않음」은 전달 블록과 `mcp-threads` 프롬프트 팩의 지시로만 제한된다.


### 부모-자식 쓰레드 (claunch-pubfq)

부모가 있는 `improv-worker-v2` 자식 세션을 만들면 데몬이 자식 세션에 부모와의 쓰레드를 하나 열고 부모를 게스트로
넣는다(`daemon/api.py`의 `_onboard_and_launch`, 제목 `부모 <부모> ↔ <자식>: plan 협의`). 리뷰어 자식, fork·quick-fork
자식, 다른 워크플로의 자식에는 열지 않는다(`_wants_parent_channel`). 자식은 이 쓰레드에서 plan을 부모와 협의하고,
부모는 자식의 plan 승인(`parent-plan-accept`)에 답한다.

| 동작 | 경로 | 할 수 있는 쪽 |
|---|---|---|
| 열기 | `POST /api/threads/parent-channel {session, child, title?, text?, muted?}`, MCP `thread_open_child` | 자식의 조상 세션(사용자 400, 조상이 아니면 403) |

- 이 기능 이전에 만든 자식이면 부모가 위 경로로 연다. 부모가 이미 게스트인 쓰레드가 있으면 그 쓰레드를 다시 쓴다.
  **닫힌 쓰레드는 다시 열지 않는다**(claunch-8aw16.16.1): 위 「닫기」 규칙과 같게 사용자 자신의 글만 닫힌 쓰레드를
  다시 열고, 부모의 글은 그 쓰레드에 쌓여 `new_posts`로 드러난다 — 행은 접힘 구역에 들어가지 않고 「닫힘 · 새 글 N」
  으로 목록에 남는다. 메시지 저장·조회·전달은 상태와 무관하게 그대로다. 쓰레드가 없으면 새로 만든다
  (`ThreadStore.open_for_parent`). 게스트 행의 초대한 쪽은 부모 세션이다. `text`는 부모의 게스트 메시지로 남는다.

## 알림 끄기 (claunch-1a6ol)

쓰레드마다 `muted` 값이 있다(기본 꺼짐, `threads.muted`, 스키마 v9). 켜진 쓰레드의 메시지는 대시보드 알림 카드와
알림 기록 행을 만들지 않는다. 쓰레드 목록, 읽지 않음 표시, 레일의 pill, 내용은 그대로다.

- 예외: `thread_ask` 질문(kind `ask`)과 `@user`가 든 메시지는 muted 쓰레드에서도 알림 카드를 만든다.
  판정은 서버가 한다. `/api/threads/rail`의 답글 행마다 `notify` 값이 실리고(`threads/store.reply_notifies`),
  `app.js`의 `threadNoticeSync`는 `notify: false`인 행으로 카드를 만들지 않는다. 그 행은 응답에 남는다.
- 생성 시 선택: `POST /api/threads {..., muted: true}`, MCP `thread_open muted=true`, 웹 새 쓰레드 폼의
  「알림 끄기」 체크.
- 생성 후 전환: `POST /api/threads/{id}/mute`·`/unmute`(쓰레드를 바꿀 수 있는 쪽만, 그 밖은 403), MCP `thread_mute`,
  CLI `claunch thread mute|unmute <id>`, 웹 쓰레드 헤더의 🔔/🔕 버튼. 목록 행에는 🔕 칩이 붙는다.
- 워크플로가 여는 쓰레드는 muted로 시작한다: 부모-자식 쓰레드(spawn 때 만드는 것과 `parent-channel`이 새로 만드는
  것, `muted: false`를 주면 알림이 켜진 채로 연다), 사전 리뷰 쓰레드(`pre_review.py`), `improv-worker-v2`의
  `review-report-thread` 노드가 여는 리뷰어 쓰레드. `parent-channel`이 기존 쓰레드를 다시 쓸 때는
  그 쓰레드의 `muted` 값을 바꾸지 않는다(닫힌 쓰레드여도 마찬가지다 — 닫힘은 그대로 둔다).

## 즐겨찾기 (claunch-8aw16.12)

사람이 다시 찾을 쓰레드에 즐겨찾기 표시를 단다. 표시는 쓰레드 단위이고(사용자 결정 d-unit), 데몬의 표
`thread_favorites(thread, at)`에 쓰레드 id를 키로 저장한다. 그래서 브라우저·기기를 바꿔도 남고, 로컬 쓰레드·이
데몬의 세션이 게스트인 쓰레드·다른 데몬의 쓰레드(`remote_guests`, 이 데몬에 `threads` 행이 없다)를 같은 방식으로
표시한다. `threads` 테이블에 컬럼을 더하지 않았으므로 스키마 버전은 그대로다(표는 `CREATE TABLE IF NOT EXISTS`).

| 항목 | 내용 |
|---|---|
| 바꾸는 쪽 | 사람만. `POST /api/threads/{id}/favorite`·`/unfavorite`. 에이전트 actor(`X-Claunch-Actor: agent:...`)나 본문의 `session`은 403(`mark_read`와 같은 판정). MCP·CLI 쓰기 도구는 없다 |
| 받는 id | 이 데몬의 쓰레드, 또는 이 데몬이 포인터(`remote_guests`)를 가진 다른 데몬의 쓰레드. 그 밖은 404 |
| 읽는 곳 | 쓰레드 응답의 `favorite`(read, `GET /api/threads`의 `threads`·`guest_threads`, index, history). 원격 게스트 행은 이 데몬의 표를 읽는다. 에이전트의 `thread_list`·`thread_read`는 `full=true`일 때만 이 값을 싣는다(기본 brief 응답 `threads_mcp._brief_thread`는 `muted`처럼 빼고, 바꾸는 도구는 없다) |
| 변경 감지 | 패널의 목록 커서 `rev`(claunch-8aw16.9, claunch-6vnkx)는 응답이 그리는 값들(저장소 stamp·게이트 서명·QA 링크·원격 게스트·hold)의 해시라서 즐겨찾기 토글 직후 저장소 stamp가 움직여 커서도 바뀐다. 쓰레드 페이지의 `stamp()`는 표의 id 목록을 집계에 넣는다. 한 쓰레드를 빼고 다른 쓰레드를 넣어 개수가 같아도 바뀐다 |
| 삭제 | `delete_thread`, `delete_owner`, `remote_guest_drop`이 같은 트랜잭션에서 표의 행도 지운다. `remote_guest_drop`은 같은 id의 다른 `remote_guests` 행과 로컬 `threads` 행이 모두 없을 때만 지운다 |
| 세션 쓰레드 패널 | 쓰레드 헤더의 「☆ 즐겨찾기」/「★ 즐겨찾기」 버튼이 로컬 경로로 보낸다. 목록 행에는 ★가 붙는다. 다른 데몬 멤버의 패널(`.th-remote`)에서는 버튼을 숨긴다 |
| 쓰레드 페이지 | tree·newest 목록 행마다 ☆/★(행 안의 `role=button` span). 「★ 즐겨찾기만」은 받은 index 답을 걸러 그리므로 데몬에 다시 묻지 않는다. 세션을 가로질러 모으고, 닫힌 쓰레드도 닫힘 표시와 함께 남긴다(사용자 결정 d-closed). 「안 읽은 것만」과 함께 켜면 두 조건을 모두 만족하는 행만 남는다 |

시험: `tests/test_threads_favorite.py`(F1–F6), `tests/web/threadsfavorite_check.js`(쓰레드 페이지),
`tests/web/threadspane_check.js`의 favorite 절(패널).

## 주제 요약 (claunch-f9q9z)

쓰레드마다 에이전트가 스스로 쓰는 요약이 있다(`topic_summary`, 작성자 `topic_by`, 시각 `topic_at`, 스키마 v10).
제목(`title`)과 다른 필드다 — 사용자가 정한 제목을 에이전트가 덮지 않고, 화면은 둘을 나란히 보여 준다.

- 쓰는 길: `POST /api/threads/{id}/topic {session?, summary}`, MCP `thread_topic(thread_id, summary)`. 쓰레드를
  바꿀 수 있는 쪽(소유 세션과 사용자)만 쓸 수 있고 그 밖은 403이다. `summary`를 비우면 지운다.
- 제목은 건드리지 않는다: `POST /api/threads/{id}/title`이 제목을 바꾸는 유일한 경로이고, `set_topic`은
  `title`을 쓰지 않는다. 그래서 제목 인라인 수정(claunch-6st9p)과 충돌하지 않는다.
- 요약은 대화 활동이 아니다: `set_topic`은 `updated_at`을 바꾸지 않으므로 목록 순서가 요약 때문에 움직이지 않는다.
- 표시: 웹 쓰레드 헤드의 제목 아래 줄(`.th-topic`, 「세션 요약 ·」 라벨)과 목록 행의 `.th-item-topic`.
  `thread_list`·`thread_read`의 쓰레드 응답에도 `topic_summary`·`topic_by`가 실린다.
- 두 줄 요약: 요약의 줄바꿈은 저장소에서 보존되고, 헤드는 `white-space: pre-line`으로 그대로 그린다
  (claunch-6kemz). 목록 행은 한 줄 말줄임을 유지한다.
- 언제 쓰는가 (claunch-f9q9z.1): 주제가 실제로 움직인 답 — 새 주제·결정·방향 전환 — 에서만 쓴다.
  같은 주제의 후속 질문·확인·진행률 보고는 주제 이동이 아니므로 요약을 다시 쓰지 않는다. 사용자가 갱신을
  요청하면 그때는 쓰되, 쓸 값이 지금 값과 같으면 쓰지 않고 「그대로다」라고 답한다. 규칙 본문은
  `prompt_packs/mcp-threads.md`의 `thread_topic` 절과 `thread_topic` 도구 설명에 있다.
- 사용자의 수동 갱신 (claunch-f9q9z.1): 헤드의 `↻`(제목 옆 `✎`와 같은 줄)가
  `POST /api/threads/{id}/topic-refresh {}`를 부른다. 이 경로는 소유 세션에 요청 블록을 **타이핑만** 하고
  메시지를 쓰지 않는다 — 대화에 줄이 늘지 않고 읽기 위치도 움직이지 않는다. **사람만** 부를 수 있다
  (에이전트 액터는 403 — 블록이 「사용자가 눌렀다」고 말하고, 세션은 `thread_topic`으로 직접 쓴다).
  응답은 `{ok, session,
  delivered, again}`이고, `delivered`는 그 세션에 전달됐는지, `again`은 같은 쓰레드의 앞선 요청이
  `TOPIC_REFRESH_COOLDOWN`(60초) 안이라 아무것도 타자하지 않았다는 뜻이다. 요약이 아직 없는 쓰레드에서도
  버튼은 보이며, 요약이 바뀌면 목록 폴의 `rev`가 움직여 헤드가 다시 그려진다. 다른 데몬의 게스트 화면은
  이 버튼을 숨긴다(`.th-pane.th-remote`).
- 다른 데몬의 게스트 화면: 원격 쓰레드 meta가 `topic_summary`/`topic_by`를 싣고, 게스트 데몬이 쥐는
  pointer(`remote_guests`, 스키마 v11)에 저장되어 `thread_list`의 `guest_threads` 행에 그대로 나온다
  (claunch-xf9wv). 필드를 보내지 않는 구버전 피어에서는 저장된 값이 지워지지 않고, 새 pointer는 빈 값으로
  남아 요약 줄을 그리지 않는다.

시험: `tests/test_threads_api.py`(주제·갱신 경로), `tests/test_threads_mcp.py`(도구와 팩 문구),
`tests/web/threadspane_check.js`의 주제 요약 절(헤드·목록 행·`↻`).

## 멘션 (claunch-p9wes.1.1)

메시지 본문의 `@<세션 id>`, `@all`, `@user`가 그 메시지를 어느 세션의 터미널에 타자할지 정한다. 파싱은
`threads/store.py`의 `parse_mentions`, 대상 판정과 전달은 `daemon/threads_api.py`의 `session_mentions`가 맡는다.

| 본문 | 전달 대상 |
|---|---|
| 멘션 없음 | 소유 세션 하나. 게스트가 있는 쓰레드도 게스트가 없는 쓰레드와 같게 동작한다 — 단, 답장(`reply_to`)이면 그 메시지의 작성자다(아래 「메시지 id와 답장」) |
| `@s2` (하나 이상) | 이름이 적힌 세션만. 소유 세션은 이름이 적혔거나 `@all`일 때만 받는다 |
| `@all` | 소유 세션과 모든 게스트 |
| `@all` + `@s2` | 합집합, 각 세션에 한 번 |
| `@user` | 어느 세션에도 전달하지 않는다. 사용자는 쓰레드 창에서 읽는다 |
| `@user` + `@s2` | `s2`에만 전달한다. `@user`는 세션을 더하지 않는다 |
| `@user` + `@all` | `@all`이 이긴다 — 소유 세션과 모든 게스트(작성자 제외) |
| 참여자가 아닌 이름 | 전달하지 않고 응답의 `unknown_mentions`에 싣는다 |

### 답장은 원문의 청중을 잇는다 (claunch-lzqdw, reply-all)

답장(`reply_to`)에 멘션이 있으면 위 표의 「이름이 적힌 세션만」 규칙에 더해, **원문 메시지의 발신자와 그 본문이 멘션한 세션**도 대상이 된다. 사용자 요청(th-ce0757 m-84fcf42f, m-62e7fbca): 「쓰레드 답장에 멘션이 포함될 경우, 원래 메시지의 발신자도 항상 포함되도록」, 「여러 에이전트가 멘션된 메시지에 대해 답장 하면 송신자 뿐만 아니라, 멘션된 에이전트들에게도 전달하도록」.

| 본문 | 전달 대상 |
|---|---|
| 멘션 + 답장 | 답장이 적은 이름 ∪ 원문의 발신자 ∪ 원문이 적은 이름, 작성자 자신은 뺀다 |
| 멘션 없음 + 답장 | 원문의 발신자 ∪ 원문이 적은 이름. 원문 발신자가 사용자이고 원문이 아무도 지목하지 않았으면 아무 세션도 받지 않는다(사용자는 창에서 읽는다) |
| `@user`만 + 답장 | 어느 세션에도 전달하지 않는다. 명시한 `@user`가 reply-all보다 우선한다 |
| `@all`이 어느 쪽에든 | 전원(작성자 제외) |

- 응답의 `mentions.reply`가 `true`다. 답장이 본문에 이름을 하나도 싣지 않았는데 reply-all로 넓어진 경우의 표시다.
- **고리는 REPLY_WIDEN_DEPTH(3)에서 멈춘다.** 그보다 깊은 답장은 원문의 청중으로 넓히지 않고 답장 본문이 적은 이름만 따른다. 두 게스트가 이름 없이 서로 답장만 하는 교환은 3턴 뒤 「원문 작성자에게만」으로 돌아간다. 그 뒤에도 답장은 원문 작성자에게 항상 전달되므로(th-ce0757 m-84fcf42f) 두 세션 사이의 1:1 왕복 자체는 멈추지 않고, 멈추는 것은 청중이 셋 이상으로 넓어지는 일이다(명시한 `@이름`도 그대로 전달된다). reply-all이 없애려는 고리(claunch-p9wes.1.1)를 되살리지 않기 위한 상한이다.
- 원문의 멘션은 `threads/store.py`의 `parse_mentions`로 읽는다. 코드 펜스·인라인 코드 안의 이름은 멘션이 아니다(같은 이슈, 아래 「코드 안의 이름」).

### 건너뛴 메시지를 다음 전달에 싣는다 (claunch-lzqdw, carry)

멘션이 하나라도 있으면 그 이름만 타자되므로, 두 게스트가 번갈아 부르는 쓰레드에서 부르지 않은 쪽은 그 사이 메시지를 받지 못한다. 그래서 이 데몬은 **수신자별로 어디까지 타자했는지**(`threads.typed_seq`, `guests.typed_seq`)를 따로 기록하고, 다음 전달 때 그 뒤의 메시지를 블록 안에 함께 싣는다.

- 창은 **최근 10건**(`threads_api.CARRY_MAX`, 사용자 지시 「최대 10개 정도」)이다. 그보다 앞은 싣지 않고, `thread_read`로 읽으라는 한 줄로 대체한다. 읽지 않은 메시지 40건을 매 전달에 다시 붙이면 수신 에이전트의 컨텍스트를 매번 다시 지불하기 때문이다.
- 구획은 블록의 머리줄과 수신자 줄 **뒤**, 본문 앞에 온다. 머리줄은 이 전달이 다루는 메시지 하나를 계속 가리킨다.
- 각 메시지는 id·작성자·시각과 함께 인용된다. 답장·인용·`thread_read after=<id>`가 그 id로 이어진다.
- 전달 위치는 **수락 뒤에만** 움직인다. exit한 세션의 종료 큐에 남은 것은 다음 전달에 다시 실린다. 게스트로 새로 들어온 세션은 초대 시점의 최신 메시지에서 위치가 열리므로, 들어오기 전 대화를 「놓친 것」으로 받지 않는다.
- `typed_seq`가 `NULL`인 행(이 열 이전에 쓰인 DB)은 「기록 없음」이고, 위치 0(모두 타자됨)과 다르다. 갱신 직후 첫 전달이 지난 대화를 몰아 붙이지 않는다.
- 원격 게스트도 같은 규칙이다. 위치는 **쓰레드를 쥔 데몬의 저장소**에 남고, 블록은 그 데몬이 완성해 넘긴다(`shadow_threads.deliver_remote`).

### 전달 위치를 화면에 그린다 (claunch-lzqdw.1)

쓰레드 응답은 소유자(`thread.typed_seq`)와 게스트마다(`thread.guests[].typed_seq`) 전달 위치를 싣고, 웹 쓰레드 창은 그 위치를 **세션별 마커**로 메시지 사이에 그린다. 메시지마다 전달 상태를 저장하지 않고 세션마다 값 하나(커서)로 다룬다(사용자 지시, th-11d642 m-76589c3e).

- 마커(`▸ <세션>`)는 그 위치 이하에서 화면에 있는 가장 최신 메시지 바로 아래에 놓인다. 기록이 없는 세션(`typed_seq`가 `null`)과 위치가 화면의 가장 오래된 메시지보다 앞선 세션은 마커가 없다.
- 위치는 건너뛴 구간을 지나 앞으로 가므로 위치만 보면 건너뛴 메시지가 전달된 것으로 읽힌다. 그래서 carry 창(10건)이 밀어낸 구간의 끝(`typed_skipped_to`, 그 전달이 건너뛴 가장 최신 메시지의 seq)을 세션마다 함께 기록하고, 화면은 그 메시지 아래에 호박색 마커 `<세션> 건너뜀`을 따로 그린다. 그 세션은 `thread_read`로 읽어야 한다.
- `typed_skipped_to`도 앞으로만 움직이며 위치와 같은 쓰기에서 기록된다. 한 값이어서 여러 번 건너뛴 구간의 경계는 가장 최신 것 하나만 남는다. 건너뛴 구간의 시작은 기록하지 않는다.
- 스키마는 v16이다(`threads.typed_skipped_to`, `guests.typed_skipped_to` 열 추가, 기존 행은 `NULL`).
- 「건너뜀」 마커의 툴팁이 말하는 건수(`최신 N건`)는 쓰레드 목록 응답의 `carry_max`(`threads_api.CARRY_MAX`)에서 읽는다(claunch-lzqdw.1.1). 화면에 숫자를 따로 두지 않으므로 상수가 바뀌어도 문구가 같이 바뀐다. `carry_max`가 없는 응답(구 데몬)에서는 숫자를 뺀 `최신 건수`로 적는다. 대화 영역은 소유자 위치와 `carry_max`가 바뀌어도 다시 그려진다.
- 마커는 메시지 행의 안쪽에 놓여 목록의 행 수(메시지 수)를 바꾸지 않는다. 위치가 바뀌면 목록을 다시 그린다.

### 전달 결과는 한 모양으로 보고한다 (claunch-lzqdw)

응답의 `delivery`가 대상별 결과다: `{"s2": {"ok": true}, "s3@pcB": {"ok": false, "why": "remote daemon did not take it"}}`. 소유자·로컬 게스트·원격 게스트가 같은 키에 실린다(사용자 지시, th-ce0757 m-c2886368: 「전송하지 못한 세션은 그냥 실패 메시지를 출력하고, 원격 데몬을 포함해 모두 일관되게」).

- `ok: false`의 `why`: `no such session`(이 데몬에 그 세션이 없다), `the terminal did not take it`(세션은 있으나 접수되지 않았다), `remote daemon did not take it`(원격 데몬이 받지 않았다).
- 수락했는데 아직 타자되지 않은 이유는 기존 `hold`(소유자)·`guests_hold`(게스트)에 그대로 있다. `delivery`는 접수 여부를 적고, 보류는 타자 시점의 사정이다.
- `guests_delivered`는 호환을 위해 남는다.

### 코드 안의 이름은 멘션이 아니다 (claunch-lzqdw)

`parse_mentions`는 코드 펜스(` ``` `, `~~~`) 안과 인라인 백틱 안의 `@이름`을 멘션으로 읽지 않는다. 설명문에 예로 쓴 이름이 실제 전달 대상을 바꾸던 오탐을 없앤다(이 쓰레드의 답장이 `@s3`을 예로 적었다가 `unknown_mentions: ["s3"]`를 낸 실측). 펜스는 줄 맨 앞에서 열려야 한다 — 마크다운과 같은 규칙이다.

- 작성자 자신은 대상에서 빠진다. 게스트도 멘션을 쓸 수 있고, 게스트의 역할 제한은 그대로다.
- `@user`는 사용자를 가리키는 이름이고 세션이 아니다(claunch-ikcvw). 게스트가 사용자에게만 답할 때
  쓴다: 멘션이 없다는 것은 지금까지대로 소유 세션에 전달한다는 뜻이므로, 소유 세션을 깨우지 않으려면
  `@user`를 적는다. `user`라는 이름은 예약되어 있고, 같은 이름의 세션이 있어도 세션이 아니라 사용자로 읽는다.
  `user`는 `unknown_mentions`에 실리지 않으며, `@user`가 있는 응답의 `mentions`에 `"user": true`가 더해진다.
- `@` 앞이 세션 이름 글자면 멘션이 아니다(`bob@example.com`은 주소다). 이름 뒤의 마침표·하이픈은 잘라 낸다
  (`@s1109.`는 `s1109`).
- `thread_reply` 응답은 멘션이 있을 때만 `mentions`(`all`, `targets` — 실제로 타자한 세션)를, 참여자가 아닌 이름이
  있을 때만 `unknown_mentions`를 싣는다. 멘션이 없는 응답은 이전과 같은 모양이다. 전달 결과는 소유 세션이면
  `delivered`·`hold`, 게스트면 `guests_delivered`(게스트별 수락 여부)와 `guests_hold`(게스트가 받았지만 아직
  타자되지 않은 이유 — 소유 세션의 `hold`와 같은 값)다. 참여자가 아닌 이름만 적은 본문은 아무에게도 전달되지
  않는다(`targets`가 빈 목록).
- 전달 블록의 머리글 바로 아래 줄은 그 메시지의 수신자다(claunch-jr04t, `threads_api.recipients_line`):
  `  (recipients: typed into s1 (owner, you); not typed into s2 (guest) -- they see it only by reading the
  thread; the user reads every message in the pane)`. `typed into`는 위 라우팅의 `targets`, `not typed into`는
  그 밖의 참여자이고, 작성 세션은 두 목록 모두에서 빠진다. 받은 세션은 이 줄로 받지 못한 참여자를 알고 멘션으로
  다시 전달할지 정한다. 이 줄은 라우팅 결과를 적으며 타자 수락 여부(`delivered`·`hold`)는 적지 않는다.
  사용자 메시지(재전송 포함), 소유 세션·게스트의 멘션 전달, 게스트 메시지의 소유 세션 전달이 이 줄을 싣는다.
- 쓰레드를 여는 첫 메시지(`POST /api/threads`)는 멘션을 보지 않고 소유 세션에 전달한다. 새 쓰레드에는 게스트가
  없어서 라우팅할 대상이 소유 세션뿐이다. 이 블록에는 수신자 줄이 없다.
- 메가 쓰레드(`daemon/megathread_api.py`)가 부르는 `app["threads_post_user"]`도 같은 라우팅을 쓴다.

## 다른 데몬과의 쓰레드 (claunch-zh0l8)

원격 섀도(`daemon/shadow.py`)와 같은 피어 링크 위에서 두 기능이 동작한다. 구현은 `daemon/shadow_threads.py`,
테스트는 `tests/test_shadow_threads.py`다. 두 기능 모두 링크 토큰과 메시 멤버십으로 인증하며, 쓰레드를 가진
데몬과 게스트 세션을 가진 데몬 양쪽의 `daemon.shadow_threads`(기본 켜짐)가 끄면 거절한다.

두 스위치의 구분(claunch-e3j7m): 출처가 표시된 쓰레드 블록은 `daemon.shadow_threads`가 끄고, 피어가 프레임 없이
입력하는 세션 입력 줄(`/peer/shadow/line`)은 `daemon.shadow_input`이 끈다. `shadow_input=false`여도 쓰레드 블록은
전달된다 — mesh 메시지가 그 스위치와 무관하게 전달되는 것과 같다. 이 구분이 성립하도록 게스트 쪽 데몬은 피어가 보낸
문자열을 그대로 입력하지 않는다(`shadow_threads.framed_block`): 머리글 한 줄
(`[claunch thread <id> "<제목>"] (relayed from daemon <데몬>) ...`)을 자기가 만들고, 피어의 문자열은 줄마다
`  | ` 접두어를 붙인 인용으로만 넣는다. 그래서 본문에 `[claunch ...`로 시작하는 줄이 있어도 새 블록의 시작이 되지
않는다. 초대·멘션·사용자 메시지·제거 블록이 모두 이 형태다.

### A. 다른 데몬 멤버의 쓰레드를 사람이 읽고 답한다

- 원격 섀도 화면(`#shadow-view`)의 `threads` 버튼이 그 멤버의 쓰레드 패널을 터미널 아래에 연다. 패널은
  `threads-pane.js`의 원격 모드(`mount(..., {remote: {machine}})`)이며, 켜고 끈 상태는 브라우저별로 기억한다.
- 이 데몬의 라우트: `GET /api/shadows/{machine}/{session}/threads`, `GET .../threads/{id}`,
  `POST .../threads/{id}/messages`. 호스트의 `/peer/shadow/threads`, `/peer/shadow/thread`,
  `/peer/shadow/thread/post`로 전달한다. 호스트가 응답하지 않으면 502와 그 사유를 돌려준다. 호스트가 이 라우트를
  모르는 구버전이면 그렇다고 적은 502를 돌려준다.
- 읽기 범위: 그 멤버가 소유한 쓰레드와 게스트로 참여한 쓰레드. 운영자(operator) 쓰레드는 목록에서 빠지고 읽기도
  거절된다. 답글은 그 멤버가 소유한 쓰레드에만 쓸 수 있다.
- 답글은 호스트에 사용자(`user`) 메시지로 저장되고 `data.via = "peer:<보낸 데몬>"`이 붙는다. 전달은 로컬 패널의
  사용자 메시지와 같은 멘션 규칙을 따른다(`tell_user_message`).
- 넘어가지 않는 것: 새 쓰레드, 제목 변경, 게스트 초대·제거, 닫기·다시 열기, 재전송·revert, thread_ask 응답,
  포크, 첨부. 원격 패널은 이 컨트롤을 숨긴다(`.th-remote`). 응답 안의 이미지·파일 기록은 `path`가 지워진 채
  넘어간다(`shadow.thread_cut`). 사람의 읽음 표시(`mark_read`)는 호스트로 보내지 않는다.

### B. 다른 데몬의 세션을 게스트로 초대한다

- 초대 상자에 `<세션>@<데몬>`(예: `s29@shared-daemon-kimyori`)을 적는다. 그 세션이 이 데몬이 가진 메시의 멤버이고,
  그 데몬으로 가는 링크가 있어야 한다(`mm.shadow_route`). 조건이 맞지 않으면 404와 사유를 돌려준다. 게스트 행에는
  `<세션>@<데몬>` 이름이 그대로 저장되고, 게스트 수 제한(5)에 같이 센다.
  웹 패널의 초대 상자는 `GET /api/shadows`에서 링크가 있는 다른 데몬의 멤버를 `<세션>@<데몬>` 후보로 보여 준다.
- 멘션: `@<세션>@<데몬>`과 `@all`이 원격 게스트에게 전달된다(`MENTION_RE`가 한정 이름을 한 토큰으로 읽는다).
  한정 이름은 그 쓰레드의 게스트이거나 `@` 뒤가 이 데몬이 메시에서 아는 데몬(링크의 상대, 멤버가 실행되는 데몬,
  `shadow_threads.known_machines`)일 때만 멘션이다. 아는 데몬이지만 게스트가 아니면 `unknown_mentions`로 보고한다.
  그 밖(`@bob@example.com` 같은 이메일 주소)은 멘션이 아니어서 보고하지 않고, 멘션 없는 메시지의 기본 전달
  (소유 세션)도 그대로다(claunch-p9wes.1.1, claunch-e3j7m). 판별은 `threads_api.session_mentions`가 하고
  `parse_mentions`는 토큰만 낸다.
  방향별 동작은 로컬 게스트와 같다 — 소유 세션의 메시지와 다른 게스트의 메시지는 그 게스트를 지명했을 때만,
  사용자의 메시지는 지명했거나 `@all`일 때 전달된다. 원격 게스트의 멘션 없는 메시지는 소유 세션에 전달된다.
- 전달: 원격 이름에 대한 `deliver`는 그 세션의 데몬의 `/peer/shadow/guest/deliver`로 블록을 보낸다. 받는 데몬은
  `remote_guests` 표에 포인터(세션, 호스트 데몬, 쓰레드 id, 소유 세션, 제목, 상태)를 남기고 블록을 그 세션에
  타자한다. 이미지와 종료 세션 대기열(`thread_notices`)은 넘어가지 않는다. 전달 결과는 호스트 응답의
  `guests_delivered`에 실린다. `hold`는 원격 게스트에 대해 항상 비어 있다.
- 게스트 세션의 도구: `thread_list`의 `guest_threads`에 포인터 행이 `remote: <호스트 데몬>`과 함께 붙는다
  (`unread`는 `null`). 그 쓰레드에 대한 `thread_read`와 `thread_reply`는 호스트의
  `/peer/shadow/guest/read`·`/peer/shadow/guest/post`로 전달되어 게스트 이름(`<세션>@<데몬>`)으로 읽고 쓴다. 호스트는
  호출한 데몬이 그 세션을 실행하는 데몬인지(`peer_remote_member`)와 게스트 행이 있는지를 확인한다.
- 제거: 호스트에서 게스트를 빼면 제거 블록이 전달되고 게스트 쪽 포인터가 지워진다. 게스트 쪽의 `thread_uninvite`는
  호스트에 닿지 않는다 — 초대 블록이 그렇게 안내한다.
- 넘어가지 않는 것: 원격 게스트의 첨부, 원격 게스트가 끝났을 때의 종료 알림, 원격 게스트의 thread_ask 응답.

## 메시지 id와 답장 (claunch-vkkmp)

메시지를 가리키고 그 메시지에 답할 수 있게 한다.

| 부분 | 내용 |
|---|---|
| id | 모든 메시지가 `mid`(`m-xxxxxxxx`, 저장소 전체에서 유일)를 갖는다. `messages` 표의 `mid`·`reply_to` 열이고 schema v7에서 더해졌다. 기존 행은 `seq`에서 파생해 백필한다(`printf('m-%08x', seq)`) — 결정적이라 자기충돌이 없다 |
| 표시 | 전달 블록 머리가 `[claunch thread th-1a2b3c "주제"] (message m-1a2b3c4d) …`로 시작하고, `thread_read` 항목은 `id`를 싣고, 패널은 버블 메타에 배지로 보여 준다 |
| 답장 | `thread_reply(thread_id=..., reply_to="m-…")`. 같은 쓰레드의 메시지만 가리킬 수 있고(다른 쓰레드·없는 id는 404), 응답의 `message.reply_to`에 그 id가 남는다. 원문(`reply_to_message`)은 `full: true`로 부를 때만 실린다 |
| 블록 | 답장 블록에는 `(a reply to message m-… -- <작성자>: "<첫 줄>")` 줄이 붙는다. 사용자 메시지는 `> ` 인용 아래에 온다 |
| 패널 | 버블 메타에 id 배지가 붙고, 호버 액션의 「답장」이 작성기에 대상 칩(작성자·id·미리보기·취소)을 띄운다. 보내면 `{text, reply_to}`가 실리고 인용 버블이 원문을 보여 준다. 인용 블록의 id·작성자·`원문` 버튼은 한 줄을 지키고, 줄어드는 것은 미리보기 하나다(`flex: 0 0 auto` + `nowrap`, 패널과 아카이브가 같은 클래스) |
| 이름 하나 | MCP 응답의 메시지 항목에는 `seq`가 없고 `id`만 있다(claunch-ioter) — 읽기(`thread_read`·`thread_list`)와 쓰기(`thread_reply`·`thread_ask`·`thread_open`)가 같은 모양이다: 에이전트가 사용자에게 없는 숫자를 인용하지 않게. 웹 API(`GET /api/threads/{id}`)는 계속 `seq`를 싣는다: 패널이 게이트 답을 `/asks/{seq}/answer`로 보낸다. `after=`는 두 이름을 모두 받고, 서버가 id를 커서로 풀며 그 쓰레드에 없는 id는 거절한다 |

### 다른 쓰레드의 메시지를 embed한다 (claunch-8aw16.10)

`thread_reply(thread_id=…, text=…, embeds=["m-…", "th-…/m-…"])` — 본문에 링크로 남는
`th-…`/`m-…`와 달리, `embeds`에 적은 메시지는 **카드**로 그려진다. 본문 링크는 본문
안의 참조 글자이고 카드는 메시지 아래에 따로 서는 블록이라는 것이 둘의 차이다.

| 부분 | 내용 |
|---|---|
| 저장 | 참조만 저장한다 — `messages.embeds`(schema v13)에 `[{"thread": "th-…", "id": "m-…"}]`. 스냅샷 사본은 저장하지 않는다(사용자 결정 th-…: 실시간 참조) |
| 해석 | 카드는 **읽을 때** 만든다: `thread_read`가 응답 메시지마다 `embed_cards`를 싣는다. 상태는 `ok`(원문·작성자·세션·시각·본문 앞 240자) / `remote`(다른 데몬의 쓰레드 — 제목·소유 세션만) / `missing`(원문이 없다) |
| 목록 | `GET /api/threads` 목록 응답에는 해석을 넣지 않는다 — 목록 답은 8aw16.9의 변경 커서(`rev`)의 입력이라, 해석이 시각이나 매번 달라지는 값을 실으면 폴링마다 커서가 움직인다. 목록에는 저장된 참조(`embeds`)만 실린다 |
| 클릭 | 카드 전체가 링크다 — 실패한 카드(`remote`·`missing`)에도 링크를 남긴다(사용자 지시). 같은 세션의 쓰레드는 패널 안에서 열리고, 다른 세션은 floating panel이며, 확대 주소는 `#/threads/tree/<th>[/<m>]?project=<project>`다(claunch-8aw16.7의 규칙을 그대로 쓴다) |
| 렌더 | 카드 렌더는 한 함수(`ThreadsPane.embedCards`)이고 세션 패널과 `#/threads`가 같은 것을 쓴다 — plan 항목 embed(claunch-8aw16.11)가 이 렌더러를 이어 쓴다 |
| 거절 | `m-xxxxxxxx` 꼴이 아닌 참조는 400이고, 다른 데몬의 쓰레드로 가는 글에 `embeds`를 실으면 400이다(첨부와 같은 규칙) |

### 다른 세션의 plan 항목을 embed한다 (claunch-8aw16.11)

`thread_reply(thread_id=…, text=…, embeds=["plan:<session>/<item-id>"])` — 위의 메시지
embed와 **같은 저장소·같은 렌더러**를 쓰고, 참조 형식만 넓혔다. plan 항목 전용 표기나
전용 렌더러는 없다(부모 노트 s7450: 형식을 확장하고 `embedCards`에 분기를 더한다).

| 부분 | 내용 |
|---|---|
| 참조 | `plan:<session>/<item-id>` 또는 객체 `{"plan": {"session": …, "item": …}}`. item id는 plan store의 노드 id(`p-read`, `n-769536`)이고, 같은 항목을 두 번 적으면 카드 하나로 접는다 |
| 저장 | 메시지 참조와 같은 열(`messages.embeds`, schema v13, `{"plan": {...}}`). 스냅샷은 저장하지 않는다 — 읽을 때 그 항목의 지금 상태를 본다 |
| 해석 | `ok`(제목·`kind`·`status`·detail 앞 240자·plan의 round) / `missing`(plan이 없거나, 세션이 없거나, store가 거절하거나, 그 id가 없다 — 참조가 적은 세션만 남는다). 메시지 카드의 실시간 참조·실패해도 링크 유지 규칙을 그대로 따른다 |
| 렌더 | `ThreadsPane.embedCards`의 plan 분기. 머리에 제목과 `종류 · 상태` 칩(단계·결정·사람 확인·후속 후보·메모 / 예정·진행 중·완료·건너뜀·막힘)을 달고, 본문에 detail을 보여 준다. 좌측 띠만 초록(`.th-embed-plan`)이고, 해석 실패 카드는 상태 규칙(`.th-embed-missing`)이 이겨 warn 색을 지킨다 |
| 클릭 | 주소 하나가 일을 한다: `#/s/<session>?pane=plan&item=<item-id>`. `app.js` `openSessionPane`이 `planNoticeOpen`으로 넘기고, 캔버스 창이 떠 있으면 그 창의 plan 패널이, 아니면 세션 페이지의 plan 패널이 그 항목으로 `scrollIntoView`하고 1800ms 동안 `.plan-item-hit` 테두리를 켠다 |
| 없는 항목 | 카드 쪽은 `missing` 카드(제목 없이 세션만)를 그리고 링크는 살아 있다. 받는 쪽은 패널에 「계획에서 그 항목을 찾지 못했습니다: <id>」를 `role="status"`로 띄운다 — 조용한 무시는 링크가 깨진 것과 구별되지 않는다 |
| 마운트 전 요청 | 주소는 패널이 마운트되기 전에 읽힌다. `PlanPane.focus(session, id)`가 그 요청을 들고 있다가 그 세션 패널의 첫 오픈에서 적용한다 |
| 다른 데몬 | 다른 데몬의 세션을 가리키는 참조는 이 데몬의 plan store에 그 세션이 없으므로 `missing` 카드가 되고, 링크는 이 데몬의 로컬 주소(`#/s/<session>?pane=plan&item=…`)로 간다 — 그 세션이 이 데몬에 없으면 페이지가 열리지 않는다(메시지 카드의 `remote` 같은 원격 해석은 plan 항목에 없다) |
| 거절 | `plan:` 뒤가 `<session>/<item-id>` 꼴이 아니면(빈 세션·빈 item·슬래시가 더 있는 item) 400이다 |

### 카드 종류 등록 구조 (claunch-gi2ru)

embed 카드의 종류는 `src/claude_launcher/thread_cards.py`의 `KINDS` 한 곳에 선언한다. 종류마다
`CardKind`가 참조 문법(`parse_token`·`parse_object`·`owns`·`dedupe`), 읽기 시점 해석
(`resolve` — 한 페이지에 있는 그 종류의 참조를 한 번에 받는다), 선택적인 `action`(사람이 카드에서
누른 동작을 원본에 기록)을 정한다. 웹 렌더러는 `threads-pane.js`의 `registerCardKind(<이름>, …)`로
같은 이름에 등록한다. 카드는 최상위 키(`plan`, `gds6`)로 종류를 나타낸다 — plan 카드의 `kind`는
plan 항목의 종류이므로 종류 구분자로 쓰지 않는다. 어느 종류도 받지 않은 문자열은 메시지 참조로 읽는다.

| 부분 | 내용 |
|---|---|
| 기존 종류 | 메시지·plan 항목 카드는 이 구조로 옮겼고, 저장 형식과 카드 필드는 바뀌지 않았다(`store._embeds`와 `threads_api.resolve_embeds`는 등록 구조를 부른다) |
| 실패 격리 | 한 종류의 resolve가 예외를 내면 그 종류의 카드만 `missing`이 되고 스레드 읽기는 계속된다 |
| action 경로 | `POST /api/threads/<th>/messages/<mid>/cards/<n>` `{action, …}` — 그 메시지의 n번째 참조의 종류가 선언한 action으로 간다. 대시보드(쿠키) 요청만 받고, 에이전트(행위자 헤더·본문 `session`)와 bearer 요청은 403, action이 없는 종류는 400, 없는 카드는 404다 |

### gds6 설계 결정 카드 (claunch-gi2ru)

`thread_reply(…, embeds=["gds6:<ws>/<run>/<key>"])` — gds6의 설계 결정을 질문을 복사하지 않고
참조로 싣는다. CONTRACT는 gds6-0qw1.63.2(API SHAPE @ 3f39f80f, th-c3e992 m-8d6fe80c)다.

| 부분 | 내용 |
|---|---|
| 참조 | `gds6:<ws>/<run>/<key>` 또는 `{"gds6": {"ws", "run", "key"}}`. 스레드에는 참조만 저장한다(정본은 gds6) |
| 서버 | 참조의 ws와 `planner.workspace`가 같은, 데몬이 아는 보드(등록된 워크스페이스)의 열린 마일스톤 에픽 planner 블록의 `server`. 새 설정 키는 없다. 목록은 읽기 경로 밖에서 300초마다 다시 만든다. 그 ws의 서버가 없거나 둘 이상이면 카드는 `missing`이고 이유(`why`)를 싣는다 |
| 읽기 | `GET /w/<ws>/api/delivery/<run>/decisions/<key>`(machine token, `planner_http._request`). 카드: `question`, `rationale`(앞 240자), `options[{id,label,consequence}]`, `recommended`, `pick`, `chosen`, `round`, `state`(`open`·`answered`·`closed`, GET 409면 `proposing` — 「제안 대기」로 그리고 오류로 다루지 않는다), `link` |
| 시간 상한·캐시 | 한 페이지의 gds6 카드 전부를 병렬로 묻고 전체에 2.5초 상한 하나를 둔다. 넘으면 그 카드는 `remote`(이유 포함). 답은 결정마다 15초 캐시하고 값에 round가 들어 있다. pick이 성공하거나 409를 받으면 그 결정의 캐시를 버린다 |
| 링크 | `planner_http.delivery_link(milestone_gds6._public_for(server), ws, frame_id)`. 응답의 `path`는 공개 주소가 아닐 수 있어 쓰지 않는다. gds6가 지금 답하지 않는 카드도 전에 읽은 frame으로 링크를 유지한다 |
| 고르기 | 카드의 선택지 버튼 → action 경로 → `POST …/decisions/<key>/pick {option, round, by}`. `by`는 `person:<OS 로그인 이름>`이다 — 대시보드 쿠키에 사람 이름이 없어서이고, 웹 로그인이 사람 신원을 갖게 되면 그 값으로 바꾼다(`thread_cards_gds6.person_name`). 응답은 기록 결과와 다시 읽은 카드이고, 409(회차가 바뀜·닫힘·이미 확정)면 지금 회차와 상태를 싣는다. 확정(승인)은 gds6 배달 탭에서 사람이 한다 |
| 렌더 | `th-embed-gds6` 상자(링크가 아니다 — 버튼을 담는다). 머리에 질문·상태·회차와 「gds6에서 열기」 링크, 선택지마다 버튼과 consequence, 권장·선택됨·확정 표시, 고른 사람. `answered`·`closed`는 버튼 없이 그린다 |



newest 모드의 오른쪽은 고른 스레드가 있으면 그것을, 없으면 목록의 첫 행(가장 최근 활동한 스레드)을 보인다.

| 부분 | 내용 |
|---|---|
| 기본 | 고른 것이 없으면 목록의 첫 행을 따라간다 — 그 사이 목록이 바뀌면 오른쪽도 바뀐다(자동 새로고침이 새 스레드를 보여 준다) |
| 고르기 | 목록의 행을 누르면 모드가 그대로인 채 그 스레드가 열리고, 주소가 `#/threads/newest/<th>`가 된다(`threadRow()`의 클릭이 `go(state.view, t.id)`) |
| 유지 | 새로고침·폴링·라우터 재진입은 고른 스레드를 되돌리지 않는다. 되돌아가는 자리는 newest 탭을 누를 때뿐이다 — 그 탭은 newest의 선택만 지우고 `#/threads/newest`로 간다 |
| 두 모드의 선택 | tree의 선택(`state.selected`)과 newest의 선택(`state.newestPick`)은 따로 있다. newest 탭은 자기 것만 비우므로, tree에서 고른 스레드는 newest를 들렀다 tree 탭으로 돌아와도 그대로 열린다 |
| 사라진 선택 | 거른 목록에 없는 스레드를 고른 상태가 되면(세션 필터, 닫힘) 오른쪽은 다시 첫 행으로 돌아간다 |
| 배지 | 목록과 대화 머리의 `newest` 배지는 첫 행에만 붙는다 — newest 모드에서 고른 다른 스레드에는 붙지 않는다 |
| `?project=` | 페이지는 그 쿼리를 읽지 않는다. `app.js` `parseHash()`가 `?` 앞에서 자르고, `syncProjectHash()`가 `history.replaceState`로 주소에 되돌린다 — 대시보드의 프로젝트 선택은 이 페이지의 선택과 무관하다 |

### 작업 현황 카드 — thread_work_report (claunch-z9bx5)

`thread_work_report(thread_id=… | thread_title=…, heading?, text?, items=[…])` — 세션이
지켜보는 작업 목록과 각 작업의 연관 세션을 메시지 한 건으로 보고한다. 패널과 전체
쓰레드 페이지는 그 메시지를 카드로 그린다.

| 항목 | 내용 |
|---|---|
| 입력 | `items`의 각 항목은 `title`(작업 요지), `state`, 선택 항목 `issue`(beads 이슈 id), `sessions`(세션 이름 목록), `note`(한 줄 메모)다. `heading`은 카드 제목(기본 「작업 현황」), `text`는 카드 위에 쓰는 글이다. |
| 상태 | `todo` 예정, `doing` 진행 중, `review` 리뷰 중, `waiting` 대기, `blocked` 막힘, `landed` 착지됨, `done` 완료, `stopped` 중단(`threads/store.py`의 `WORK_STATES`). |
| 상한 | 항목 30개, 항목당 세션 8개, `title` 300자, `note` 500자, `heading` 200자. |
| 저장 | `kind`는 `message`이고 `data.work_report`에 `{heading?, items, lead?}`를 저장한다(`lead`는 `text`). 본문에는 `text`와 같은 항목의 마크다운 목록을 함께 저장한다. 카드를 그리지 않는 읽기 경로(터미널에 타이핑되는 블록, 알림, `thread_read`, CLI)는 본문을 읽는다. |
| 표시 | 카드는 본문의 목록 대신 그려지고 `lead`만 카드 위에 그려진다. `issue`는 `#/beads/<id>`, 세션 이름은 `#/s/<이름>` 링크다. `<세션>@<데몬>` 형식의 이름은 링크 없이 글자로 표시한다. |
| 시점 | 카드는 보고 시점의 기록이다. 읽을 때 세션이나 이슈의 현재 상태를 조회하지 않는다. |
| 목록 | 쓰레드 목록 행의 `last`에는 항목 수만 싣는다(`data.work_report.items`가 정수). `thread_read`의 간략 응답도 같다. |
| 새 쓰레드 | `thread_title`을 주면 그 제목으로 쓰레드를 열고 첫 메시지로 올린다. `thread_id`와 `thread_title` 중 하나만 준다. 도구는 요청을 보내기 전에 항목을 검증하므로, 거절된 보고는 쓰레드를 만들지 않는다. |
| 거절 | 정해지지 않은 `state`, 빈 `title`, 형식에 맞지 않는 `issue`·세션 이름, 정의되지 않은 필드는 400이다. 항목별 상한을 모두 지켜도 `text`와 목록 글을 합친 본문이 `MAX_BODY`(20,000자)를 넘으면 거절한다. 이 검사는 `store.work_report_body` 한 곳에 있고 저장소, 다른 데몬으로의 전달, 도구의 사전 검증이 같은 함수를 호출한다. |
| 다른 데몬 | 다른 데몬이 보관하는 쓰레드에는 본문(글과 목록)만 전달된다. |

HTTP로는 `POST /api/threads/{id}/messages`의 `work: {heading?, items}`다.

### 실행 요청 카드 — thread_shell_request (claunch-ontps)

`thread_shell_request(thread_id=… | thread_title=…, text?, why?, suggestion?, lead?)` — 세션이
자기 셸에 올린 제안(`shell_suggest`)을 쓰레드 메시지로 올린다. 제안은 세션의 `❯ cli` 창에서만
보이고 사용자가 그 창을 열어 두지 않는 경우가 많아, 실행 요청이 보이지 않는 일이 반복됐다. 쓰레드
메시지는 대시보드 알림이 되므로 이 경로로 사용자에게 알린다.

| 항목 | 내용 |
|---|---|
| 입력 | `text`(와 `why`)를 주면 먼저 제안을 만들고 그 id로 게시한다. `suggestion`(`sh-xxxxxx`)을 주면 이미 만든 제안을 게시한다. 둘 중 하나만 준다. `lead`는 카드 위에 쓰는 글이다. |
| 저장 | `data.shell_request`에 `{session, suggestion, text, why?, lead?}`를 저장하고, 본문에는 같은 내용을 마크다운(코드 블록과 이유)으로 저장한다. `text`·`why`는 게시 요청의 글이 아니라 데몬의 제안 기록에서 가져온다. |
| 검증 | 게시하는 세션 자기 셸의 제안이고 상태가 `pending`일 때만 받는다. 다른 세션의 제안이나 없는 id는 404, 이미 결정된 제안은 409, 사용자가 게시하거나 id 형식이 틀리면 400이다. 작업 현황 카드와 함께 쓸 수 없다. |
| 표시 | 패널과 전체 쓰레드 페이지는 입력, 이유, 셸 대기열에서 읽은 현재 상태를 그린다. 대기 중이면 [수락·실행]·[거절]을 보이고, 이 버튼은 cli 창과 같은 사용자 요청(`POST /api/sessions/<세션>/shell/suggestions/<id>/accept|reject`)이다. 제안이 셸 기록을 처음 만든 경우 셸 프로세스는 cli 창의 첫 viewer가 시작하므로, 카드는 셸 상태(`GET /api/sessions/<세션>/shell`의 `exited`)도 함께 읽는다. 셸이 실행 중이 아니면 [수락·실행]을 비활성화하고 cli 창을 먼저 열라는 안내를 보이며, 제안이 대기하는 동안 3초마다 다시 읽어 셸이 시작되면 버튼을 켠다. 그 사이에 셸이 종료되어 수락이 거절되면(409) 그 이유와 cli 창을 열라는 안내를 보인다. [cli 창 열기]는 세션의 cli 창을 연다. |
| 다른 데몬 | 다른 데몬이 보관하는 쓰레드에는 본문(마크다운)만 전달된다. 버튼은 이 데몬의 셸에만 닿기 때문이다. |

HTTP로는 `POST /api/threads/{id}/messages`의 `shell: "<제안 id>"`다.

같은 회차에서 `❯ cli` 버튼과 `▦ panes` 버튼의 점등도 고쳤다. 셸 창을 연 적 없는 세션에서 제안이
셸 기록을 처음 만들면 rail 행이 `exited: true`가 되고, 이전 판정은 그 행을 「셸 없음」으로 읽어 점등과
대기 개수를 모두 끄고 있었다. 지금은 대기 중인 제안이 있으면 두 버튼이 주황 점(`has-news`)으로 켜지고,
개수는 `exited`와 관계없이 표시된다.

### feed 카드의 메시지 한도와 「이전 메시지」 (claunch-8aw16.4)

feed 모드의 한 페이지는 스레드 20개를 싣는다. 각 카드가 스레드의 마지막 메시지 200개를 모두 그리면 한 화면이
최대 4,000 버블이 되고, 응답도 1.5 MB가 되어 3초 poll마다 다시 그려졌다. 그래서 페이지는 각 스레드의 **최근
`HISTORY_PREVIEW`(20)개**만 싣고, 나머지는 카드의 버튼으로 읽는다.

| 부분 | 내용 |
|---|---|
| 서버 | `ThreadStore.history(messages=…)` — 스레드당 마지막 `messages`개(기본 `HISTORY_PREVIEW`=20, 상한 `HISTORY_MESSAGES`=200). 스레드마다 `omitted`(싣지 않은 수), `more`(한 번의 스레드 읽기로 더 가져올 수 있는 수), `total_messages`를 싣는다. 쿼리 `messages=`로 한도를 올릴 수 있다 |
| 카드 | `more > 0`이면 「이전 메시지 N개 더 보기」 버튼, `more == 0`이고 `omitted > 0`이면(200개 상한을 넘는 경우) 세션 패널에서 읽으라는 한 줄 |
| 펼치기 | 버튼은 그 스레드 하나만 `GET /api/threads/<id>?before=0&limit=200`으로 읽어 그 카드를 다시 그린다. 페이지 전체를 다시 읽지 않는다 |
| 폴링 | 펼친 카드는 `state.feedFull`에 남아, 다음 페이지 응답(최근 20개)이 와도 닫히지 않는다. 그 사이 새 메시지가 오면 뒤에 덧붙인다 |
| 측정 | 합성 20스레드 × 200메시지, 같은 코퍼스로 잰 한 쌍이다 — 응답은 실제 `ThreadStore.history()` 답으로 1,475,784 → 162,872 B, DOM 노드 20,322 → 2,182, 첫 그리기 193.1 → 23.4 ms, 변화 없는 poll 22.9 → 1.6 ms(DOM 쪽은 스텁 DOM이라 절대 시간은 실제 브라우저보다 작다) |

### 메시지로 바로 가는 주소 (claunch-6t2m1.1.1)

쓰레드 메시지 참조(`m-…`)를 누르면 그 메시지가 있는 자리로 간다. 렌더러(`app.js` `MD_REF_KINDS`의 `tmsg`)가
`#/threads/tree/<th>/<m-id>`를 만들고, 쓰레드 페이지(`threads-history.js` `open(view, id, msg)`)가 그 메시지를 찾아
스크롤한다.

| 부분 | 내용 |
|---|---|
| 주소 | 네 번째 칸이 메시지다. 세 칸(`#/threads/tree/<th>`)은 지금처럼 대화의 최신 페이지를 연다 — 그 앞 주소는 그대로 유효하다 |
| 읽기 | 대화는 끝에서부터 페이지로 읽히므로, 가리킨 메시지가 첫 페이지보다 위에 있으면 그 메시지가 실릴 때까지 앞 페이지를 더 읽는다(최대 20페이지, ask 점프와 같은 상한) |
| 스크롤 | ask 점프의 pin(`pinAsk`/`settlePin`)을 그대로 쓴다 — 새 규칙을 만들지 않는다. 라우터가 같은 주소로 페이지를 다시 열어도 대상이 유지되고, pin의 5초 기한이 독자가 스크롤을 옮긴 뒤 다시 끌어당기는 것을 멈춘다 |
| 닿지 못하면 | 읽어 온 범위에 그 메시지가 없으면 `.thh-jump-miss` 한 줄로 알리고 멈춘다(무한 읽기 없음). 읽을 앞 페이지가 남았으면 「이전 메시지 더 보기」를 가리키고, 페이지를 모두 읽었으면 이 스레드에서 찾지 못했으며 다른 스레드의 메시지일 수 있다고 적는다(claunch-702bv) |
| 다른 쓰레드의 메시지 | 메시지 앞에 같은 줄로 쓰레드 id가 붙어 있으면(`th-… m-…`, `th-…/m-…`, `th-…(m-…)`, `th-…의 m-…`, `th-… m-a·m-b`) 그 쓰레드를 주소에 쓴다. 다른 대화를 보는 중이어도 마찬가지다 — 종전에는 페이지의 쓰레드로 링크를 만들어 그 쓰레드에 없는 메시지를 가리켰다(claunch-702bv). 사이에 다른 말이 끼면 새 절로 보고 대화의 쓰레드를 쓴다 |
| 쓰레드 문맥 없음 | `m-…`만 있고 어느 쓰레드인지 모르는 자리에서는 종전처럼 `#/threads`(목록)로 간다 |

### 대화는 처음 열 때 맨 아래에서 시작한다 (claunch-8aw16.5)

쓰레드 페이지는 대화를 최신 메시지부터 보여 준다. 첫 진입에서 화면은 대화의 끝(`#threads-view` 스크롤러의 맨 아래)에
서고, 그 뒤의 갱신은 읽던 자리를 지킨다. 세 규칙의 우선순위는 이렇다.

| 진입 | 스크롤 |
|---|---|
| 첫 진입 — 직접 주소(`#/threads/tree/<th>`, `#/threads/newest`), 목록 행 클릭, 새로고침, 열려 있는 대화에서 다른 쓰레드로 전환, tree↔newest 전환 | 대화의 끝(최신 메시지) |
| 폴링·재그리기(claunch-br084.1) | 읽던 자리 그대로 — 목록 패널과 대화 모두 |
| 메시지 주소(`#/threads/tree/<th>/<m-id>`, claunch-6t2m1.1.1) | 그 메시지 — 첫 진입 규칙보다 이긴다 |

| 부분 | 내용 |
|---|---|
| 표시 | `open()`이 주소에 메시지가 없으면 `state.bottomNext`를 세우고, 읽기가 끝난 뒤의 렌더에서 `settleBottom()`이 `#threads-view`를 끝으로 내린 뒤 표시를 지운다 — 한 번만 쓰는 표시다 |
| 왜 렌더에서 | 대화는 비동기로 읽힌다. 「Loading…」을 그린 렌더, 이미 읽어 둔 사본(detailCache)을 그린 렌더, 읽기가 나가 있는 동안 3초 폴링이 목록 변화로 부르는 렌더가 위치를 정하면 실제 응답이 더한 메시지가 화면 아래로 벗어난다 — 표시는 **그 읽기가 답한 렌더**에서만 소모된다(`loadDetail` 성공 갈래가 `state.bottomFresh`에 읽은 쓰레드 id를 세우고, `settleBottom`이 그 id일 때만 표시를 지운다) |
| 사본으로 되돌아온 경우 | 같은 페이지 로드에서 이미 읽은 쓰레드로 돌아오면 사본이 옛 높이로 먼저 그려지고, 뒤따르는 읽기가 새 메시지를 더해 더 길어진다. 표시가 사본 렌더에서 살아남아 읽기 렌더에서 새 높이로 내려간다 |
| 지키는 것 | 갱신 중 위치 유지(claunch-br084.1)와 `m-…` 앵커 이동(claunch-6t2m1.1.1)은 바뀌지 않는다. 같은 표면의 읽음 표시(claunch-8aw16.6)가 「안 읽은 첫 메시지로 이동」을 더하면 그 규칙과의 순서는 두 세션이 직접 정한다 — 정해지기 전까지 맨 아래가 기본이다 |

### MCP 응답 크기 (claunch-2ybw3.5)

데몬의 쓰레드 뷰(`threads/store.py` `_view()`)는 매 응답에 `user_reads` 전체와 마지막 메시지 본문을 싣는다. 웹 패널이
그 값을 쓰므로 데몬 응답은 그대로 두고, MCP 층(`threads_mcp.py`)이 에이전트에게 주는
응답만 줄인다. 모든 쓰레드 도구는 `full: true`를 받으면 줄이기 전의 데몬 응답을 그대로 돌려준다.

| 도구 | 기본 응답 |
|---|---|
| 쓰기(`thread_reply`·`thread_ask`·`thread_open` 등) | `thread`는 `{id, status, guests?}`, `message`는 `{id, reply_to, kind}` — 방금 쓴 본문과 쓰레드 뷰를 다시 싣지 않는다. `mentions` 같은 나머지 키는 그대로다 |
| `thread_read` | 소유 세션: `agent_read` 이후 메시지 + 그 앞 5개(`has_older`가 더 앞이 있는지 알린다). 읽은 적 없는 쓰레드는 전체. 게스트: 최근 10개. `after`·`before`·`limit` 중 하나라도 주면 그 조회를 그대로 한다 |
| `thread_read`의 메시지 (claunch-trh9f.16) | 각 `body`를 앞 200자로 자르고 `body_chars`에 전체 길이를 싣는다(잘린 본문이 있으면 응답에 그 사실과 `bodies="full"` 안내를 `note`로 단다). `images`·`data`·`reply_to`·`files`·`ref`·`embeds`는 그대로 남는다. `bodies="full"` 또는 `full: true`면 본문이 온전히 온다. 데몬 응답은 그대로다 |
| `thread_read`의 다음 쪽 (claunch-trh9f.16) | 남은 메시지가 있으면(`more: true`) `next`에 그 응답의 마지막 메시지 `id`가 실린다 — 그 값을 `after`로 주면 다음 쪽이다. 남은 것이 없으면 키가 없다 |
| `thread_list`·`thread_read`의 `thread` | `user_reads`·`last`의 본문 전체를 빼고 `last`는 `{id, author, at, excerpt}`(160자)로 줄인다. `guests`는 세션 이름 목록이다 |

라우팅: 답장이 **멘션을 하나도 갖지 않으면 인용한 메시지의 작성자**에게 타자된다 — 게스트의 메시지에 답하면
그 게스트, 소유 세션의 메시지에 답하면 소유 세션이다. 사용자의 메시지에 답할 때는 답장을 쓴 주체가 가른다:
**사용자가 쓴 답장이면 소유 세션**이 받고(그 세션이 답한다), **세션이 쓴 답장이면 어느 세션도 아니다**(사용자는
패널에서 읽는다). 멘션이 하나라도 있으면 기존 「멘션」 절의 규칙이 그대로 이긴다. 작성자 자신은 언제나 대상에서
빠진다.

- 사본(빠른 포크)은 새 `mid`를 받고 `reply_to`를 사본의 id로 옮긴다 — 원본의 id를 사본에서 가리킬 수 없다.
- 패널은 아직 읽지 않은 원문을 id로만 표시한다(`thread_read`로 찾을 수 있다).

## 메시지를 인용해 새 쓰레드 시작 (claunch-vkkmp.1.1.1)

메시지의 동작 줄에 「답장」 옆으로 「인용해서 새 쓰레드로 시작」 버튼이 선다. 누르면 새 쓰레드 시작 폼이 그 메시지를
인용한 상태로 열리고, **실제 생성은 사용자가 「시작」을 누를 때** 일어난다 — 버튼 클릭만으로는 요청이 나가지 않는다.

| 부분 | 내용 |
|---|---|
| 요청 | `POST /api/threads`의 `from: {thread, message}`. 그 쓰레드가 그 message id를 갖는지 확인하고, 아니면 400(없는 쓰레드면 404)이다 — 끊어진 인용은 저장되지 않는다. `qa`·`fork`와 배타가 아니다 |
| 저장 | `threads.quote`(JSON `{thread, id, author, who, at, text}`, schema v8에서 더해졌다). `reply_to`는 이 쓰레드 안의 메시지만 가리키므로 다른 쓰레드의 메시지를 인용하는 자리는 `quote`가 맡는다. 원문의 작성자·시각·첫 줄을 복사해 두므로 원본이 닫히거나 이름이 바뀌어도 상자는 그대로다 |
| 첫 메시지 없음 | 인용은 **쓰레드의** 필드다. 첫 메시지를 비워 두고 시작해도 대화 위에 상자가 남는다(`messages`에는 본문 없는 행을 둘 수 없다) |
| 화면 | 패널의 폼은 제목 아래 `.th-about-from` 칩(`인용한 메시지 · m-… <발췌>`, 「연결 해제」)을 띄우고, `create()`가 `body.from`을 보낸다. 만들어진 쓰레드는 대화 위에 `.th-quote.th-quote-from`(「이 메시지에서 시작됨」, 「원문 쓰레드」 링크)을 그린다 |
| 아카이브 | 전체 쓰레드 화면에는 새 쓰레드 폼이 없다. 같은 버튼이 `ThreadsPane.composeQuote`로 인용을 패널에 넘기고 주소를 `#/s/<세션>`으로 옮긴다 — 도착하면 폼이 이미 그 메시지를 인용한 채 열려 있다 |
| 블록 | 전달 블록에 `The user started this thread from message m-… of thread th-… (<작성자>): "<첫 줄>"` 줄이 붙는다 — 세션이 원문을 찾아 읽을 수 있게 |

## 이미지 첨부 (claunch-shl2r)

사용자 메시지에 이미지를 붙일 수 있다. 텍스트 없이 이미지만 보내도 된다. 에이전트의 `thread_reply`에는 이미지가 없다.

| 단계 | 위치 | 내용 |
|---|---|---|
| 첨부 | `threads-pane.js` | 입력창에 붙여넣기(Ctrl+V), 대화 영역·새 쓰레드 폼에 끌어다 놓기, `🖼` 버튼(여러 장 선택). 보내기 전까지 입력창 위에 썸네일로 남고 `×`로 뺀다 |
| 업로드 | `POST /api/threads/images` | 이미지 한 장을 원본 바디로 올린다. 새 세션 오프닝 이미지와 같은 스테이징(`daemon/opening_images.py`, 24MiB, png/jpeg/gif/webp)이고 id를 돌려준다 |
| 게시 | `POST /api/threads`, `POST /api/threads/{id}/messages`의 `images` | 스테이징 id 목록(최대 10장). 데몬이 파일을 `daemon_dir()/thread-images/`로 옮기고 메시지의 `messages.images`(스키마 v3)에 `{name, type, bytes}`로 기록한다. 게시가 거절되면 파일을 스테이징으로 되돌린다 |
| 전달 | `daemon/threads_api.py` | 세션에 보내는 블록에 각 파일의 경로를 적는다. 하네스가 이미지를 받는 살아 있는 세션(`image_paste_keys` 또는 path 전송 선언)에는 블록보다 먼저 이미지를 입력창에 붙여 넣는다 — 'type for this session'의 이미지 붙여넣기와 같은 경로(`api._opening_image_step` → `_deliver_pasted_image`)다. 보류된 세션은 경로만 받는다 |
| 기록 | `GET /api/threads/{id}/images/{name}` | 그 쓰레드 메시지가 가진 이미지만 내준다. 패널의 말풍선과 쓰레드 페이지(`threads-history.js`)가 이 경로로 이미지를 다시 보여 준다. `thread_read`가 돌려주는 메시지의 `images`에는 파일 `path`가 있다 |

이미지 파일은 세션 디렉터리가 아닌 데몬 디렉터리에 둔다. 쓰레드 기록은 세션이 끝난 뒤에도 남기 때문이다.

## 마크다운 표시 (claunch-ok72g)

사용자·에이전트 메시지의 본문은 공용 렌더러 `mdInto`(`src/claude_launcher/web/static/app.js`)가 그린다. 같은 렌더러가 스텝 리포트·QA·지식·관찰 화면의 본문에도 쓰이므로, 아래 문법은 쓰레드 밖에서도 같은 모양으로 나온다.

| 문법 | 렌더 결과 |
|---|---|
| 제목·굵게·기울임·취소선·인라인 코드·인용·표·코드펜스·구분선·중첩·순서 목록 | 해당 요소. HTML 태그는 요소가 되지 않고 글자로 남는다 |
| `[라벨](주소)` | 링크. http(s)·`mailto:`·`#`·`/`로 시작하는 주소만 따르고, 그 밖의 스킴(`javascript:`, `data:` 등)은 라벨을 불활성 텍스트로 보여 준다 |
| 맨 URL | 문장에 그대로 쓴 http(s) 주소를 앵커로 만든다. 코드 span 안·링크 라벨 안·단어에 붙은 주소는 링크가 되지 않는다. 문장 끝 구두점(`. , ; : ! ?`)과 주소가 열지 않은 닫는 괄호는 링크 밖에 남는다 |
| `![대체 텍스트](주소)` | 이미지. http(s)·루트 절대·상대 경로만 싣고, 그 밖의 스킴은 대체 텍스트를 불활성으로 보여 준다. `referrerpolicy=no-referrer`·`loading=lazy`이며 쓰레드 말풍선 안에서는 높이가 320px로 제한된다 |
| `- [ ]` / `- [x]` | 비활성 체크박스가 앞에 붙은 목록 항목. 상태를 그릴 뿐 눌러서 바꿀 수 없다 |
| beads 이슈 id | 그 보드 페이지로 가는 링크 |

이미지와 링크는 열람자의 브라우저가 그 주소로 요청을 보낸다. 에이전트가 쓴 본문이 외부 호스트를 가리킬 수 있고, 이미지의 경우 그 요청이 언제 도착했는지가 그 호스트에 보인다. 페이지 주소는 `referrerpolicy=no-referrer`로 숨기지만, 외부 요청 자체를 없애려면 `mdImage` 규칙을 빼야 한다.

## 파일 첨부 (claunch-5gpcf)

사용자 메시지에 종류와 관계없이 파일(프로파일링 파일, 로그 등)을 붙일 수 있다. 텍스트 없이 파일만 보내도 된다.

| 단계 | 위치 | 내용 |
|---|---|---|
| 첨부 | `threads-pane.js` | `📎` 버튼(여러 개 선택). 이미지가 아닌 파일을 끌어다 놓거나 붙여 넣어도 파일로 첨부된다. 보내기 전까지 입력창 위에 이름·크기 칩으로 남고 `×`로 뺀다 |
| 업로드 | `POST /api/uploads?name=<파일 이름>` | 파일 한 개를 원본 바디로 올린다. 디스크에 바로 기록하며 상한은 `daemon.upload_max_bytes`(기본 2 GiB)다. `daemon/uploads.py`의 스테이징(`daemon_dir()/uploads/<id>/<이름>`, 24시간 뒤 정리)이고 id를 돌려준다 |
| 게시 | `POST /api/threads`, `POST /api/threads/{id}/messages`의 `files` | 스테이징 id 목록(최대 10개). 데몬이 파일을 `daemon_dir()/thread-files/<id>/`로 옮기고 `messages.files`(스키마 v5)에 `{id, name, bytes}`로 기록한다. 게시가 거절되면 파일을 스테이징으로 되돌린다 |
| 전달 | `daemon/threads_api.py` | 세션에 보내는 블록에 파일마다 `[claunch attachment] <이름> (<크기>) <경로>` 줄을 적는다. 클립보드는 쓰지 않는다 |
| 기록 | `GET /api/threads/{id}/files/{fid}/{name}` | 그 쓰레드 메시지가 가진 파일만 내려받기로 내준다. 게시 후 30일이 지나면 데몬이 파일을 지우고(시작 시와 1시간마다 정리), 메시지의 `files`에 `expired: true`가 붙으며 이 경로는 410을 돌려준다. 패널은 만료된 파일을 「만료됨」으로 표시한다 |

## QA와 연결 (claunch-78dpm)

쓰레드와 세션 QA(`qa_*` 도구, `src/claude_launcher/qa/store.py`)는 별개의 기능이고 저장소도 따로다.
둘을 잇는 연결은 양쪽에 하나씩 있다. 둘 다 만들 때 정해지고 바뀌지 않는다.

| 연결 | 저장 위치 | 만드는 방법 |
|---|---|---|
| 쓰레드 → 다루는 질문 | `threads.qa` | 사용자: QA 카드의 「쓰레드로 논의」, 또는 제목에 질문 id(`qa-78302411: …`)를 넣어 연 쓰레드. 에이전트: `thread_open(qa=…)` 또는 같은 제목 규칙. API `POST /api/threads {qa}` |
| 질문 → 출처 쓰레드 | `questions.thread` | 에이전트: `qa_ask(thread=…)`. 사용자는 쓰레드의 「QA로 정리 요청」으로 요청한다(사용자는 질문을 만들 수 없다) |

연결은 같은 세션 안에서만 만든다. 다른 세션의 질문·쓰레드, 없는 id는 라우트가 거절한다(400·404).
질문이 삭제되면 쓰레드 쪽 연결은 남고 상태가 `deleted`로 표시된다.

목록 응답(`GET /api/threads`, `GET /api/qa`, 쓰레드 읽기·열기·쓰기 응답)의 각 행에 `links`가 붙는다
(`daemon/talk_links.py`). 각 항목은 `{id, title, status, rel}`이고 `rel`은 다음 중 하나다.

| 기준 | rel | 뜻 |
|---|---|---|
| 쓰레드 | `subject` | 이 쓰레드가 다루는 질문 |
| 쓰레드 | `filed` | 이 쓰레드에서 만들어진 질문 |
| 질문 | `discussion` | 이 질문을 다루려고 연 쓰레드 |
| 질문 | `source` | 이 질문이 나온 쓰레드 |

### 흐름 1: 질문에서 쓰레드로

1. 세션이 `qa_ask`로 질문을 올린다.
2. 사용자가 답하기 전에, 또는 답한 뒤 이어서 논의가 필요하면 QA 카드의 「쓰레드로 논의」를 누른다(닫힌
   질문에도 버튼이 있다). 쓰레드 창에 새 쓰레드 양식이 열리고, 제목은 `<질문 id>: <질문 제목>`, 연결 질문은
   그 질문으로 채워진다.
3. 첫 메시지와 함께 열면 전달 블록에 `This thread is about your QA question qa-… (상태): "제목"` 줄이 붙는다.
   이후 그 쓰레드의 모든 사용자 메시지에도 같은 줄이 붙는다.
4. 논의로 질문이 바뀌면 에이전트가 `qa_update`로 고친다. 사용자는 QA 카드에서 답한다.
5. 답 전달 블록(`[claunch qa]`)에 그 질문의 쓰레드 목록이 붙는다. 에이전트는 결과를 쓰레드에도 남긴다.

### 질문 id로 연결 (claunch-236ei)

쓰레드 창에서 직접 연 쓰레드도 질문 id로 연결된다. `qa` 없이 열린 쓰레드의 제목에 같은 세션 질문의 id
(`qa-` + 16진수 8자리)가 정확히 하나 있으면 데몬이 그 질문을 `threads.qa`로 기록한다. 제목에 해당하는 id가
없으면 첫 메시지를 같은 규칙으로 본다. 해당 id가 둘 이상이면 연결하지 않는다. 다른 세션의 질문 id와 없는
id는 무시한다(거절하지 않는다). 판정은 `talk_links.subject_in`이다.

사용자 메시지 본문에 같은 세션 질문의 id가 있으면(쓰레드가 다루는 질문은 제외) 전달 블록에 질문마다
`The user's message names your QA question qa-… (상태): "제목".` 줄이 붙는다(`talk_links.mentioned`).
에이전트는 그 id를 `qa_list`(닫힌 질문은 `closed=true`)로 읽고 답한다.

### 흐름 2: 쓰레드에서 질문으로

1. 쓰레드에서 대화하다 사용자 결정이 필요한 지점이 나온다.
2. 에이전트가 스스로 `qa_ask(thread=…)`로 올리거나, 사용자가 쓰레드의 「QA로 정리 요청」을 누른다.
   그 요청은 쓰레드 메시지(`ask_qa: true`)로 전달되고, 전달 블록에 `qa_ask(..., thread="th-…")`로 올린 뒤
   쓰레드에 질문 id를 답하라는 지시가 붙는다.
3. 질문 카드에는 출처 쓰레드 링크가, 쓰레드 머리에는 만들어진 질문 링크가 나타난다.

### 화면: thread | qa | both

터미널 헤더의 `▦ panes ▾` 목록에 있는 `🗪 threads`와 `? qa` 항목은 같은 대화 창(`talk-pane.js`)을 연다(헤더의 pane 버튼은 이 목록 하나로 모였다. 목록의 각 항목은 원래 버튼을 누른 것과 같다, claunch-u7mcb.6). 창 위쪽의 서브 탭으로
`쓰레드`, `QA`, `둘 다`(2열: 왼쪽 쓰레드, 오른쪽 QA)를 고른다. 고른 탭은 세션별로 기억된다(`sessLayout.pane`
값 `threads`·`qa`·`both`).
`둘 다`에서는 두 버튼이 모두 켜진 상태로 표시된다. 그 상태에서 버튼 하나를 누르면 그 버튼의 열만 닫히고 다른 쪽
단독 탭으로 바뀐다(`? qa` → `쓰레드`, `🗪 threads` → `QA`). 단독 탭에서 켜진 버튼을 누르면 분할 창이 닫힌다
(`app.js`의 `splitAfterPress`).
`둘 다`에서는 두 열 사이에 드래그 바(`.talk-split`)가 있다. 끌면 QA 열의 폭이 바뀌고(오른쪽 끝 고정, 나머지는
쓰레드 열), 쓰레드 열 안의 목록/본문 바(`.th-split`)와 합쳐 목록 | 본문 | QA의 3열을 각각 조절할 수 있다. 폭은
놓을 때 브라우저에 저장되고(`localStorage`의 `claunch_talkqaw`, 모든 세션 공통) 바를 두 번 누르면 지워져
두 열이 같은 폭으로 돌아간다. QA 열은 220px 이상, 쓰레드 열은 400px 이상을 유지한다. 둘을 함께 지킬 수 없을 만큼 좁으면 QA 열의 220px가 우선한다. 좁은 화면(820px 이하)에서는
바가 숨겨진다.

- QA 카드의 쓰레드 링크를 누르면 그 쓰레드가 선택된다. `QA` 탭에 있었으면 `둘 다`로 바뀐다.
- 쓰레드 머리의 질문 링크를 누르면 그 질문 카드로 스크롤하고 강조한다. `쓰레드` 탭에 있었으면 `둘 다`로 바뀐다.
- 한쪽 탭에서 링크를 따라갈 때 `둘 다`로 바꾸는 이유: 링크의 출발점(질문 또는 쓰레드)이 화면에 남아 있어야
  둘을 비교하며 읽을 수 있다.

## 다른 기능에서의 쓰레드

- 에이전트가 쓰레드에 쓸 때는 `thread_reply`를 쓴다. 데몬 안의 다른 모듈이 사용자 메시지를 한 쓰레드에
  넣을 때는 `app["threads_post_user"]`(`daemon/threads_api.py`의 `owner_message`)를 쓴다 — 저장소 행,
  소유 세션과 게스트 타이핑, QA 링크가 이 한 경로에 있다.
- 회차의 판단 근거를 모을 때 쓰레드의 꼬리만 필요하면 `ThreadStore.tail(tid, limit)`을 쓴다. `read`는
  `after`로 앞에서부터, `before`로 뒤에서부터 페이지를 넘기고, `tail`은 마지막 메시지만 준다(읽음 위치는 움직이지 않는다).

## 긴 대화의 페이징 (claunch-jfb6u)

대시보드의 두 화면(세션 쓰레드 패널 `threads-pane.js`, 전체 쓰레드 페이지 `threads-history.js`)은 대화를 처음부터
전부 받지 않는다. `GET /api/threads/{id}`가 받는 인자와 응답 키는 이렇다.

| 인자·키 | 뜻 |
|---|---|
| `limit` | 한 번에 받을 메시지 수. 상한은 `threads/store.py`의 `PAGE`(500) |
| `after=<seq 또는 m-id>` | 그 커서 **뒤**에서부터 오래된 순으로 |
| `before=<seq 또는 m-id>` | 그 커서 **앞**의 `limit`건, 오래된 순. `before=0`이면 쓰레드의 끝에서부터 |
| `more` | 뒤에 더 있다(`after` 방향의 페이지) |
| `has_older` | 응답의 첫 메시지 앞에 메시지가 더 있다 |
| `before` | 이 응답이 뒤에서부터 읽은 페이지인가 |

`after`와 `before`는 함께 쓰지 않는다 — 읽는 방향을 하나 고른다. 패널은 `before=0&limit=30`으로 열고, 대화를
위로 스크롤하거나 「이전 메시지 더 보기」를 누르면 `before=<첫 seq>`로 이전 페이지를 붙인다. 정렬은 바뀌지 않는다
(최신이 최하단). 읽어 둔 대화는 `localStorage`(`<storageKey>:convo`)에 쓰레드 24개·2 MiB 상한으로 남겨, 다시
열 때 서버 응답 전에 그린다. 쓰레드 목록도 두 화면 모두 20행씩 그리고 스크롤에 따라 늘린다.
- 여러 세션의 쓰레드에 한 번의 입력으로 말하는 기능은 `docs/mega-thread.md`다.

## 쓰레드 페이지의 자동 새로고침 (claunch-8vofx)

전체 쓰레드 페이지(`#/threads/tree/<id>`, `#/threads/newest`, `#/threads/feed`, `threads-history.js`)는 열려 있고 탭이
보이는 동안 3초마다 자기 목록 경로를 다시 읽는다.

| 단계 | 위치 | 내용 |
|---|---|---|
| 변경 표시 | `ThreadStore.stamp()` | threads 테이블 집계 1회(쓰레드 수, `updated_at` 최댓값, `last_seq` 합, open 수, 제목 길이 합, 읽음 위치 합)와 즐겨찾기 id 목록(claunch-8aw16.12)의 해시. 메시지 추가·닫기·다시 열기·이름 변경·ask 응답·사람의 읽음 위치 이동(claunch-8aw16.6)·즐겨찾기 토글에서 바뀐다. 운영자 대화는 포함하지 않는다 |
| 조건부 응답 | `GET /api/threads/index`, `GET /api/threads/history`, `GET /api/threads/rail`의 `since` | 응답마다 `stamp`를 싣는다. `since`가 지금 stamp와 같으면 목록(레일은 세션 행)을 만들지 않고 `{"unchanged": true, "stamp"}`만 돌려준다. 레일의 증분 응답은 아래 「레일의 증분 응답」 절이 정한다 |
| 폴링 | `threads-history.js` `poll()` | app.js의 `visiblePoll`로 숨은 탭에서는 건너뛴다. 페이지 자신의 읽기·게시가 진행 중이면 건너뛴다. 받은 목록이 이전과 같으면 다시 그리지 않고, 오른쪽 대화는 그 쓰레드의 행(`last_seq`·`updated_at`·status·제목)이 바뀐 경우에만 다시 읽는다. 다시 그릴 때 목록 패널의 스크롤 위치와 입력창의 커서 위치를 유지한다 |

stamp가 놓치는 경우는 하나다: 쓰레드의 마지막 변경과 같은 초 안에 같은 길이의 제목으로 이름을 바꾼 경우. 이후 어떤 변경이든 생기면 함께 반영된다.

### 레일의 증분 응답 (claunch-ke84b)

대시보드의 세션 레일은 `GET /api/threads/rail`을 폴마다 읽는다. 이 응답이 세션 전체(약 1.4 MB)를 매번 다시 만들던 것을, 클라이언트가 들고 있는 답의 `stamp`를 `?since=`로 돌려보내는 조건부 응답으로 바꿨다(PR #1822). 응답은 셋 중 하나다.

| 클라이언트가 보낸 것 | 서버가 답하는 것 |
|---|---|
| `since` 없음 | 전체 응답. `{"sessions": …, "stamp": …, "partial": false, "removed": []}` — `store.rail()`의 답에 이 세 키가 더해지고, API 층(`daemon/threads_api.py`의 `h_rail`)이 `nudges`·`nudges_error`를 붙인다 |
| `since`가 지금 stamp와 같음 | `{"unchanged": true, "stamp": …}`. 세션 행을 만들지 않는다 |
| `since`가 다름 | 증분. `{"sessions": <움직인 세션의 행만>, "stamp": …, "partial": true, "removed": []}` |

- **stamp(워터마크)** — `ThreadStore.rail_mark()`의 여섯 값(최신 agent 메시지의 `seq`, `threads.updated_at` 최댓값, `COUNT(threads)`, open 수의 합, 제목 길이의 합, muted의 합)을 `_rail_token()`이 url-safe base64로 인코딩한 문자열이다. 운영자 대화는 집계에서 빠진다. 모든 응답이 이 값을 싣는다.
- **증분의 범위** — `rail(since=…)`이 두 창으로 움직인 세션을 고른다: `messages.seq > since.seq`(그 뒤에 쌓인 agent 메시지)와 `threads.updated_at >= since.at`. `>=`인 이유는 `updated_at`이 초 단위라서다 — `since`를 읽은 같은 초에 커밋된 변경을 `>`가 놓친다. 같은 초의 행이 한 번 더 실리지만 행 전체를 보내므로 재전송은 멱등이다. 워터마크는 세션 행보다 먼저 읽는다 — 그 사이에 들어온 쓰기는 클라이언트의 stamp 밖에 있으므로 다음 폴이 그 행을 다시 싣는다.
- **전체 응답으로 돌아가는 경우 셋** — `_rail_changed_since()`가 증분을 포기하는 갈래다. ① 삭제: `COUNT(threads)`가 줄면 행이 사라진 것인데 삭제 표시(tombstone)가 없다. ② 음소거 변경: muted는 `updated_at`을 움직이지 않으므로 워터마크가 지목할 세션을 알 수 없고, 그 값이 답글 행의 `notify`를 정한다. ③ 다른 타임라인의 토큰: 저장소가 다시 세워져 클라이언트의 `seq`·`updated_at`이 이 저장소보다 앞서면, 창이 아무것도 찾지 못해 클라이언트가 이 데몬에 없는 행을 들고 남는다.
- **삭제 판정의 한계** — 삭제로 읽는 갈래는 `COUNT(threads)`가 줄었을 때 하나뿐이다. 같은 창에서 삭제와 새 쓰레드 열기가 함께 일어나면 COUNT가 그대로여서 삭제된 세션을 아무것도 지목하지 못하고, 그 행은 그 세션이 다시 움직일 때까지 클라이언트에 남는다. 클라이언트의 5분 전체 재조회가 이 드리프트를 회수한다.
- **클라이언트(`app.js`)** — `threadsRailStamp`가 마지막 `stamp`를 행들과 함께 `localStorage`에 `{stamp, rows}`로 저장하고, 다음 폴에 `since`로 보낸다. 새로고침 뒤 첫 폴도 그 캐시에서 증분으로 시작한다. `RAIL_WHOLE_MS`(5분)마다 stamp를 버리고 전체 응답을 다시 읽는다.
- **`nudges`** — 응답의 `nudges`는 증분·`unchanged` 모두에 실린다. 작고, 워터마크를 움직이지 않는 변화(ask의 nudge 시계가 그 행을 도장 찍는다)로도 바뀌기 때문이다.
- **캐시** — `?since=`는 캐시 키의 일부다(`daemon/shared_reads.py`). 증분 답은 전체 답을 밀어내지 않고 나란히 캐시된다.
- 시험: `tests/test_threads_store.py`(구획 창, 같은 초 재전송, 새 쓰레드 열기가 폴백을 부르지 않음), `tests/test_threads_api.py`, `tests/web/railsince_check.js`.

## 패널 안의 thread·message 참조 (claunch-8aw16.7)

메시지 본문의 `th-…`/`m-…` 참조는 페이지의 마크다운 렌더러(`app.js`의 `MD_REF_KINDS`)가
`#/threads/tree/<th>[/<m>]` 링크로 그린다. 세션 페이지의 쓰레드 패널(`threads-pane.js`)은 그 클릭을
자기가 받아, 대화를 보던 자리를 벗어나지 않게 처리한다.

| 갈래 | 동작 |
|---|---|
| 같은 세션의 쓰레드 | 패널이 그 쓰레드로 바뀐다(`select`). 페이지 주소는 그대로다 |
| 같은 세션의 메시지(`m-…`) | 그 쓰레드를 열고, 메시지가 그려질 때까지 위 페이지를 읽은 뒤 그 행으로 스크롤한다(`jumpToMessage`, ask 목록의 `jumpToAsk`와 같은 걸음) |
| 다른 세션의 쓰레드·메시지 | 패널 위에 창(`.th-float`)이 뜨고 쓰레드 제목·소유 세션이 머리에 실린다. 대화는 읽기 전용(`GET /api/threads/{id}`)이고, 확대 버튼이 전체 쓰레드 페이지로 간다 — `#/threads/tree/<th>[/<m>]?project=<project>`(`project`는 그 세션의 기록에 든 project, 없으면 `default`) |
| 이 세션의 닫힌 쓰레드 | 패널이 읽는 목록(`GET /api/threads?session=…`)은 `closed` 기본값이 1이라 닫힌 쓰레드도 들어온다 — 다른 쓰레드와 같이 패널 안에서 열린다 |
| 그 밖의 링크(`http…` 등) | 패널이 가로채지 않는다 — 브라우저의 기본 이동 그대로 |
| 수정키 클릭(Ctrl·Shift·Alt·Meta) | 패널이 가로채지 않는다 — 새 탭·새 창으로 여는 브라우저 기본 동작 그대로 |

- 판정은 목록(`allThreads(list)`) 하나에서 온다. 세션 이름을 링크에서 추측하지 않는다. 닫힌 쓰레드
  때문에 따로 두는 갈래는 없다(목록에 들어오므로 같은 규칙을 탄다).
- 창은 `host`의 `.th-pane` 옆에 붙는다. 패널의 폴링 재그리기가 대화를 다시 그려도 창은 그대로 남고,
  `unmount`(패널이 내려감)와 함께 사라진다. `닫기` 버튼과 Esc 대신의 명시적 닫기 동작은 그 버튼 하나다.
- 같은 규칙이 인용 상자의 「원문 쓰레드」 링크에도 적용된다.
- 하네스: `tests/web/threadslink_check.js` — 같은 세션 이동·메시지 스크롤(위 페이지를 실제로 읽는지
  포함), 다른 세션 창과 확대 주소(`project` 포함, 메시지 경로 포함), 목록에 든 닫힌 쓰레드가 화면에
  오는지, 수정키 클릭에서 처리기가 물러나는지, 남의 링크를 건드리지 않음을 잰다.
- 인접 표면: `claunch-8aw16.8`(전체 쓰레드 페이지의 답장·세션 패널 링크, s7448)이 같은 링크 이동 규칙을
  쓴다. 공유 코드를 만지면 두 세션이 직접 조율한다.

## 범위 밖

- 메시 연합: 쓰레드는 그 세션을 실행하는 데몬에만 저장된다. 다른 데몬에서 읽고 답하는 경로와 다른 데몬의
  세션을 게스트로 두는 경로는 위의 「다른 데몬과의 쓰레드」가 정한다. 다른 데몬에서 새 쓰레드를 만드는 경로는 없다.
- 게스트 메시지의 대시보드 알림: rail의 `replies`는 소유 세션의 답만 싣는다. 게스트 메시지는 패널의 점(●)으로만 표시된다.
- 모바일 레이아웃: 분할 영역은 넓은 화면에서만 열린다.
