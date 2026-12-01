# 관측 API — `GET /api/observer`

관측 화면(`#/observer`)이 읽는 응답의 조회 규칙을 적는다. 정본은
`src/claude_launcher/daemon/observer.py`의 `snapshot` 라우트와 그 아래
`include_set`·`limit_of`·`encode_cursor`이고, 이 문서는 부르는 쪽이 알아야
하는 것만 옮긴다(claunch-dszc0).

## 쿼리 인자

| 인자 | 의미 |
|---|---|
| `ended` | `1`/`true`/`yes`면 종료 세션의 타임라인까지 만든다. 없으면 종료 행은 경량 행(`events: []`, `events_omitted: true`)이다 |
| `include` | 기본에서 뺀 생애주기를 되돌린다: `killed`, `archived`, 또는 `all`. 여러 값은 `include=killed,archived`처럼 쉼표로, 또는 키를 반복해 준다. 모르는 값은 400 |
| `limit` | 페이지 크기. 없으면 남은 전부를 한 응답에 싣는다(종전 호출자 보존). `0`은 행 없이 `total`만, 음수·비정수는 400 |
| `cursor` | 앞 페이지의 `next_cursor`. `limit` 없이 주면 400 |
| `names` | 그 이름들만. 쉼표 또는 키 반복. 종료 행 상세를 한 행만 받을 때 쓴다 |

## 기본 응답은 killed·archived를 뺀다

2026-12-01 실측: 응답 5.33 MB·8,019행 가운데 archived 5,154행(2.13 MB)과
killed 2,439행(1.07 MB)이 **행의 94.7%·바이트의 64.5%**였다. 그래서 기본
응답은 그 두 생애주기를 빼고(`session.session_category`의 분류를 쓴다),
나머지 종료 상태(paused·hold·delayed·failed)와 실행 중 행은 그대로 싣는다.
관측 화면의 「종료된 세션 포함」이 `include=killed,archived`를 붙인다.

`counts` 같은 별도 집계는 없다. 함대 사용량(`usage_summary`)은 페이지와
무관하게 서버가 전체에서 집계해 싣는다.

## 페이지와 cursor

- 순서는 `manager.list()` 순서이고, cursor는 마지막 행의 **이름**을 기준으로
  한다. cursor 뒤에서 세션이 죽어도 그 앞의 행들이 밀리지 않는다. 기준
  이름이 사라졌으면 cursor에 함께 담은 위치를 쓴다.
- cursor는 생애주기 필터(`include`)와 `ended`를 함께 고정한다. 순회 중에
  그 둘이 달라지면 다른 집합을 답하게 되어 같은 세션이 두 번 나오거나
  빠질 수 있으므로, 필터가 다른 cursor는 400으로 거절한다.
- 순회 중 생애주기가 바뀌는 세션은 그 자리에서 보이거나 빠질 수 있다
  (killed가 되어 기본 응답에서 빠지는 경우). 다음 순회가 그 사실을 싣는다.
- `total`은 필터를 적용한 집합의 크기이고, `next_cursor`는 다음 페이지가
  없으면 `null`이다. 두 키는 페이지화를 모르는 옛 호출자에게는 없는 것과
  같다 — 그 호출자는 `limit`을 주지 않으므로 한 응답을 받는다.

## 루프를 막지 않는 것

세션 파일 읽기(`warm`), 기록 인덱스 읽기(`_recorded`), 조립(`snapshot`)과
인코딩(`_dumps`)은 모두 워커 스레드에서 돈다. 페이지 선택만 루프에서 하고,
그 선택은 파일을 읽지 않는다. 상태 저장(`observer.save()`, 전 세션 파일을
`tempfile`+`os.replace`로 쓴다)도 라우트에서 부르면 스레드로 넘긴다. 쓰기
비용 자체는 `claunch-oopm9`의 몫이다.
