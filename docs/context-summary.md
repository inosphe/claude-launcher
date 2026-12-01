# 대화 맥락 요약

claunch-5cijd.1 (상위 claunch-5cijd의 1단계). 세션의 대화를 대화가 늘어나는 동안 증분으로 요약하는
데몬 내부 기능이다. 에이전트 세션을 띄우지 않고 API 호출만 쓴다. observer(`daemon/observer.py`)와
operators v2(`operators_v2.py`)는 읽지 않고 호출하지 않는다.

2단계(claunch-5cijd.2)는 사건(thread 글, thread_ask, QA, plan 결정, cflow2 게이트)을 각 저장소의 기록에서
읽어 구간에 인용으로 붙인다. 규격은 아래 「사건 인용」 절에 있다.

3단계(claunch-5cijd.3)는 세션 트리, 닿음, stack, 묶음 요약이다. 규격과 API 응답 형식은 아래 「트리, 닿음, stack」 절에 있고,
그 절이 화면(claunch-5cijd.5)이 읽는 계약이다. 화면은 아래 「화면」 절에 있고, 원장을 직접 읽지 않고 `/api/ctxsum` 라우트만 읽는다.

## 구성

| 부분 | 위치 | 내용 |
|---|---|---|
| 요약기 | `src/claude_launcher/daemon/ctxsum.py` | 교환 생성, Jev 판정, 상한, 요약 호출, 시계, HTTP 라우트 |
| 원장 | `src/claude_launcher/daemon/ctxsum_store.py` | SQLite `daemon_dir()/ctxsum.sqlite` |
| 입력 | `src/claude_launcher/daemon/chat_stream.py` | chat 모드의 메시지 열(`assemble_records`). 이 기능은 읽기만 한다 |
| 구간 판정 | `src/claude_launcher/daemon/jev.py` | `system_one` Choice 1회, feature `ctxsum` |
| 요약 호출 | `src/claude_launcher/daemon/briefing.py` | `call_llm(..., feature="ctxsum")`. 데몬의 `llm:` 블록을 briefing과 공유한다 |
| 사용량 기록 | `src/claude_launcher/daemon/llm_usage.py` | 요약 호출은 feature `ctxsum`(purpose `segment`/`session`), Jev 호출은 feature `jev`(purpose `ctxsum`) |
| 설정 | `src/claude_launcher/store.py` `DAEMON_DEFAULTS` | `ctxsum*` 키와 `jev_model_ctxsum` |
| 사건 수집 | `src/claude_launcher/daemon/ctxsum_events.py` | thread·QA·plan 저장소와 cflow2 런 파일을 읽어 사건 행을 만든다. LLM·Jev 호출이 없다 |
| 트리 | `src/claude_launcher/daemon/ctxsum_tree.py` | 배치, 보기, 닿음, stack, 묶음 요약, 그 라우트. Jev 주제 판정은 feature `jev`(purpose `ctxsum_tree`), 묶음 요약은 feature `ctxsum`(purpose `bundle`) |
| 주의 사건 로그 | `src/claude_launcher/daemon/attention_log.py`, `web/static/attention.js` | SQLite `daemon_dir()/attention.sqlite`, 수집·합류·기간 API. 아래 「주의 사건 로그」 절 |
| 테스트 | `tests/test_ctxsum.py`, `tests/test_ctxsum_events.py`, `tests/test_ctxsum_tree.py` | Jev와 LLM 호출을 대체해서 실행한다 |

## 세 단위

1. **교환(exchange)**: 입력 하나(사용자의 메시지, claunch가 전달한 블록, 또는 연속한 여러 입력)와 그 입력에
   답한 에이전트 턴. 원장에는 축약본(digest)만 저장한다.
2. **구간(segment)**: 한 주제에 속하는 연속한 교환의 묶음. 닫힐 때 한 번 요약한다.
3. **세션 누적 요약**: 이전 누적 요약과 새 구간 요약을 입력으로 다시 쓴 요약. 구간이 닫힐 때마다 개정이 하나 늘어난다.

구간이 닫히면 LLM 호출은 2회다(구간 요약, 누적 요약). 턴 종료마다 Jev 호출은 최대 1회이고, 기본 설정에서는
사람이 연 교환에만 묻는다(「비용」 절).

## 흐름

1. 시계(`ContextSummaryClock`, 5초 주기)가 세션의 상태가 `busy`에서 `idle`로 바뀌고 5초 유지된 시점을
   턴 종료로 본다(`qa_nudge.py`와 같은 신호). 설정 `ctxsum`이 꺼져 있으면 시계는 아무 세션도 읽지 않는다.
2. 요약기가 원장의 커서(`cursors.next_seq`)부터 transcript 끝까지의 chat 메시지를 읽어 교환을 만든다.
   세션을 처음 읽을 때와 transcript 파일이 바뀐 직후에는 마지막 300개 record만 읽는다(`BACKFILL_RECORDS`).
3. 에이전트의 답이 없는 마지막 교환과, 턴이 끝나지 않은 세션의 마지막 교환은 원장에 넣지 않는다.
   커서는 그 교환의 시작 위치에 머문다.
4. 새 교환 가운데 마지막 교환에 대해 Jev에 Choice를 1회 묻는다. 그 앞의 교환(한 번에 여러 교환을 읽은 경우)은
   묻지 않고 열린 구간에 넣는다. `ctxsum_jev_openers`의 대상이 아닌 교환과 Jev 예산을 넘긴 뒤의 교환도
   묻지 않고 넣는다(「비용」 절).
5. 교환을 넣을 때마다 상한을 검사한다. 상한에 닿으면 구간을 닫는다.
6. 닫힌 구간 가운데 요약이 없는 것을 오래된 순서로 요약하고, 누적 요약에 반영한다. 한 호출이 실패하면
   거기서 멈춘다. 누적 요약은 구간을 건너뛰지 않는다.
7. 턴 사이에는 시계가 열린 구간의 idle 상한과 age 상한을 검사하고, 세션이 종료됐으면 열린 구간을 닫는다.

지원하지 않는 하네스(`chat_stream.strategy_for`가 `None`을 반환하는 하네스. 현재 Claude 외 전부)는
`cursors.skip_reason`에 `unsupported_harness:<id>`를 남기고 읽지 않는다. transcript를 찾지 못한 세션은
`no_transcript`를 남긴다. `ctxsum_scope`의 범위 밖 세션은 `out_of_scope:not_listed` 또는
`out_of_scope:no_user_exchange`를 남기고 읽지 않는다(「비용」 절).

## 교환을 만드는 규칙

- sidechain 메시지(하위 에이전트)는 제외한다.
- role이 `user` 또는 `system`인 메시지가 교환을 연다. 연속한 `user`/`system` 메시지는 한 교환의 여는 부분으로
  합친다. `opener`는 그 가운데 우선순위 `user` > `delivery` > `harness`로 정한다.
- 뒤따르는 `assistant` 메시지는 다음 `user`/`system` 메시지 전까지 그 교환에 속한다.
- harness 메시지 가운데 compaction summary는 digest에 넣지 않는다.
- 오프닝 태스크: 세션의 첫 전달은 프롬프트 팩과 브리핑 뒤에 태스크를 싣는다(실측 36,795자, 태스크는 끝의 631자).
  전달 본문의 앞뒤 600자에는 태스크의 앞부분이 없다. 그래서 세션 기록의 태스크(`SessionDef.task`)의 첫 줄
  앞 80자를 포함한 첫 전달은 본문 대신 `[opening task from <user|부모 세션>] <태스크, 6000자 상한>`으로 적는다.
  그 교환의 `family`는 `task`이고 `senders`에 `user` 또는 부모 세션이 들어간다. 부모가 없는 세션의 태스크는
  사용자가 준 것이므로 `opener`가 `user`가 된다. 이 교환은 digest 상한의 8분의 5를 여는 입력에 배정한다.
- 턴 도중 입력: Claude Code는 에이전트 턴 도중에 도착한 입력을 `user` 레코드로 쓰지 않고 `attachment`
  레코드(`attachment.type` = `queued_command`, 본문은 `prompt`)로 쓴다. `chat_stream`은 `user`·`assistant`
  레코드만 읽으므로, `ctxsum.read_messages`가 이 레코드를 `user` 레코드로 바꿔 넘긴다. 이 입력은 그 시점에서
  새 교환을 연다. `chat_stream`의 대화 화면은 이 변환을 쓰지 않는다.
  transcript 색인(`transcript_view.refresh_index`)도 `user`·`assistant` 레코드만 담으므로, 색인된 레코드
  사이의 바이트를 함께 읽는다. 이 레코드의 seq는 바로 뒤에 오는 색인 레코드의 seq다(뒤에 레코드가 없으면
  색인 길이). seq N에서 다시 읽으면 N번 레코드 앞의 턴 도중 입력을 한 번 읽는다.
- digest 구성: 여는 입력(`[user] ...`, 전달은 `[<family> from <senders>] <preview>`와 본문 앞 600자,
  pasted 블록은 줄 수와 앞 200자), 에이전트의 text 블록(마지막 블록은 길게 `[agent]`, 그 앞의 최대 4개는
  160자씩 `[agent, earlier]`), 도구는 이름별 호출 수 한 줄(`[tools] Bash×2`). thinking과 도구 입출력은 넣지 않는다.
- digest 상한은 `ctxsum_exchange_max_chars`다. 8분의 3을 여는 입력에, 나머지를 에이전트에 배정하고,
  넘는 텍스트는 앞 3분의 1과 뒤 3분의 2를 남긴다.

## 구간이 닫히는 조건

상한은 Jev 판정과 무관하게 항상 적용한다. Jev 키가 없거나 호출이 실패하면 상한만으로 닫는다.

| `closed_by` | 조건 | 설정 키(기본값) |
|---|---|---|
| `char_cap` | 구간의 digest 글자 수 합(noise 제외)이 값 이상 | `ctxsum_segment_max_chars` (20000) |
| `exchange_cap` | 구간의 교환 수가 값 이상 | `ctxsum_segment_max_exchanges` (12) |
| `age_cap` | 구간이 열린 뒤 경과한 초 | `ctxsum_segment_max_age` (7200) |
| `idle_cap` | 마지막 교환 뒤 경과한 초가 값 이상이고 구간의 글자 수가 최소값 이상 | `ctxsum_segment_idle` (300), `ctxsum_segment_idle_min_chars` (3000) |
| `jev` | Jev 판정 | `ctxsum_jev_min_confidence` (0.6), `ctxsum_jev_boundary` (`before`) |
| `manual` | 수동 갱신의 `close: true` | |
| `source_change` | transcript 파일이 바뀌었거나 줄었다 | |
| `session_end` | 세션이 종료됐다 | |

idle 상한의 기본값 300초는 프롬프트 캐시의 일반적인 만료 시간(5분)에 맞춘 값이다(사용자 요청, thread
th-b50a20). 마지막 교환 뒤 5분이 지나면 그 세션의 다음 턴은 캐시 없이 시작되므로, 그 시점을 구간의 끝으로
본다. 3000자 미만인 구간은 idle 상한으로 닫지 않는다. 짧은 구간마다 요약 호출이 2회씩 발생하는 것을 막기
위한 조건이다. 이 해석에 대한 사용자 확인은 진행 중이다.

위 상한 값은 측정 없이 정한 초안이다. `judgments`와 `segments`가 쌓이면 조정한다.

## Jev 판정

- 턴 종료마다 Choice 최대 1회. 질문 id는 `segment`, state는 `segment_so_far`(열린 구간의 교환별 digest 앞 400자,
  최근 것부터 상한까지)와 `latest_exchange`(최신 교환의 digest)이고 합계 상한은 `ctxsum_jev_max_chars`(8000)다.
- 선택지는 `ctxsum_jev_boundary`에 따라 다르다. 변화가 없는 선택지를 첫째에 둔다.

  | 설정 값 | 선택지 | 닫는 위치 |
  |---|---|---|
  | `before` (기본) | `continue`, `close`, `nothing` | `close` = 최신 교환이 다른 주제를 시작했다. 최신 교환 앞에서 닫고, 최신 교환은 새 구간의 첫 교환이 된다 |
  | `after` | `continue`, `close`, `nothing` | `close` = 최신 교환으로 주제가 마무리됐다. 최신 교환을 포함해 닫는다 |
  | `both` | `continue`, `close_before`, `close_after`, `nothing` | 위 두 경우를 모두 둔다 |

- `nothing`은 최신 교환을 `noise = 1`로 저장한다. noise 교환은 요약 입력과 `segments.chars`에서 빠진다.
- 응답의 confidence가 `ctxsum_jev_min_confidence` 미만이거나 선택지가 목록에 없으면 `continue`로 처리한다.
  열린 구간에 noise가 아닌 교환이 없으면 `close_before`는 `continue`로 처리한다.
- 모델은 `jev_model_ctxsum`, 빈 값이면 `jev_model`이다.
- 묻지 않는 경우: `ctxsum_jev_openers`의 대상이 아닌 교환(`judge = rule`, `reason = machine_opener`),
  Jev 예산 초과(`judge = fallback`, `reason = budget`), 키 없음(`reason = no_key`). 세 경우 모두 교환을
  `continue`로 열린 구간에 넣고, 구간은 상한으로만 닫힌다.
- 사용자가 확정한 것은 「Jev로 다음 요약을 만들지 결정한다」까지다. 선택지 구성과 경계 위치의 기본값
  (`before`)은 구현 초안이고 설정으로 바꿀 수 있다.

## 요약 형식 (format 2)

프롬프트는 한국어이고 출력은 JSON 객체 하나다. 규칙: 한국어로 쓴다, 입력에 없는 사실을 쓰지 않는다,
명령·경로·식별자·이슈 id는 원문 그대로 둔다.

구간 요약(`segment_summaries.fields`). 입력은 구간의 noise가 아닌 교환 digest 전부와 누적 요약의 `goal`이다.

```json
{"title": "40자 이내 한 줄",
 "summary": "3~5문장: 사용자가 요청한 것, 에이전트가 한 것, 결과",
 "decisions": ["사용자 또는 에이전트가 정한 것, 최대 5개"],
 "open": ["사용자의 답이나 확인을 기다리는 것, 최대 5개"],
 "relations": [{"from": "id", "rel": "decides|blocks|fixes|follows|caused-by",
                "to": "id", "quote": "원문 인용", "conf": 0.0}]}
```

`relations`는 format 2에서 더해졌다(claunch-5cijd.15). 같은 구간 요약 호출이 참조 그래프의 후보 관계를 함께
낸다 — 별도 호출은 없다. 구간 요약이 한 번 쓰일 때 한 번 읽히고 고치지 않는다. 이 세션 자신은 `"self"`로
적는다. 기록 규칙(rel 허용 목록, `conf` 0.6 하한, 양 끝 존재, 같은 끝의 code 간선 제외)을 통과한 후보만
`src=model` 간선이 되고, 나머지는 kind별 건수로만 남는다(`docs/reference-graph.md`). 누적 요약 호출에는 이 필드를 넘기지 않는다.

세션 누적 요약(`session_summaries.fields`). 입력은 이전 개정의 `fields`와 새 구간 요약의 `fields`다.

```json
{"goal": "세션의 목표 한 줄",
 "state": "현재 상태 한두 문장",
 "progress": ["경과, 시간순. 상한을 넘으면 오래된 항목을 합친다"],
 "open": ["사용자의 답이나 확인을 기다리는 것. 해결된 항목은 뺀다. 최대 5개"]}
```

`ctxsum_summary_length`가 길이를 정한다: `short`(구간 summary 200자, progress 5개), `default`(400자, 8개),
`long`(800자, 12개). `body` 열은 `fields`를 사람이 읽는 텍스트로 편 것이다.

응답에서 JSON을 읽지 못하거나 필수 필드(구간은 `summary`, 누적은 `goal` 또는 `state`)가 없으면 응답 원문을
`body`에 넣고 `ok = 0`, `error = 'unparsable'`인 행을 남긴다. 호출이 실패하면 `error`에 오류 문구를 넣는다.
다음 패스(다음 구간 닫힘 또는 수동 갱신)가 같은 구간을 다시 시도한다. `llm:` 블록이 설정되지 않았으면 행을
남기지 않고 구간은 요약 없이 닫힌 상태로 남는다.

## 원장 형식

- 파일: `paths.daemon_dir() / "ctxsum.sqlite"` (WAL, `sqlite_shared.SharedConnection` 하나).
- 버전: `PRAGMA user_version = 4`(`ctxsum_store.SCHEMA_VERSION`). 버전 1 파일은 열 때 `events`와
  `event_cursors` 테이블이, 버전 2 파일은 3단계의 여섯 테이블이, 버전 3 파일은 `spend` 테이블이 더해지고 4가 된다(기존 행은 그대로다). 더 높은 버전의 파일은 열지 않고
  `LedgerError`를 낸다. 열이나 테이블을 더하면 버전을 올린다.
- 시각: `*_at` 열과 `judgments.at`은 epoch 초(REAL)다. `ts_*` 열은 transcript record의 timestamp 문자열이다
  (없으면 빈 문자열).
- 행은 지우지 않는다. 세션이 kill·archive된 뒤에도 원장은 남는다. 예외는 `spend`다(7일이 지난 행은 다음 기록 때 지운다).
- JSON 열: `senders`, `tools`, `fields`, `usage`, `probabilities`, `data`, `waiting`, `members`.
- 원문은 원장에 복사하지 않는다. 원문은 `(source, seq_start..seq_end)`로 transcript에서 읽는다.

### 위치 좌표

대화의 한 위치는 `(session, source, seq)`다. `source`는 transcript 파일 경로, `seq`는 chat 메시지의
`seq`/`last_seq`(`transcript_view.refresh_index`가 만든 색인의 순번)다. `source`가 바뀌거나 파일이 줄면
같은 세션의 `seq`가 0부터 다시 시작한다. 모든 범위 열은 `source`와 함께 읽는다.

### 테이블

`cursors`: 세션마다 1행.

| 열 | 내용 |
|---|---|
| `session` | 세션 이름(PK) |
| `harness` | 마지막으로 읽은 하네스 id |
| `source` | 마지막으로 읽은 transcript 경로. 읽은 적이 없으면 빈 문자열 |
| `next_seq` | 아직 교환으로 저장하지 않은 첫 record의 seq |
| `open_segment` | 열린 구간의 `segments.id`, 없으면 NULL |
| `skip_reason` | `unsupported_harness:<id>`, `no_transcript`, `out_of_scope:not_listed`, `out_of_scope:no_user_exchange`, 또는 빈 문자열 |
| `updated_at` | 마지막 패스 시각 |

`exchanges`: 교환마다 1행. `UNIQUE (session, source, seq_start)`.

| 열 | 내용 |
|---|---|
| `seq_start`, `seq_end` | 여는 메시지의 seq, 마지막 메시지의 last_seq |
| `ts_start`, `ts_end` | 첫 메시지와 마지막 메시지의 timestamp |
| `opener` | `user`, `delivery`, `harness`, `none`(여는 입력 없이 에이전트 메시지로 시작) |
| `family` | 전달 블록의 family: `mesh`, `thread`, `plan`, `qa`, `cflow`, `notice`. 전달이 없으면 빈 문자열 |
| `senders` | JSON 배열. 전달 블록의 보낸 쪽 |
| `user_chars`, `agent_chars` | 축약 전 글자 수. `user_chars`는 여는 줄의 표지(`[user] ` 등)를 포함한다 |
| `tools` | JSON `{도구 이름: 호출 수}` |
| `digest` | 판정과 요약의 입력으로 쓴 축약 텍스트 |
| `noise` | 1이면 Jev가 `nothing`으로 판정한 교환 |
| `segment_id` | 속한 구간 |

`segments`: 구간마다 1행. `UNIQUE (session, ordinal)`.

| 열 | 내용 |
|---|---|
| `ordinal` | 세션 안에서 1부터 |
| `source`, `seq_start`, `seq_end`, `ts_start`, `ts_end` | 구간의 범위. 열려 있는 동안 교환이 붙을 때마다 끝이 갱신된다 |
| `exchange_count` | 교환 수(noise 포함) |
| `chars` | noise가 아닌 교환의 digest 글자 수 합 |
| `status` | `open`, `closed`, `empty`(noise가 아닌 교환이 없어 요약 없이 닫힘) |
| `closed_by` | 위 「구간이 닫히는 조건」 표의 값 |
| `opened_at`, `touched_at`, `closed_at` | 열린 시각, 마지막 교환이 붙은 시각, 닫힌 시각 |

`segment_summaries`: 요약 시도마다 1행. 구간의 요약은 그 `segment_id`의 `ok = 1`인 최신 행이다.

| 열 | 내용 |
|---|---|
| `format` | 요약 형식 버전(`ctxsum.FORMAT`) |
| `title`, `body`, `fields` | 제목, 사람이 읽는 본문, 형식의 필드(JSON) |
| `provider`, `model` | `llm:` 블록의 값 |
| `usage` | JSON `{completion_tokens, finish_reason}`. 입력 토큰 수는 `llm_usage` 원장에 있다 |
| `ok`, `error` | 성공 여부와 실패 문구 |

`session_summaries`: 누적 요약 시도마다 1행. `UNIQUE (session, revision)`. 세션의 현재 누적 요약은
`ok = 1`인 최대 `revision`이다. 실패한 시도도 `revision`을 하나 쓴다.

| 열 | 내용 |
|---|---|
| `revision` | 세션 안에서 1부터 |
| `through_segment` | 이 개정이 반영한 마지막 `segments.id` |
| 나머지 | `segment_summaries`와 같다(`title` 없음) |

`judgments`: 구간 판정마다 1행.

| 열 | 내용 |
|---|---|
| `segment_id`, `exchange_id` | 판정 대상 구간과 교환. 상한 판정은 `exchange_id`가 NULL이다 |
| `judge` | `jev`, `fallback`(Jev 키 없음, 호출 실패, 예산 초과), `rule`(`ctxsum_jev_openers`의 대상이 아닌 교환), `cap`(상한이 닫음) |
| `action` | 적용한 것: `continue`, `close_before`, `close_after`, `nothing` |
| `choice`, `confidence`, `probabilities` | Jev 응답(임계값 적용 전) |
| `model`, `usage` | Jev 응답의 모델과 usage |
| `chars` | Jev state에 넣은 글자 수 |
| `reason` | `no_key`, `jev_error: <문구>`, 상한 이름, 또는 빈 문자열 |

`events`: 사건마다 1행. `UNIQUE (session, kind, key)`. 열의 뜻은 아래 「사건 인용」 절에 있다.

`event_cursors`: `(session, source)`마다 1행. `source`는 `thread`(마지막으로 읽은 thread 메시지 seq) 또는
`plan`(처리한 봉인 회차 수)이고 `position`은 문자열이다.

### 읽는 쪽 규칙

- 3단계: 사용자 발화만 세려면 `events.author = 'user'`인 행과 `answered_by = 'user'`인 행을 읽는다.
  미응답 질문은 `needs_answer = 1`이고 `status`가 `open` 또는 `stale`인 행이다.
- 3단계: `session_summaries`의 최신 개정과 `segments.touched_at`(최근 활동)을 읽는다.

## 사건 인용 (2단계)

사건의 정본은 각 저장소의 기록이다. transcript에 전달된 블록은 다시 파싱하지 않는다. 수집은 요약기의
매 패스(턴 종료, 시계의 sweep, 수동 refresh)에서 교환을 읽은 직후, 요약 호출 전에 실행된다. 수집은
LLM과 Jev를 호출하지 않는다. 한 저장소를 읽지 못하면 그 종류만 건너뛰고 결과의 `errors`에 문구를 남긴다.

### 종류, 출처, 키

같은 사건은 `(session, kind, key)` 한 행이다. 다시 읽은 사건은 같은 행을 갱신하고 새 행을 만들지 않는다.

| `kind` | 출처 | `key` | `ref`(사람이 인용하는 id) |
|---|---|---|---|
| `thread` | `ThreadStore.scan(세션)`의 메시지 가운데 `kind`가 `message`인 것. `system`·`dispatch` 글은 제외 | 메시지 id `m-…`. id가 없는 행은 `seq:<n>` | 같은 값 |
| `thread_ask` | 같은 메시지 가운데 `kind = ask`이고 `data.gate`가 없는 것 | 메시지 id `m-…` | 같은 값 |
| `qa` | `QaStore.list(세션)`의 질문 | 질문 id `qa-…` | 같은 값 |
| `plan` | `PlanStore`의 현재 회차와 봉인된 회차의 `decision` 노드 | `<run>/<round>/<노드 id>` | 노드 id |
| `gate` | `sdef.cwd`의 cflow2 런 슬롯 가운데 이 세션의 것(`<세션>@…`): `state.json`의 `asks`와 `journal.jsonl`의 choice | ask는 `ask2-…`, choice는 `<run id>:<instance>` | ask id 또는 instance |

- plan 노드 id는 회차마다 다시 쓰일 수 있으므로 키에 회차 키(`plan.store.round_key`)를 넣는다.
- thread에 올린 런 게이트(`data.gate`가 있는 ask 글)는 `gate` 사건 하나로만 기록한다. 그 행의
  `data.thread`, `data.thread_message`가 thread 쪽 위치다. 런의 ask와 thread 글이 같은 키를 가지므로
  두 출처에서 읽어도 한 행이다.
- `gate.target = "choice"`인 ask(사람이 고르는 choice를 부모에게 전달한 것)는 그 choice의 키로 합친다.
- choice는 사람이 관여한 것만 기록한다: `chooser`가 `agent`가 아니거나, 고른 쪽(`by`)이 `agent`가 아닌 것.
  에이전트가 스스로 고른 choice와 반복 한도 연장(`selected`에 `kind`가 있는 줄)은 기록하지 않는다.
  `by`가 `window`인 선택은 에이전트가 보류해 둔 선택을 데몬이 간격이 지난 뒤 확정한 것이므로 에이전트의 선택이다.
- 사람이 고르는 choice를 아무도 고르지 않은 채 런이 떠나면(`left`, 예: 병렬 갈래가 먼저 끝남) 그 행은
  `status = closed`가 되고 `data.left`, `data.why`에 journal의 값이 남는다.
- plan은 `decision` 노드만 기록한다. step의 상태 변화는 사건이 아니다. 선택되지 않은 갈래 아래에 있어
  물을 일이 없는 결정은 답이 생기기 전까지 기록하지 않는다.

### 행의 내용

| 열 | 내용 |
|---|---|
| `author`, `author_name` | 사건을 쓴 쪽: `user`, `agent`(이 세션), `session`(다른 세션. 이름은 `author_name`) |
| `ts`, `ts_text` | 사건 시각(epoch 초)과 저장소의 원래 문자열. 처음 기록한 값을 유지한다 |
| `title` | thread 제목, 게이트 label 등 |
| `quote` | 한 줄 인용. `author = user`는 원문을 한 줄로 이어 300자까지, 그 밖은 첫 줄 120자까지. 넘으면 `…`로 끝난다. 첫 줄이 콜론으로 끝나는 20자 이하의 표지(`문제:`)면 다음 줄을 이어 붙인다 |
| `needs_answer` | 1이면 답을 받는 사건(thread_ask, qa, plan, gate) |
| `status` | `open`, `answered`, `stale`(답한 뒤 질문이 바뀐 QA), `closed`(봉인된 회차의 미응답 결정, 삭제된 출처, 답 없이 떠난 choice, 끝났거나 슬롯을 떠난 런의 게이트), `withdrawn`(철회된 thread_ask). 답을 받지 않는 사건은 빈 문자열 |
| `answer` | 답의 한 줄(선택과 글을 ` — `로 잇는다, 300자까지) |
| `answered_by`, `answered_by_name`, `answered_at` | 답한 쪽의 분류(위 `author`와 같은 세 값), 다른 세션이면 그 이름, 답한 시각 |
| `segment_id` | 붙은 구간. 아직 붙지 않았으면 NULL |
| `container` | thread id, plan 회차 키, `<run id>@<scope>` |
| `data` | JSON. 선택지(`options`/`choices`), thread 위치, 게이트의 `asked` 등 |

- 답한 쪽의 분류: thread_ask·QA의 답은 `user`. plan 결정은 `result.by`(`user` 또는 `agent`. 세션이 둔 기본값은
  `agent`). 게이트는 `answer.by`가 `user`면 `user`, `parent`면 `session`(이름은 런의 `driver_parent`),
  `agent`·`unanswered`·이 세션 이름이면 `agent`, 그 밖의 handle이면 `session`(이름은 ask의 `asked`에서 찾는다).
- plan 결정에는 만든 시각이 없다. `ts`는 처음 읽은 때의 답 시각 또는 plan의 마지막 기록 시각이다.
- choice의 질문 문구는 journal에 없다. thread에 올린 게이트의 스냅샷이나 ask 기록에 문구가 있으면 그것을
  쓰고, 사람의 choice가 열려 있는 동안에는 런 상태에서 읽는다. 어느 것도 없으면 label이 인용이 된다.

### 답과 미응답

답이 오면 같은 행의 `status`, `answer`, `answered_*`만 바뀐다. `ts`, `segment_id`, `created_at`은 바뀌지 않는다.
열려 있는 thread_ask와 thread 게이트 행은 매 패스에 `ThreadStore.entry`로 다시 읽고, QA·plan·런은 매 패스에
전체를 다시 읽는다. 출처에서 지워진 질문은 `status = closed`, `data.gone = true`가 된다.
닫힌 구간에 붙은 사건에 답이 늦게 와도 그 구간과 누적 요약은 다시 요약하지 않는다.

### 구간에 붙이는 규칙

- 사건은 시각으로 붙인다: ordinal 순서로 끝 시각이 사건 시각 이상인 첫 구간. 구간 안의 사건은 그 구간에,
  두 구간 사이의 사건은 뒤 구간에 붙는다(그 사건이 일으킨 턴이 뒤 구간에 있다).
- 구간의 범위는 `ts_start..ts_end`이고, transcript 시각이 없으면 `opened_at..touched_at`이다.
- 마지막 구간의 끝보다 늦은 사건은 `segment_id`가 NULL로 남고, 구간이 늘어나거나 새 구간이 생긴 패스에서
  붙는다. 세션이 종료된 sweep에서는 남은 사건을 마지막 구간에 붙인다.
- 한 번 붙은 구간은 바뀌지 않는다.

### 요약 프롬프트

구간 요약 프롬프트에 `## 사건` 절이 더해진다. 줄의 형식은
`- <ref> [<kind>, <쓴 쪽>] <quote> → 답(<답한 쪽>): <answer>` 또는 `→ 미응답`이고, 구간당 최신 30건까지다.
프롬프트는 요약이 사건을 언급할 때 id를 원문 그대로 쓰도록 지시한다. 사건이 없는 구간의 프롬프트는
1단계와 같다. 누적 요약 프롬프트에는 사건 절이 없다.

### 제약

- 세션에 턴이 없는 동안 온 답은 다음 패스(턴 종료, sweep, 수동 refresh)에서 반영된다.
- 게이트는 `sdef.cwd`에 남아 있는 런 슬롯만 읽는다. 아카이브된 런과 `journal.jsonl`의 마지막 600줄보다
  앞선 choice는 읽지 않는다.
- 답할 수 없게 된 게이트 행은 `closed`로 바뀌어 `unanswered`에서 빠진다. 규칙은 둘이다.
  - 런의 `status`가 `done`·`aborted`·`failed`이면 그 런의 열린 ask·choice 행은 `closed`가 되고
    `data.run_status`에 그 값이 남는다.
  - 원장의 미응답 게이트 행 가운데 `data.run`이 이번 패스가 읽은 어느 슬롯의 `run_id`와도 다른 행(슬롯이
    아카이브됨, 새 런이 슬롯을 차지함)은 `closed`, `data.gone = true`가 된다.
  - 두 번째 규칙은 모든 슬롯을 읽은 패스에만 적용한다. 슬롯 하나라도 읽기에 실패한 패스에서는 행을 닫지 않는다.
  - 자식 런의 게이트를 thread에서 읽은 행(`data.child`)은 이 규칙의 대상이 아니다. 그 행은 thread 재읽기가
    갱신한다.
  - `run_id`가 같은 실행 중인 런에서 600줄 밖으로 밀려난 열린 choice 행은 닫지 않는다. 그 행은 런이 끝나거나
    슬롯을 떠날 때 닫힌다.
- thread의 첫 읽기는 최신 500개 메시지다. 이 세션이 다른 세션의 thread에 손님으로 쓴 글은 읽지 않는다.
- 기능을 켜기 전의 사건도 저장소에 남아 있으면 첫 패스에서 기록되고, 시각에 맞는 구간이 없으면 첫 구간에 붙는다.

## 트리, 닿음, stack (3단계)

claunch-5cijd.3. 세션들을 트리로 묶고, 사용자의 닿음을 기록해 형제 순서와 stack을 만든다. 코드는
`daemon/ctxsum_tree.py`이고 transcript를 읽지 않는다. 입력은 1·2단계 원장, 세션 기록(issue, spawn 부모,
`last_visited_at`, `last_input_at`, `viewers()`), 그리고 라벨용 보드 제목이다. 화면은 claunch-5cijd.5(「화면」 절)이고
아래 라우트의 응답 형식이 그 계약이다.

### 노드

| 노드 id | 종류 | 내용 |
|---|---|---|
| `s:<세션>` | 세션 | 세션 하나 |
| `g:session:<세션>` | 묶음 | 그 세션과 그 아래에 배치된 노드. 세션 자신은 `anchor: true`인 자식이다 |
| `g:issue:<이슈 id>` | 묶음 | 그 이슈의 자식 이슈를 가진 세션들 |
| `g:topic:<n>` | 묶음 | Jev 주제 판정이 만든 저장 묶음 |
| `g:user:<n>` | 묶음 | 사용자가 만든 저장 묶음 |
| `g:noissue` | 묶음 | 이슈 보기에서 이슈가 없는 세션들 |

### 보기

| 보기 | 계산 시점 | 부모를 정하는 기준 |
|---|---|---|
| `unified` | 배치는 원장에 저장하고 고정한다. 읽을 때 조립한다 | 아래 배치 규칙 |
| `spawn` | 요청 시 | 세션 기록의 spawn 부모(`parent`, 없으면 `orphan_of`) |
| `issue` | 요청 시 | 세션의 이슈 id와 그 점 표기 부모(`plan.joint.issue_parent`). 이슈가 없으면 `g:noissue` |

### 통합 트리의 배치 규칙

세션마다 한 번, 먼저 해당하는 규칙으로 `tree_nodes`에 한 행을 쓴다. 쓴 뒤에는 세션 기록이 바뀌어도 다시 계산하지 않는다.

| 순서 | `rule` | 조건 | 부모 |
|---|---|---|---|
| 1 | `issue` | 세션의 이슈에 점 표기 부모 이슈가 있다 | `g:issue:<부모 이슈>` |
| 2 | `spawn` | spawn 부모가 있다 | `g:session:<부모 세션>` |
| 3 | `topic` | 위 둘에 해당하지 않는다 | Jev 판정으로 고른 `g:topic:<n>`·`g:user:<n>`, 없으면 새 `g:topic:<n>` |
| - | `user` | 사용자가 이동 API로 옮겼다 | 지정한 부모. 규칙이 정했던 값은 `auto_parent`·`auto_rule`에 남는다 |

- 읽을 때의 규칙: 이슈 I를 가진 세션 H가 트리에 있으면 `g:issue:I`는 `g:session:H`로 그린다(가장 먼저 배치된
  세션, 미배치 세션은 그 뒤). 그래서 부모 세션과 그 이슈의 자식 이슈를 가진 세션들이 한 가지에 놓인다.
- `g:session:X`는 X 아래에 배치된 노드가 있을 때만 존재하고, X가 배치된 자리에 선다.
- `g:issue:I`의 부모는 사용자가 옮긴 값(`tree_groups.parent`), 없으면 `g:issue:<I의 부모 이슈>`, 없으면 최상위다.
- 저장된 배치가 순환을 만들면 순환 안에서 id가 가장 작은 노드를 최상위로 올리고 `cycle_cut: true`를 붙인다.
- 주제 판정: 세션 설명(`task` 앞 600자, 누적 요약의 `goal`·`state`, 이슈)과 후보 묶음 하나(`label`, 묶음 요약,
  구성원의 `goal`)를 주고 `mine`/`not_mine` Choice를 묻는다(`megathread_route.scores`와 같은 logit 계산). 후보는 최근에
  닿은 저장 묶음 `ctxsum_tree_topic_candidates`(12)개다. logit이 가장 높은 후보가 `ln(ctxsum_tree_topic_ratio)`(9배)
  이상이면 그 묶음에 넣고, 아니면 새 `g:topic:<n>`을 만든다(라벨: 요약 `goal`, 없으면 `task` 첫 줄, 없으면 세션 이름).
  점수는 `tree_nodes.data`(`scores`, `threshold`, `how`)에 남는다.
- 주제 판정을 하지 않는 경우: 요약도 `task`도 없는 세션, 종료된 세션. Jev 키가 없거나 호출이 실패하면 배치를 쓰지
  않고 `tree_state`의 `topic_try:<세션>`에 이유를 남긴 뒤 600초 뒤에 다시 시도한다. 미배치 세션은 `via: "pending"`으로
  최상위에 보인다. Jev 예산을 넘긴 동안에는 후보가 있는 세션의 판정을 시작하지 않는다(`topic_try`도 쓰지 않는다).
  그 패스의 결과에 `budget: "exceeded"`가 실리고, 예산이 회복된 뒤의 패스가 판정한다. 후보가 없는 세션은 호출이
  없으므로 예산과 무관하게 배치된다.
- 호출 수: 세션 하나에 후보 수만큼(최대 12회, 후보가 없으면 0회), 패스 하나에 세션 2개까지. 사용량 기록은
  feature `jev`, purpose `ctxsum_tree`다.

### 읽을 때의 정리

- flattening: 자식이 하나인 묶음은 그 자식으로 대체한다. 자식의 `merged`에 대체된 묶음(`id`, `group_kind`,
  `label`, `anchor`, `issue`)이 바깥쪽부터 실린다. `flatten=0`이면 하지 않는다.
- 가지치기: 자식이 있는 가지 가운데 아래 네 조건을 모두 만족하는 가지는 `pruned: true`와 빈 `children`으로 한 줄만
  남는다(claunch-5cijd.7).
  1. 마지막 활동 시각(닿음, 세션 기록의 `last_input_at`·`last_visited_at`, 세션 생성 시각 중 최댓값)이
     `ctxsum_tree_prune_after`(43200초) 이상 지났다. 셋 다 없는 가지는 접지 않는다. 빈 원장은 가지가 오래됐다는
     근거가 되지 않는다.
  2. 미응답 질문이 0건이다.
  3. stack에 든 세션도 현재 focus 세션도 없다.
  4. 작업 중(`busy`)인 세션이 없다.

  `prune=0`이거나 설정 값이 0이면 하지 않는다.
- 조용한 가지 제외: 아래 네 조건을 모두 만족하는 가지는 기본 응답에 싣지 않고 수만 싣는다. 세 보기에 같게 적용한다.
  1. 그 가지의 모든 세션이 종료됐다(`status`가 `exited` 또는 `gone`. 노드의 `ended: true`).
  2. `ctxsum_tree_prune_after` 안의 닿음이 없다(설정 값이 0이면 닿음이 한 번이라도 있는 가지는 남는다).
  3. 미응답 질문이 0건이다.
  4. stack에 든 세션도 현재 focus 세션도 없다.

  최상위에서 제외한 가지 수와 그 안의 세션 수는 `counts.quiet_roots`, `counts.quiet_sessions`(모든 깊이의 합)에 싣는다.
  묶음 안에서 제외한 자식은 그 묶음의 `quiet: {"nodes": <제외한 직계 자식 수>, "sessions": <그 안의 세션 수>}`에 싣는다.
  `quiet=1`이면 제외하지 않는다.
- 적용 순서는 flattening, 조용한 가지 제외, 가지치기다. 제외 뒤 자식이 하나 남은 묶음은 다시 flatten하지 않는다
  (그 묶음의 `quiet` 수를 유지한다).
- 셋 다 읽을 때 판정하며 원장은 바꾸지 않는다. 제외된 가지의 배치·닿음·요약 행은 그대로 남는다.

### 닿음

사용자 기원만 기록한다(`touches`, `(session, kind, ref)`당 한 행).

| `kind` | 출처 | `ref` | `at` | `focus` |
|---|---|---|---|---|
| `input` | 교환 중 `opener = 'user'`, 또는 `family = 'task'`이고 `senders`에 `user`가 있는 것 | `x:<교환 id>` | `ts_start` | 1 |
| `input` | 세션 기록의 `last_input_at`(터미널에 사람이 친 입력) | `t:<값>` | 그 시각 | 1 |
| `thread` | `events.author = 'user'`인 thread 글 | 사건 `key` | `ts` | 1 |
| `answer` | `events.answered_by = 'user'`인 답(thread_ask의 사용자 철회 포함) | `<kind>:<key>` | `answered_at` | 1 |
| `visit` | 세션 기록의 `last_visited_at` | 그 값 | 그 시각 | 읽은 시점에 뷰어가 있으면 1, 없으면 0 |
| `open`, `panel` | 화면이 보내는 닿음 API | `api:<at>` | 본문의 `at` 또는 수신 시각 | 1 |

- 제외: 자동 선택된 plan decision(`answered_by`가 `agent`), 다른 세션이 답한 gate(`answered_by`가 `session`),
  기계 전달로 열린 교환.
- `focus = 0`인 닿음은 형제 순서에만 쓰고 stack을 움직이지 않는다. 뷰어 소켓이 닫힐 때의 `last_visited_at`이 여기에 해당한다.
- 전파와 순서: 묶음의 `touched_at`은 자손 세션의 닿음 중 최댓값이고 읽을 때 계산한다. 형제 순서는 마지막 사용
  순이다(claunch-5cijd.10 R3, 사용자 요청 「사용한 순서로 최상단에 배열」). 모든 층에서 `recent_at`이 있는 노드가 먼저
  `recent_at` 내림차순으로 놓이고, `recent_at`은 마지막 닿음, 닿음이 없으면 세션 기록의 `last_input_at`·
  `last_visited_at` 중 늦은 값이다(묶음은 자손의 최댓값이라, 하위 세션을 쓰면 그 상위 묶음 행이 위로 온다).
  `recent_at`이 없는 노드(닿은 적 없는 노드)는 그 뒤에 생성 시각(`created_at`, 묶음은 자손의 최댓값) 내림차순으로
  놓인다. 둘 다 없는 노드는 맨 뒤에 id 오름차순으로 놓이고, id 안의 숫자는 숫자로 비교한다(`s2` < `s10`).
  claunch-5cijd.7의 `sort_at`(생성 시각도 사용으로 치던 정렬 시각)은 없앴다.

### stack

**화면이 쓰지 않는다(claunch-5cijd.10 R3).** 사용자가 별도 stack 영역 대신 트리 전체를 사용한 순서로 늘어놓기로
정했다(th-dc1fb9 m-b550feb3). 원장 기록과 패스의 정리(`advance_stack`)는 남기고, API 응답에서는 뺐다: 트리 응답의
`focus`·`stack`, 노드의 `in_stack`·`focus`, 닿음 응답의 stack 필드가 없고 `GET /api/ctxsum/stack`·
`POST /api/ctxsum/stack/remove`는 라우트가 없다(`stack_view`·`stack_remove` 메서드는 남아 있고 부르는 곳이 없다).
남긴 이유: 원장 테이블과 정리 규칙을 지우면 원장 버전과 마이그레이션을 바꿔야 하고, 화면에서 빼는 이번 요청에는 그
비용이 필요 없다. stack에 든 세션과 focus 세션은 지금도 조용한 가지 제외에서 빠진다(아래 「읽을 때의 정리」 3·4, 노드의
`attention`). 아래는 그 기록의 규칙이다.

닿음(`focus = 1`)을 시각순으로 읽어 현재 focus 세션(`tree_state`의 `focus`: `{session, at}`)을 옮긴다. focus가 A에서
B로 옮겨 가면 A를 stack에 넣는다(`stack_entries`).

| 필드 | 내용 |
|---|---|
| `session` | 떠난 세션 |
| `stopped_at` | 그 세션에 마지막으로 닿은 시각 |
| `left_for` | 옮겨 간 세션. 늦게 기록된 닿음으로 넣은 항목은 `""`(아래) |
| `gist`, `gist_source` | 최근 구간 요약의 `title`(`segment`), 없으면 마지막 교환 digest의 첫 줄(`exchange`) |
| `waiting` | 넣을 때의 미응답 사건 목록(`kind`, `key`, `ref`, `quote`, `ts`) |
| `removed_at`, `removed_by` | 빠진 시각과 사유 |

| `removed_by` | 조건 |
|---|---|
| `returned` | 그 세션에 다시 닿았다 |
| `session_end` | 세션이 종료됐거나 매니저에 없다 |
| `resolved` | 넣을 때 `waiting`이 있었고 그 사건이 모두 미응답 상태를 벗어났다 |
| `cap` | 항목 수가 `ctxsum_stack_max`(12)를 넘어 `stopped_at`이 가장 오래된 항목이 빠졌다 |
| `manual` | 제거 API |

- 넣지 않는 경우: 종료된 세션, `stopped_at`이 `ctxsum_tree_prune_after`보다 오래된 경우.
- 원장의 첫 stack 정리(`tree_state`에 `stack_since`가 없을 때)는 그 시각을 `stack_since`로 기록한다. 시각이
  `stack_since`보다 이른 닿음은 과거 기록이다: 가장 늦은 것으로 focus만 정하고 stack에는 넣지 않는다. 첫 패스가 읽는
  과거 기록(교환, 사건, 세션 기록의 방문·입력 시각)과 그 뒤 패스에 늦게 기록되는 과거 교환이 여기에 해당한다
  (claunch-5cijd.9 R1). `stack_since`가 없던 기존 원장은 이 규칙이 들어간 뒤 첫 정리 시각을 기록하고, 이미 있는
  항목은 그대로 둔다.
- 늦게 기록된 닿음(교환은 턴 종료 뒤에 읽힌다)은 focus를 되돌리지 않는다. 그 세션이 stack에 있으면 `stopped_at`만
  갱신하고, 없고 그 세션의 이전 항목보다 새로우면 넣는다. 이 경우 그 뒤에 옮겨 간 세션을 정하지 않으므로
  `left_for`는 `""`이다. 빈 `left_for`가 생기는 경로는 이것 하나다(`test_an_empty_left_for_comes_from_a_touch_filed_late`).
  claunch-5cijd.9가 본 라이브 항목(id 2~8 중 4개)은 첫 패스 뒤 패스들이 과거 교환을 이 경로로 넣은 것이고,
  `stack_since` 규칙 뒤에는 과거 기록이 이 경로에 들어오지 않는다.
- 시간이 지났다는 이유로 빠지는 항목은 없다. 대기 중인 것(`waiting[].open`)이 없고 `stopped_at`이
  `STACK_STALE_AFTER`(`ctxsum_tree.py`, 7200초 = 2시간)보다 오래된 항목은 `stack_view`에서 `stale: true`로 표시되고
  다른 항목 뒤에 놓인다. 원장 행은 바뀌지 않는다(claunch-5cijd.9 R2. 화면의 「더 보기」는 claunch-5cijd.10에서 없앴다).
- 행은 지우지 않는다. 빠진 항목은 `removed_at`이 채워진 채 남는다.

### 묶음 요약

자식들의 요약에서 공통 부분을 `llm:` 백엔드로 쓴다(`call_llm(..., purpose="bundle", feature="ctxsum")`, 묶음 하나에 1회).

- 입력: 요약이 있는 자식(닿음순 앞 12개). 세션은 누적 요약의 `goal`·`state`·`open`, 묶음은 그 묶음 요약의
  `title`·`common`. 요약이 있는 자식이 2개 미만이면 쓰지 않는다.
- 형식(format 1) `fields`: `title`(주제 한 줄), `common`(공유하는 목표와 맥락), `differences`(자식마다 다른 점, 최대 6줄).
- `members`: 쓸 때의 자식 서명 `[[자식 노드 id, 개정]]`(세션은 누적 요약 `revision`, 묶음은 묶음 요약 행 id, 없으면 0).
  현재 서명과 다르면 응답의 `summary.stale`이 `true`다.
- `unified`: 패스가 `stale`이거나 없는 묶음을 깊은 묶음부터 쓴다. 같은 묶음은 `ctxsum_tree_bundle_min_interval`(600초)에
  1회 이하(실패한 시도 포함), 패스 하나에 3회까지다.
- `spawn`, `issue`: 요청 API로만 쓴다.
- 실패(백엔드 오류, 파싱 불가)는 `ok = 0` 행으로 남는다.
- 24시간 예산을 넘긴 동안에는 쓰지 않는다. 시도 행을 남기지 않으므로 간격 제한에 걸리지 않고, 예산이 회복된 뒤의
  패스가 쓴다. 요청 API는 그동안 429(`budget_exceeded`)로 답한다.

### 원장 테이블 (버전 3, `spend`는 버전 4, 캐시 열은 버전 5)

| 테이블 | 열 |
|---|---|
| `tree_nodes` | `session` PK, `parent`(노드 id, 빈 문자열은 최상위), `rule`, `issue`, `spawn_parent`, `auto_parent`, `auto_rule`, `data` JSON, `placed_at`, `moved_at` |
| `tree_groups` | `id` PK, `kind`(`topic`·`user`·`issue`), `label`, `parent`(NULL: 옮긴 적 없음), `created_by`(`jev`·`user`), `seed`, `created_at`, `updated_at` |
| `touches` | `id`, `session`, `kind`, `ref`, `at`, `focus`, `created_at`, UNIQUE `(session, kind, ref)` |
| `stack_entries` | `id`, `session`, `stopped_at`, `left_for`, `gist`, `gist_source`, `waiting` JSON, `pushed_at`, `removed_at`, `removed_by` |
| `bundle_summaries` | `id`, `view`, `node`, `members` JSON, `format`, `title`, `body`, `fields` JSON, `provider`, `model`, `usage` JSON, `ok`, `error`, `created_at` |
| `tree_state` | `key` PK, `value` JSON, `updated_at`. 키: `focus`, `touch_cursor`, `stack_cursor`, `stack_since`(첫 stack 정리 시각), `topic_try:<세션>`, `summary_deferred:<세션>`(예산 초과로 요약이 보류된 세션), `scope_scan:<세션>`(`user_origin` 범위 판정이 읽은 위치), `enabled_at`(기능을 켠 시각, 「첫 읽기 범위」) |
| `spend` | `id`, `at`, `kind`(`jev_segment`·`jev_topic`·`segment`·`session`·`bundle`), `session`, `tokens`, `estimated`(1: usage 보고가 없어 글자 수로 추정), `prompt_tokens`·`cached_tokens`(버전 5, 「요청 구성과 프롬프트 캐시」. NULL: 보고 없음) |

### 패스

시계(`ContextSummaryClock`)가 15초마다 한 번, 한 번에 하나씩 실행한다:
규칙 배치 → 주제 판정 → 닿음 기록 → stack 정리 → 통합 트리의 묶음 요약. 닿음 API는 stack 정리를 즉시 실행한다.

설정 `ctxsum`은 데몬 밖 호출만 제어한다(claunch-5cijd.7). 꺼져 있어도 규칙 배치(이슈·spawn), 닿음 기록, stack 정리는
매 패스 실행한다. 주제 판정(Jev)과 묶음 요약(`llm:`)은 켜져 있을 때만 실행하고, 꺼져 있는 패스의 결과는
`topics: null`이다. 구간 요약·누적 요약도 켜져 있을 때만 실행한다. `POST /api/ctxsum/tree/refresh`도 같은 규칙을 따른다. 꺼져 있으면
본문과 무관하게 Jev·LLM을 호출하지 않는다. `tests/test_ctxsum_tree.py`의
`test_the_pass_without_llm_places_touches_and_stacks_and_calls_nothing`과
`test_the_clock_runs_the_tree_pass_with_the_setting_off_and_no_llm`이 꺼진 상태의 Jev·LLM 호출 0회를 잰다.

닿음 기록은 세션마다 직전 패스에서 읽은 기록 값(`last_input_at`·`last_visited_at`)을 기억하고, 바뀐 세션만 한
트랜잭션으로 기록한다(`Ledger.add_touches`).

측정(2026-11-16, 설정 꺼짐, 격리 홈, 실제 세션 기록 4,445건 사본과 살아 있는 세션 8개, 빈 원장): 첫 패스 6.262초
(배치 3,251건과 닿음 2,124건을 처음 기록한다. 원장당 한 번), 두 번째 패스 0.225초, 세 번째 패스 0.034초. Jev·LLM 호출은
0회였다. 같은 원장에서 통합 보기 `view` 0.162초, 응답 84,759바이트다.

세션 기록은 이벤트 루프 스레드에서 한 번 읽어 값만 담은 스냅샷(`Tree.infos()`)으로 만들고, 원장 작업은 그 스냅샷을
받아 작업 스레드에서 실행한다. 패스와 라우트 핸들러가 같은 방식을 쓴다. `manager.list()`는 매니저의 테이블을 순회하고
고치므로 작업 스레드에서 부르지 않는다. 세션 목록을 읽지 못하면 빈 스냅샷으로 진행한다(세션 4,387건에서 스냅샷 생성
중앙값 5.1ms, 2026-11-16 측정).

### 응답 형식

`GET /api/ctxsum/tree?view=unified|spawn|issue&prune=0|1&flatten=0|1&quiet=0|1`
(기본 `unified`, `prune=1`, `flatten=1`, `quiet=0`. `quiet=1`은 조용한 가지까지 전부 싣는다)

```json
{"view": "unified", "generated_at": 1800000000.0,
 "settings": {"enabled": true, "prune": true, "flatten": true, "quiet": false, "prune_after": 43200.0,
              "stack_max": 12, "bundle_min_interval": 600.0, "topic_ratio": 9.0, "topic_candidates": 12},
 "roots": [<노드>, ...],
 "recent": [<세션 노드>, ...],
 "fresh": [<세션 노드>, ...],
 "counts": {"live": 4, "unanswered": 1, "last_activity": 1800000000.0, "summarized": 3,
            "sessions": 6, "groups": 2, "pending": 1, "pruned": 3, "quiet_roots": 0, "quiet_sessions": 0}}
```

`counts`의 `sessions`·`groups`·`pending`은 flattening, 조용한 가지 제외, 가지치기 이전의 수다(제외된 세션을 포함한다).
`quiet_roots`는 `roots`에서 제외한 가지 수, `quiet_sessions`는 모든 깊이에서 제외한 세션 수다.
`live`는 종료되지 않은 세션 수, `unanswered`는 미응답 질문 수의 합, `last_activity`는 세션 `recent_at`의 최댓값,
`summarized`는 누적 요약이 있는 세션 수다(모두 제외 이전의 수).

`recent`는 그 보기에서 닿음이나 입력·방문 기록이 있는 세션(`recent_at`이 있는 세션)을 `recent_at` 내림차순으로
늘어놓은 평탄 목록이다(최대 12건). `fresh`는 그런 기록이 없는 살아 있는 세션을 생성 시각 내림차순으로 늘어놓은
목록이다(상한 없음). 기록이 없는 새 세션이 한꺼번에 생겨도 `recent`의 세션이 밀려나지 않도록 둘을 나눈다
(claunch-5cijd.7 REVIEW NOTE 3). 둘 다 트리의 가지치기·조용한 가지 제외와 무관하게 만들고, 항목은 자식이 없는
세션 노드 사본이다. 화면은 claunch-5cijd.10부터 둘 다 쓰지 않는다(트리가 같은 순서를 담는다). 트리의 형제 순서는 위
「닿음」의 「전파와 순서」다.

응답 크기(실제 세션 기록 4,387건, 종료되지 않은 세션 32개, 2026-11-16 측정): 통합 보기 기본 응답은 23,573바이트에
최상위 25개(`quiet_roots` 1,177, `quiet_sessions` 4,347)이고, `quiet=1`은 768,871바이트에 최상위 1,202개다.

세션 노드:

| 필드 | 내용 |
|---|---|
| `id`, `kind` | `s:<세션>`, `"session"` |
| `session`, `label` | 세션 이름 |
| `status` | 세션 상태 문자열. 매니저에 없는 세션은 `"gone"` |
| `issue`, `issue_title`, `spawn_parent` | 세션 기록의 값(없으면 배치 행의 값). 제목은 보드에서 읽은 경우에만 있다 |
| `via` | 통합 트리 배치의 `rule`(`issue`·`spawn`·`topic`·`user`) 또는 `pending` |
| `anchor` | 이 세션이 부모 묶음 `g:session:<자신>`의 기준 세션이면 `true` |
| `summary` | 누적 요약 `fields`(`goal`, `state`, `progress`, `open`)에 `revision`, `created_at`. 없으면 `null` |
| `title` | 최근 구간 요약의 `title` |
| `unanswered`, `unanswered_items` | 미응답 질문 수와 최근 5건(`kind`, `ref`, `quote`, `ts`) |
| `touched_at`, `touch_kind` | 마지막 닿음. 없으면 `null`, `""` |
| `task` | 세션 기록의 task 첫 줄(요약이 없을 때 화면이 쓴다). `issue: <id>`만 있는 줄은 건너뛴다. 그런 줄만 있으면 `""` |
| `briefing` | 세션 브리핑의 한 줄(`briefing.digest(<세션>).one_line`, 브리핑 캐시를 읽기만 한다). 없으면 `""` |
| `active_at`, `created_at`, `recent_at` | 세션 기록의 `last_input_at`·`last_visited_at` 중 늦은 값, 생성 시각, 마지막 닿음(없으면 `active_at`). 순서는 위 「닿음」 |
| `touches` | 최근 3일(`TOUCH_WINDOW`) 닿음 수 |
| `busy`, `live` | 작업 중 여부, 종료되지 않았으면 1 |
| `summary_state` | 요약이 없거나 낡은 이유. `{"state": "deferred", "error": "budget_exceeded", "at"}`(예산 초과 보류) 또는 `{"state": "failed", "error", "at", "stage"}`(구간·누적 요약의 최신 시도가 실패했고 그 뒤 요약이 없음). 해당 없으면 `null` |
| `attention` | stack에 있거나 현재 focus임(조용한 가지 제외에서 빠진다. stack·focus 자체는 응답에 없다) |
| `sessions` | 1 |
| `ended` | 종료된 세션이면 `true`(`status`가 `exited` 또는 `gone`) |
| `children`, `pruned` | `[]`, 가지치기 여부 |
| `merged` | flattening으로 대체된 상위 묶음 목록(있을 때만) |

묶음 노드:

| 필드 | 내용 |
|---|---|
| `id`, `kind` | `g:...`, `"group"` |
| `group_kind` | `session`·`issue`·`topic`·`user`·`noissue` |
| `label` | `session`: 기준 세션 요약의 `goal`, 없으면 task 첫 줄, 이슈 제목, 세션 이름 순. `issue`: `<id> <제목>`. `topic`·`user`: 저장된 라벨 |
| `anchor`, `issue` | 기준 세션 이름, 이슈 id(해당 없으면 `null`) |
| `gone` | `g:session:`의 기준 세션이 트리에 없으면 `true`(이 종류에만 있다) |
| `summary` | 묶음 요약 `fields`(`title`, `common`, `differences`)에 `id`, `created_at`, `stale`. 없으면 `null` |
| `touched_at`, `unanswered`, `attention`, `sessions` | 자손에서 올린 값(최댓값, 합, 논리합, 세션 수). `sessions`는 제외된 자손을 포함한다 |
| `active_at`, `created_at`, `recent_at`, `touches`, `busy`, `live` | 자식에서 올린 값(최댓값, 합, 논리합, 합) |
| `summarized` | 누적 요약이 있는 직계 자식 수. 2 미만이면 묶음 요약을 쓸 수 없다 |
| `ended` | 자손 세션이 모두 종료됐으면 `true` |
| `quiet` | 조용한 가지 제외로 빠진 직계 자식 수 `nodes`와 그 안의 세션 수 `sessions`(빠진 것이 있을 때만) |
| `children`, `pruned`, `merged`, `cycle_cut` | 자식(닿음순), 가지치기 여부, flattening 기록, 순환을 끊은 자리 |

| 라우트 | 본문 | 응답 |
|---|---|---|
| `POST /api/ctxsum/touch` | `{"session", "kind": "open"\|"panel"(기본 open), "at"?: epoch 초}` | `{"touch": {"id", "session", "kind", "at", "new"}}`. 모르는 세션 404, 모르는 `kind` 400 |
| `POST /api/ctxsum/tree/move` | `{"node", "parent"}`: `parent`는 노드 id(`s:<세션>`은 `g:session:<세션>`으로 읽는다), `""`·`"root"`는 최상위 | `{"node", "parent"}` |
| | `{"node", "new_group": "<라벨>", "parent"?}`: 새 `g:user:<n>`을 만들어 그 안으로 옮긴다 | `{"node", "parent": "g:user:<n>"}` |
| | `{"node": "g:topic:<n>"\|"g:user:<n>", "label"}`: 라벨 변경 | `{"node", "label"}` |
| `POST /api/ctxsum/tree/bundles` | `{"node", "view"?(기본 unified), "force"?}` | `{"view", "node", "written", "summary"}`. 최신이면 호출 없이 `written: false` |
| `POST /api/ctxsum/tree/refresh` | `{"bundles"?: false}` | `{"result": {"sessions", "placed", "topics": {"judged", "calls", "joined", "new", "errors"}, "touches", "stack": {"pushed", "removed"}, "bundles": {"due", "written", "calls", "errors"}}}` |

- 이동할 수 있는 노드: `s:<세션>`, `g:topic:<n>`, `g:user:<n>`, `g:issue:<id>`. 대상이 될 수 있는 부모: `g:session:<세션>`,
  `g:topic:<n>`, `g:user:<n>`, `g:issue:<id>`, 최상위. 자기 가지 안으로의 이동은 400, 없는 노드는 404다.
- 묶음 요약 요청의 오류: 묶음이 그 보기에 없으면 404, 설정 `ctxsum`이 꺼져 있으면 409(`summaries_off`. 저장된 최신
  요약은 꺼져 있어도 호출 없이 돌려준다), 요약이 있는 자식이 2개 미만(`not_enough_members`)이거나 `llm:` 설정이
  없으면(`llm_not_configured`) 409,
  백엔드 오류나 파싱 불가는 502다.
- 오류 응답은 모두 `{"error": "<문구>"}`다.

### 제약

- 매니저에서 사라진 세션은 배치 행과 원장 기록이 있으면 `status: "gone"`으로 남는다. 가지치기 대상이 되기 전까지 보인다.
- 통합 트리의 주제 묶음은 세션이 판정될 때의 후보만 본다. 이미 배치된 세션은 나중에 더 맞는 묶음이 생겨도 옮겨지지 않는다(이동 API로 옮긴다).
- 이슈의 부모는 점 표기 id로만 읽는다. 보드의 `parent-child` 의존으로만 연결된 이슈는 부모로 읽지 않는다.
- `last_visited_at`은 값 하나만 남으므로 패스 사이(15초)에 열고 닫힌 방문은 닫힌 시각 하나로 기록되고 `focus = 0`이다.
  화면이 닿음 API를 보내면 이 경우도 순서와 stack 기록에 반영된다.

## 주의 경로 화면

claunch-5cijd.12. 그림 코드는 `web/static/ctxsum/path.js`·`path.css`다. claunch-5cijd.19부터 대시보드는 이 그림을
iframe 없이 자기 문서 안의 패널 하나(아래 「패널」 절)에 그리고, 메뉴의 Context(`#/context`)는 그 패널을 연다.
`web/static/ctxsum/index.html`은 같은 코드를 단독 페이지로 띄우는 진입점으로 남는다. 아래 「화면」 절의 트리 페이지는
`tree.html`로 옮겨 남아 있고 그림 머리의 「맥락 트리」 링크로 연다(패널에서는 대시보드 창이 그 페이지로 이동한다). 트리 코드의 제거는 claunch-5cijd.14,
레인 펼치기와 상호작용은 claunch-5cijd.13이다.

### 읽는 것

새 저장소는 없다. 네 읽기 API만 쓴다. 기간은 아래 「범위」 절이다.

| API | 쓰는 것 |
|---|---|
| `GET /api/attention/events?since=&until=&limit=5000` | 사람의 사건(`src`가 `daemon`이 아니고 `session`이 있는 것)이 노드와 경로다. `session.spawn`·`session.exit`은 표지다 |
| `GET /api/refgraph/edges?since=&until=&owners=1&limit=5000` | 참조 표지. `owners`로 `thread`·`tmsg` 끝을 세션에 놓는다 |
| `GET /api/refgraph/stats` | rel별 간선 수(체크박스 옆 숫자, 0이면 회색·비활성)와 미확인 참조의 kind별 건수 |
| `GET /api/timeline/view?hours=&shape=path` | 결정(대기 구간, 열린 기다림 목록), 세션별 활동 시각(작업 중 추정), 범위의 thread 메시지(`thread_msgs`, 메시지 표지) |
| `GET /api/timeline/view?hours=&shape=waits` | 첫 읽기와 범위를 바꾼 읽기에서만. 열린 기다림 목록을 그림보다 먼저 그린다 |

`attention/events`가 실패하면 화면 전체가 실패한다. 나머지 셋의 실패는 안내 줄에 적고 그 부분 없이 그린다.

`shape`(claunch-5cijd.28): `timeline/view`의 전체 응답은 1시간 범위에서 0.7 MB였고 그 대부분은 주의 경로가 읽지 않는 결정 본문과
레인 밴드였다. `shape`가 있으면 데몬은 그 호출자가 읽는 필드만 답한다(`timeline/projection.py`의 `SHAPES`, `shape_view`). 없으면
timeline 페이지가 쓰는 전체 응답 그대로다. 알 수 없는 값은 400이다.

- `path`: 결정 전부(`key`·`source`·`session`·`t`·`t_close`·`state`·`title`·`ignored`, `payload`는 `item`·`id`·`thread`·`cwd`·`scope`),
  `events`·`spans`의 `session`·`t`, 세션의 `status`·`issue`·`task`·`parent`. 1시간 범위에서 0.1 MB다.
  `thread_msgs`(claunch-5cijd.32): 범위 안의 thread 메시지 전부 — 사람(`umsg`), 에이전트의 보고(`tmsg`)·질문(`ask`), guest
  세션(`gmsg`). 항목은 `key`(`<접두>:<thread>:<seq>`, thread와 seq는 여기서 읽는다)·`session`·`t`·`author`(`user`·`agent`·
  `guest`)·`body`(앞 80자)이고, guest의 항목에만 `by`(쓴 세션)와 `owner`(thread 소유 세션)가 붙는다. 다른 항목의 소유 세션은
  `session`이다. thread 제목은 `thread_titles`(thread → 제목)에 한 번만 싣는다. 전체 응답의 `events`·`decisions`에서 만들고 원장을 따로 읽지 않는다
  (`projection.thread_msgs`). 범위 전부터 열려 있는 결정은 범위의 메시지가 아니므로 넣지 않는다.
  guest 메시지는 timeline 수집기가 `gmsg:<thread>:<seq>` 보고로 기록한다. `session`은 그 글을 쓴 guest 세션이고 소유 세션은
  `payload.owner`다. 작성자 분류는 맥락 요약의 `ctxsum_events.thread_events`와 같은 규칙이다(`collect.thread_author`,
  두 경로의 대응은 `tests/test_timeline.py`가 확인한다). guest 메시지는 사람 메시지의 답으로 세지 않는다(claunch-5cijd.27의
  규칙 그대로).
- `waits`: 무시하지 않은 열린 결정과 그 세션의 `status`. 범위의 사건을 읽지 않는다(`build_waits`, `Ledger.open_decisions`).
  열린 결정은 시각과 관계없이 전체 응답에 들어가므로 범위와 무관하게 같은 목록이다. 포커스 필터는 전체 응답과 같은 함수
  (`row_hidden`)이고, 두 경로의 결과가 같다는 것을 `tests/test_timeline.py`가 확인한다.

첫 읽기(또는 범위를 바꾼 읽기)는 `waits`를 따로 보내고, 그 응답이 오면 나머지 네 읽기를 기다리지 않고 목록을 그린다(`drawWaits`).
그 뒤 그림을 그릴 때 `path` 응답으로 목록을 다시 쓴다. 폴링 같은 이후의 읽기는 목록이 이미 있으므로 `waits`를 보내지 않는다.

`shape`를 모르는 데몬(정적 파일은 새것이고 서버 코드는 기동 시점의 것인 editable 설치)은 두 요청 모두에 전체 응답을 준다.
목록과 그림은 전체 응답의 필드를 그대로 읽으므로 같게 그려진다(하네스 `attnpath_browser.cjs` 11절). 그 데몬에서는 첫 읽기와
범위를 바꾼 읽기마다 전체 응답을 한 번 더 만든다. 폴링은 `path` 하나만 보내므로 늘지 않는다.

### 범위

claunch-5cijd.17(REQUIREMENT CHANGE 1, th-6b1831 m-678fc43f). 그림의 기간은 지금부터 거슬러 올라간 포커스 범위다. 범위는
`RANGES`(1·3·6·12·24·72·168시간) 가운데 하나이고 머리의 버튼으로 고른다. `?range=<시간>`이 있으면 그 값이, 없으면
`localStorage`(`claunch.ctxsum.path`의 `range`)에 남은 값이, 그것도 없으면 `RANGE_DEFAULT`(1시간)가 열린다. 목록에
없는 값은 무시한다. 저장소를 쓸 수 없는 브라우저에서도 페이지는 같게 동작하고 선택만 남지 않는다.

두 API는 한 번에 `PAGE`(5000)행까지만 준다. 그래서 긴 범위는 나눠 읽는다.

- 주의 사건: 마지막으로 읽은 `at`부터 다시 읽는다(같은 초의 나머지가 다음 쪽으로 넘어갔을 수 있다). 한 쪽이 모두 한 초의
  사건이라 앞으로 나아갈 수 없으면 그 초의 나머지를 건너뛰고, 안내 줄에 「한 초 안에 주의 사건이 5000건을 넘는 때가 있어 그
  초의 나머지를 건너뛰었습니다」를 적는다. `EVENT_PAGES`(20)쪽을 읽고도 남으면 「주의 사건이 100000건을 넘어 …」를 적는다.
- 참조 간선: API에 커서가 없으므로 꽉 찬 구간을 반으로 나눠 다시 읽는다. `EDGE_SPLIT_MIN`(600초) 이하의 구간이 여전히
  꽉 차 있으면 읽은 만큼 그리고 「참조 간선이 10분 안에 5000건을 넘는 구간이 있어 그 구간의 일부만 그렸습니다」를 적는다.
- 2026-11-18 라이브 168시간: 주의 사건 3,939건, 읽기 약 3.5초.

### 한 그림의 트리

claunch-5cijd.17. 범위 전체를 그림 하나로 그린다. 행은 방문한 세션 하나에 하나이고(방문하지 않은 세션의 얇은 행은
아래), 가로는 시간이다.

- 행 순서: spawn 트리의 위상 순서(깊이 우선)다. 부모 행 바로 아래에 자식 행이 오고, 이름은 깊이만큼 들여 쓴다. 세션의
  부모는 spawn 사슬에서 가장 가까운, 행을 가진 조상(방문한 세션이나 얇은 행)이다. 범위 전에 spawn된 세션은 사건에 부모가 없으므로 세션 기록의 `parent`
  (`timeline/view`의 `sessions`)를 쓴다. 방문하지 않은 조상만 있으면 루트다. 루트끼리는 최근 주의가 위다. 한 부모의 자식은
  `CHILD_ORDER`(`branch`: 갈라진 시각이 늦은 쪽이 위)로 둔다. 이 순서에서는 갈래 곡선이 사이 행을 가로지르지 않는다
  (`crossings`, 하네스와 라이브에서 0건).
- 행 높이 `ROW_DY` 46 px, 자식 순서 spawn 순(둘 다 사용자 확정, th-ae189f m-ae9201c8).
- 얇은 행(claunch-5cijd.26, 사용자 결정 d26-spawnmark): 범위 안에 사건이 있으나 사람 사건이 없는 세션도, 방문한 조상이
  있으면 자기 행을 갖는다. 위 행과의 간격은 `THIN_DY`(24 px)이고 노드는 없다. 행 선은 그 세션의 범위 안 첫 기록부터 마지막
  기록까지이고 방문 행보다 가늘다. 이름 열과 툴팁은 방문 행과 같다(세션 링크). 부모 행에서 보라 갈래 곡선으로 갈라진다.
  spawn이 범위 안에 있으면 그 시각에서, 범위 전이면(시각을 그릴 수 없으면) 첫 기록 직전(`BRANCH_LEAD`)에서 갈라지고
  갈래 곡선의 툴팁 시각이 「범위 시작 전 spawn」이다. 이 규칙은 방문 행이 범위 전에 spawn됐을 때의 규칙(첫 노드 직전)과
  같다. 그림 왼쪽 끝에서 갈라지게 하면 부모 행의 선이 범위 시작까지 늘어난다. 이 규칙 전에는 그 세션을 가장 가까운 방문한
  조상의 행으로 접고 이름 옆 「+N」과 부모 행 아래 짧은 보라 spawn 표지로 보였다.
- 얇은 행 접기(claunch-5cijd.26 SCOPE ADD 2, th-8ee12f m-38f167df): 얇은 행 가운데 범위 안에 열린 대기, 그 세션에
  대한 되돌릴 수 없는 승인, 표시 중인 참조(켜진 rel의 간선)가 하나도 없고 자기 아래에 행이 없는 행은, 같은 부모 아래에
  둘 이상이면 한 줄(접힌 줄)로 합친다. 접힌 줄에는 자식마다 보라 갈래 곡선, 행 선, 종료 표지를 겹쳐 그리고, 이름 열에
  「+N개 자식」과 ▸ 버튼을 둔다. 접힌 줄의 툴팁은 자식 목록(세션 링크)이다. 그런 자식이 하나뿐이면 접지 않는다(줄 수가
  같다). 접힌 자식의 닫힌 대기 표지는 접힌 줄에 놓인다. ▸를 누르면(Enter·Space 포함) 그 부모의 자식이 각자 얇은 행으로
  펼쳐지고 부모 행 이름 열에 ▾ 버튼이 생긴다. 펼친 부모 목록은 localStorage `claunch.ctxsum.path`의 `expanded`에
  저장되고, 저장소를 쓸 수 없으면 페이지는 매번 접힌 상태로 연다.
- 방문한 조상이 없는 세션, 범위 안에 사건이 없는 세션(범위 전에 spawn됐고 범위 안 기록이 없음)은 그림 아래 「주의 경로가
  지나지 않은 그 밖 N개 세션」 목록에 들어간다.
- 가로: 범위 전체에 선형이고 폭은 화면이 남기는 만큼이다(최소 `MIN_W` 600 px). 사람 사건 사이가 `IDLE_GAP`(600초)을
  넘는 공백(범위의 앞뒤 포함)은 `GAP_PX`(30 px)로 접는다. 접은 공백 전체는 폭의 `GAP_SHARE`(20%)를 넘지 않는다 —
  24시간 범위에서 접힘이 30 px씩 폭을 차지해 분당 0.31 px까지 줄었던 측정에서 정했다. 눈금 간격은 `TICK_STEPS`에서
  `TICK_PX`(60 px) 이상이 되는 가장 짧은 것이다. 사람 사건이 없는 범위는 접지 않고 범위 전체를 선형으로 둔다 — 범위
  전체가 접힘 하나가 되어 접히지 않은 구간이 0초였고, 범례 배율이 폭을 1초로 나눈 값(1시간 범위 분당 46920 px)이었다
  (claunch-5cijd.18). 범례의 「분당 N px」는 접히지 않은 구간의 폭을 그 구간의 분으로 나눈 값이다.
- 노드: 한 방문 안에서 같은 기호가 이어지면 하나로 합친다. 한 행에서 같은 기호의 두 노드가 `MERGE_PX`(14 px)보다
  가까워도 하나로 합친다(긴 범위). 표지도 같은 행에서 `MARK_DX`(10 px)보다 가까우면 하나로 합치고 툴팁에 모두 적는다.
  24시간 범위에서 한 행의 표지 128개가 행 끝 밖으로 밀렸던 측정에서 정했다. 「참조 N」 수는 합치기 전에 센다.

### 주의 경로

- 주의 경로: 강조색 선이 모든 노드를 시간 순으로 잇는다. `PATH_MAX_HOURS`(6시간)을 넘는 범위에서는 선을 그리지 않고
  노드만 둔다. 12시간 이상에서는 이동 하나가 수십 행을 가로질러 선이 그림을 덮었다(선택지 E, 사용자 결정 th-6b1831
  m-7111bc12). 범례가 「6시간 넘는 범위에서는 숨김, 노드만」을 적는다.
- 떨어진 이동: 행 간격과 관계없이 모든 이동을 세로 연결선으로 그린다(claunch-5cijd.26, th-8ee12f m-757ea7c1 「행이
  떨어져있어도 그냥 연결로 표시해줘」). 이 요청이 선택지 D(`JUMP_ROWS` 5행 이상 떨어진 이동은 떠나는 행·닿는 행의
  「→/← 세션」 꺾임 표지로 두고, 글자 자리가 없는 표지는 「⋯ ×N」 축약 표지와 팝오버로 묶음, th-6b1831 m-7111bc12,
  th-ae189f m-1e08b5e6)를 대체했다. 짧은 꺾임 곡선이 무엇을 뜻하는지 알기 어렵다는 피드백(th-8ee12f m-cc89f18d)이
  출처다.
- 겹친 세로선: 이동의 세로 부분은 두 노드의 가운데 x에 있다. 이미 그린 세로 이동과 x가 `JUMP_X`(4 px)보다 가깝고 행
  구간이 겹치면 한 선으로 읽히므로, 나중 이동을 `JUMP_X`씩 옆으로 비킨다(0, +1, −1, +2, … 최대 `MOVE_LANES` 6칸).
  비킨 이동은 행에서 그 x로 꺾여 내려간 뒤 다른 행으로 꺾인다(`laneCurve`). 끝점만 닿는 이동(한 노드에서 이어지는 두
  이동)은 겹침으로 보지 않는다.

### 노드와 표지

- 노드(`classify`):

  | 기호 | 사건 |
  |---|---|
  | ○ 읽음 | `session.open`·`session.focus`·`tile.*`·`panel.open`·`panel.focus`·`notice.click`, 그리고 `respond` 가운데 `by:…읽음` ref가 있는 것(타임라인이 사람이 읽기만 한 스레드를 닫은 기록) |
  | ◆ 되돌릴 수 있는 변경 | `terminal.input`·`notice.dismiss`, `respond` 가운데 thread·QA 답 |
  | 빨간 ◆ 되돌릴 수 없는 승인 | `respond`의 `pane`이 `ask`·`gate`·`spawn`·`kill`·`plan`·`run`·`approval` |

  한 방문 안에서 같은 기호가 이어지면 노드 하나로 합친다(툴팁에 각 사건). 빨간 ◆는 합치지 않는다. 노드의 `refs` 수는
  툴팁에 「참조 N」으로 있다.
- 노드 라벨은 그 노드의 내용이다(`LABEL_CHARS` 24자, 합친 노드는 끝에 「×N」, 전체는 툴팁). 고르는 순서:
  1. 사건 `ref`가 타임라인 결정의 `key`와 같으면 그 결정의 `title`(게이트 이름, 질문, 스레드 메시지). 앞의 `[…]`와
     마크다운 기호는 지운다.
  2. `ref`가 스레드(`th-…`)를 가리키면 그 스레드의 가장 최근 결정 `title`.
  3. 그 세션의 이슈 id(사건 refs의 `issue:` 또는 세션 기록)와 task 첫 줄(`issue:` 줄 제외).
  4. 종류 이름(「알림 · thread」 등).
  라벨은 방문의 첫 노드와 빨간 ◆ 위에 노드 왼쪽부터 두고, 같은 행의 앞 라벨과 겹치거나 행의 마지막 노드에 닿으면 두지 않는다. 행의
  마지막 노드는 라벨을 오른쪽에 굵게 둔다. 그 세션이 마지막 노드 뒤에 종료됐으면 행 끝에 ▏를 둔다.
  하네스가 글자 상자와 노드 상자의 겹침이 없는지, 글자 상자가 모두 그림의 viewBox 안에 있는지 `getBBox`로 확인한다
  (2026-11-18 라이브 1·3·6·12·24시간에서 둘 다 0건).
- 행 선 종류는 그 세션 상태의 추정이다. 데몬은 세션 상태의 시간별 기록을 남기지 않는다(후속 claunch-vzg5l).
  - 사용자 대기(주황 파선): 타임라인 결정 가운데 이 기간에 열린 것의 `t`~`t_close`(열려 있으면 기간 끝). `ignored`인
    결정은 제외한다.
  - 작업 중(실선): 그 세션의 타임라인 활동 시각 사이가 `BUSY_GAP`(600초, `path.js`의 상수 하나) 이하인 구간과 각
    시각의 앞뒤 60초.
  - 유휴(점선): 나머지. 겹치면 대기 > 작업 중 > 유휴 순이다.
  범례가 두 상태 옆에 「추정」을 적는다.
- 표지(행 아래 12–20 px의 한 줄, 더 가까우면 합침, 상세는 툴팁): 이 기간에 열린 대기(`BUSY_GAP` 안에 닫힌 것은 답
  노드로 이미 보이므로 빼고, 열려 있으면 끝에 점), 참조 간선(코드 추출은 직선, 모델 추정은 물결선이고 `conf`가 투명도).
  참조 간선의 끝은 세션으로 놓는다: `session:`은 그대로, `thread`·`tmsg`는 `owners`, `issue`는 `assigned`의 세션,
  `commit`은 `committed`의 세션, `mesh`는 `authored`의 세션, `gate`(`ask2-…`)는 타임라인 결정의 `payload.item`이
  같은 세션이다. 한 세션 안의 간선과, 그려진 부모 행과 자식 행(얇은 행 포함)을 잇는 `spawned` 간선(갈래 곡선과 같음)은 표지로 두지 않는다.
- thread 메시지 표지(claunch-5cijd.32, 사용자 결정 d-form A·d-guest A): `thread_msgs`의 메시지마다 같은 표지 줄에 작성자별
  모양을 둔다. 사람은 채운 ●(claunch-5cijd.27의 사람 메시지 색 `--mine`), 에이전트는 빈 □(작업 선 색), guest 세션은 빈
  ◇(`--guest`)다. 사람과 에이전트의 메시지는 thread 소유 세션의 행에, guest의 메시지는 그 글을 쓴 guest 세션의 행에 둔다.
  같은 행의 같은 작성자 표지끼리 `MERGE_PX` 안이면 하나로 묶고 `×N`을 붙인다(대기·참조 표지와는 묶지 않는다). 툴팁 첫 줄은
  guest면 「쓴 세션 → 소유 세션의 thread」, 아니면 「사람(또는 에이전트) · 소유 세션의 thread」이고, 둘째 줄의 thread 제목이
  소유 세션의 thread 패널로 가는 링크(panelFocus 규칙), 그 아래가 시각과 본문 앞부분이다. 대기 표지로 이미 그려진 메시지
  (`tmsg`·`ask` 결정)는 메시지 표지로 다시 그리지 않고, 그 대기의 툴팁에 작성자와 thread 제목을 적는다. 행이 없는 세션의
  메시지는 대기 표지와 같이 그리지 않는다. 오른쪽 열린 기다림 목록과 claunch-5cijd.27의 사람 메시지 항목은 바뀌지 않는다.
- 기본으로 켜는 rel: `spawned`, `blocks`, 모델 rel(`decides`·`fixes`·`follows`·`caused-by`). `mentions`·`assigned`·
  `committed`·`parent_of` 등은 끈다(2026-11-18 하루 측정: mentions 114 이상, assigned 63, committed 62). 체크박스 선택은
  `localStorage`(`claunch.ctxsum.path`)에 남는다.

### 그림 밖

- 범례는 위에 고정된다(`position: sticky`). 기본은 한 줄로 접혀 「▸ 범례」 버튼과 요약(범례 항목 수, 켜진 참조 종류)만
  보이고, 펼치면 범례 전체와 「표시할 참조」 체크박스가 보인다. 펼침·접힘은 `localStorage`(`claunch.ctxsum.path`의
  `legend`)에 남고, 체크박스 선택은 접힌 상태에서도 그대로 적용된다(claunch-5cijd.31).
- 세로 스크롤은 하나다: 독립 페이지는 창, 대시보드 패널은 패널 본문이다. 오른쪽 기다림 목록은 자체 스크롤 없이
  항목 수만큼 늘어나 그림과 함께 스크롤된다. 가로 스크롤은 그림 하나이고 이름 열은 고정된다(claunch-5cijd.31 d31).
- 「이전부터 대기 N건 · 세션 M개」: 방문한 세션의 결정 가운데 기간 전에 열려 기간 안까지 열린 것. 갈래에는 그리지 않는다.
- 링크(툴팁, 열린 기다림 목록, 이름 열): 대시보드의 해당 경로(`#/s/<name>?pane=&item=`, `#/beads/<id>`, `#/wf/<scope>|<cwd>`)를
  가리키는 `<a target="_top">`이다. 일반 클릭은 그림이 있는 창을 그 경로로 이동하고, Ctrl/Cmd+클릭과 가운데 클릭은
  브라우저 기본 동작대로 새 탭에서 연다(claunch-5cijd.29). canvas가 화면을 덮고 있을 때 세션 링크의 일반 클릭은
  그 세션의 floating tile을 연다(d21-dest, `attnpanel.js` `openDest`). 노드·표지에는 이동이 없고 툴팁의 링크로 이동한다.
- 오른쪽 「열린 기다림」: 살아 있는 세션의 열린 결정. 이 기간에 열린 것을 최근 순으로, 그 전부터 열린 것은 접힌 묶음 하나로 둔다.
  사용자가 thread에 쓴 메시지 가운데 에이전트가 아직 답하지 않은 것도 같은 목록에 「내 메시지」 항목으로 둔다(claunch-5cijd.27).
  항목은 세션 링크, thread 이름, 경과 시간, 메시지 앞부분(140자)을 싣고 그 thread로 이동한다. 에이전트가 사용자를 기다리는 항목과
  구분하도록 다른 색(`--mine`)의 배지와 왼쪽 세로선을 쓴다(`data-dir="mine"` / `"ask"`). 답의 판정은 thread 단위다: 그 메시지
  뒤에 어느 에이전트든 같은 thread에 메시지나 질문을 쓰면 답을 받은 것으로 보고, thread가 닫히면 남은 것도 닫힌다
  (plan d27, reply_to는 보지 않는다). 원천은 timeline 원장의 `umsg:<thread>:<seq>` 행(kind `user`)이고 collector가 그 상태를
  `open`·`agent`·`other`로 적는다. 결정이 아니므로 `decisions`에 넣지 않고 뷰의 별도 목록 `user_waits`로 보낸다
  (`shape=waits`·`shape=path` 모두, `timeline/projection.py` `user_waits`).
  답을 받은 메시지 가운데 선택한 범위(1h/3h/...) 안에 쓴 것도 목록에 남는다: 같은 색을 흐리게(`data-done`) 쓰고
  「답 받음 · <답까지 걸린 시간>」을 붙이며 「열린 기다림 N」 건수에는 넣지 않는다. 범위 구역 안에서는 열린 항목을
  먼저 놓고 답 받은 항목을 그 아래에 모은다(시각 순서는 각 묶음 안에서만). 그 항목은 `user_waits`에
  `answered`(첫 답 시각)를 싣고, 답 대기 항목은 `answered`가 `null`이다(claunch-5cijd.27 SCOPE ADD).
- 「주의 경로가 지나지 않은 그 밖 N개 세션」: 범위 안 사건이 있으나 사람 사건이 없고 방문한 조상도 없는 세션. 접혀 있다.
- 「미확인 참조(그리지 않음)」: `stats.unresolved`의 kind별 합.

하네스는 `tests/web/attnpath_browser.cjs`다. 페이지의 시계(`Date.now`)를 고정하고 네 API를 고정 데이터로 답한다.
범위 버튼과 저장(저장소를 쓸 수 없는 경우 포함), 선형 축과 접힘 비율, 위상 순서·갈래 가로지름 0·세션 기록의 부모, `MERGE_PX`
경계, 모든 이동이 끊김 없이 그려짐·겹친 세로선 비킴, 얇은 행(간격, 부모, 갈래 곡선, 노드 없음), 얇은 행 접기(접는 조건, 펼침과 저장, ▾로 다시 접기), 12시간에서 경로 없음,
읽기 잘림 두 가지를 잰다.

**요약 생성 스위치(claunch-64kom).** 그림 머리(`#ap-top`)의 「요약 생성」 체크박스는 설정 `ctxsum`(`GET/PUT /api/ctxsum`)을
그대로 읽고 쓴다. 옛 페이지 `tree.html`의 설정 줄과 같은 설정이다. 마운트 때가 아니라 첫 읽기가 끝난 뒤와 「새로 고침」에서 한 번
읽고(그 응답에 예산·대상이 실려 원장 프레임마다 읽지 않는다), 클릭은 `{enabled}` 하나만 쓴다. 저장이 거절되면 상자는 이전 값으로 돌아가고 `#ap-notice`가
사유를 적는다(그림의 다른 알림과 함께 싣고, 원장 프레임이 그림을 다시 그려도 다음 저장 성공이나 설정 읽기까지 남는다). 꺼진 동안 이 기능의 모델 호출은 없다(시계 `tick`, 트리 패스, 그룹 요약 모두 `ctxsum`을 본다). 예외는 사람이 요청하는
`POST /api/ctxsum/sessions/{name}/refresh` 하나다. 켤 때 `enabled_at`은 꺼짐에서 켜짐으로 바뀔 때만 새로 선다(켜진 상태에서 또 켜도 그대로).
이미 커서가 있는 세션은 켠 뒤 커서부터 이어 읽으므로 꺼진 동안 쌓인 교환이 켠 뒤에 요약된다. 이 처리는 아직 정하지 않았다
(claunch-64kom의 followup).

### 패널

claunch-5cijd.19. 결정은 이슈의 DECISIONS 코멘트(2026-11-19)이고 이 절은 그 구현이다.

- 마운트: `path.js`는 IIFE 하나이고 `AttnPath.mount(root, opts)`로 그린다. 조회·리스너·스크롤·팝오버는 `root`
  아래로 한정된다. id는 `ap-` 접두를 쓰고 `path.css`의 규칙은 모두 `.attnpath` 아래에 있어 대시보드의
  `#main`·`#notice`·`#chart` 규칙과 겹치지 않는다. 단독 페이지(`index.html`)는 `<body data-attnpath-standalone>`에
  스스로 마운트한다.
- 창: `web/static/attnpanel.js`. 대시보드 문서에 `#attn-panel` 하나를 두고(`position: fixed`), float-pool에 등록하지
  않는다. 머리 끌기로 이동, 오른쪽 아래 손잡이로 크기 조절, 최소화, 최대화(창에서 8px 여백을 뺀
  크기, 넓은 보기), 닫기. 열림·위치·크기·최소화·최대화와 확장 버튼 위치는 `localStorage`(`claunch.attnpanel`)에
  남고, 저장소를 쓸 수 없으면 기본값으로 연다. 페이지 이동은 패널을 건드리지 않는다.
- 최소화(claunch-5cijd.30): 패널은 같은 자리·크기로 남되 `visibility: hidden`과 `pointer-events: none`으로
  그려지지 않고, 떠 있는 확장 버튼 `#attn-panel-fab`(「⤢ 주의 경로」) 하나가 선다. 버튼의 기본 위치는 오른쪽
  아래이고, 운영자 dock(`#fab-dock`)이 있으면 그 위 8 px이다. 끌어서 옮기며 끌기는 펼치지 않는다. 누르면 같은
  위치·크기·스크롤로 패널이 돌아온다. 최소화 중에는 패널 DOM과 `path.js` 컨트롤러를 버리지 않고 다시 그리지도
  않는다. 그동안 온 `ledger` 프레임의 부분과 폴링은 모아 두었다가 펼칠 때 한 번 읽는다. 새로 고침 뒤에도
  최소화가 유지되고, `#/context`는 펼친다.
- 확장 버튼의 배지(claunch-5cijd.30 SCOPE CHANGE, th-8ee12f m-00e1b6ea): 목록의 「열린 기다림 N」과 같은 건수를
  버튼에 붙인다(답 받은 내 메시지는 빠진다). 0이면 배지를 숨긴다. 목록을 그릴 때마다 `path.js`가 `ap-waits`
  이벤트로 그 건수를 보내고, 최소화 중에는 가벼운 답(`timeline/view?shape=waits`) 하나만 폴링 주기(`pollMs`)마다
  읽어 배지를 갱신한다. 다른 읽기는 위와 같이 펼칠 때 한 번 한다.
- `#/context`: 패널을 열고 주소를 직전 페이지로 되돌린다(`history.replaceState`, 뒤로 가기 기록은 늘지 않는다).
  직전 페이지가 없으면(주소로 바로 들어온 경우) Home이다. 부팅 중에는 패널만 열고 Home은 부팅 끝에서 그린다.
- 갱신: 데몬이 맥락 원장을 쓰면 control 소켓(`/api/control/ws`)에 `{"type":"ledger","seq":N,"parts":[...]}`를 보낸다
  (`daemon/ledger_push.py`). 부분 이름과 패널이 다시 읽는 API는 다음과 같다.

  | 부분 | 데몬에서 부르는 곳 | 다시 읽는 것 |
  |---|---|---|
  | `events` | `AttentionLog.append`가 새 행을 넣었을 때 | `attention/events`, `timeline/view` |
  | `edges` | `Graph.add`가 새 간선을 넣었을 때 | `refgraph/edges`, `refgraph/stats` |
  | `ledger` | `Ledger`의 닿음·구간·구간 요약·세션 요약·사건 인용이 새로 들어가거나 바뀌었을 때 | `timeline/view` |

  0.5초(`DEBOUNCE`) 안의 알림은 한 프레임이다. `seq`는 데몬 수명 동안 프레임마다 1씩 오르고, 패널은 이미 읽은 `seq`를
  다시 읽지 않는다. 범위가 바뀌었거나 첫 읽기면 부분과 무관하게 전부 읽는다. 데몬 밖(CLI, 시험)에서 저장소를 쓰면
  `install` 전이므로 아무것도 보내지 않는다.
- 데몬은 control 소켓의 `init` 프레임에 `"ledger": true`를 싣는다. 소켓이 끊긴 동안과, 붙어 있어도 `init`이 그 값을
  싣지 않은 동안(이 변경 이전에 기동한 데몬, `init`을 협상이 소비하는 P2P 소켓)은 `pollMs`(15초)마다 전부 읽는다.
  다시 붙으면 한 번 전부 읽는다. 패널 머리의 표시는 「● 실시간」 또는
  「○ 폴링」이다. 이 프레임 종류를 모르는 페이지는 무시한다(`app.js controlMessage`의 분기 밖, P2P 다리는 글 프레임을
  읽지 않고 넘긴다).
- 움직임: 패널은 약 200ms에 걸쳐 나타난다. 다시 그릴 때 이전 그림과 키(노드: 세션·시각·모양, 행: 세션, 기다림:
  세션·제목)로 맞춰 새 요소에 `ap-enter`(200ms)와 `ap-changed`(1.5초 강조)를 붙이고, 자리가 바뀐 요소는 이전 자리에서
  300ms 동안 옮긴다(FLIP, 400개 넘으면 생략). `prefers-reduced-motion: reduce`이면 옮김·나타남이 없고 강조는 움직임 없는
  표시로 1.5초 남는다. 오른쪽 끝(현재)을 보던 사람은 갱신 뒤에도 오른쪽 끝에 있다.
- 프레임에 의한 갱신은 데몬 재기동 뒤부터다(데몬 코드 변경). 재기동 전의 데몬에서 패널은 위의 폴링으로 갱신된다.

하네스는 `tests/web/attnpanel_browser.cjs`다. 실제 `index.html`과 `app.js`를 띄우고 control 소켓을 하네스가
직접 연다. `#/context`의 열기와 주소 되돌림, `init`에 `ledger`가 없는 소켓에서의 폴링, 페이지 이동과 다시 읽기 뒤의 유지·위치 복원, `ledger` 프레임의 부분 읽기와
같은 `seq` 무시, 새 노드의 `ap-enter`·`ap-changed`와 1.5초 뒤 제거, 소켓 끊김 동안의 폴링과 다시 붙은 뒤의 한 번 읽기,
reduced-motion, 최대화·닫기, 최소화(확장 버튼 위치, 펼친 뒤 같은 위치·크기·스크롤과 읽기 없음, 최소화 중 프레임의
펼칠 때 한 번 읽기, 버튼 끌기, 새로 고침 뒤 유지, 배지 건수·waits 외 읽기 0회·0이면 숨김), 대시보드 규칙의 비침투를 잰다. 데몬 쪽은 `tests/test_ledger_push.py`다.

## 화면

claunch-5cijd.5. 이 절은 claunch-5cijd.12 이후 `tree.html`로 옮긴 맥락 트리 페이지다. 페이지 파일은
`web/static/ctxsum/`(`tree.html`, `app.js`, `style.css`)이고 기존 `/static` 라우트가 제공한다. 서버 쪽 라우트 추가는 없다. 대시보드는 claunch-5cijd.19부터 이 페이지를
iframe으로 넣지 않는다(`#/context`는 위 「패널」을 연다). 페이지는 위 3단계 라우트와 `GET /api/ctxsum/sessions/{name}`,
`GET /api/ctxsum/sessions/{name}/segments/{id}`만 읽는다. 인증은 타임라인 페이지와 같은 방식이다(대시보드가 저장한
토큰, 401이면 `api/auth/session`으로 다시 받는다).

### 배치

claunch-5cijd.7에서 다시 구성했고 claunch-5cijd.10에서 focus 카드, stack, 최근 닿은 세션 영역을 없앴다(R3). 위에서
아래로 한 열이며 순서는 고정이다.

| 영역 | 내용 |
|---|---|
| 설정 줄 | `#llm-select`. body의 첫 요소. `app.js`는 비워 두고 `settings.js`(claunch-5cijd.8)가 채운다. 기본은 한 줄(요약 생성 스위치, 요약 LLM과 캐시 상태, 대상 세션 수, 24시간 사용량과 캐시 적중률)이고, 나머지 설정(범위, 예산, 제한 시간, 고급)은 「설정」 버튼으로 펼친다. 스위치와 요약 LLM은 바꾸는 즉시 `PUT /api/ctxsum`로 저장하고, 펼친 영역은 저장 버튼으로 바꾼 필드만 보낸다. 거절 사유는 응답의 한국어 문장을 그대로 보인다. 1400×900에서 높이 약 50px이다 |
| 상단 | 「살아 있는 세션 N · 미응답 N · 마지막 활동 X」와 새로 고침. 전체 세션·묶음·요약 있는 세션·주제 판정 전·접어 둔 가지 수는 툴팁에 있다 |
| 안내 줄 | 설정이 꺼져 있으면 「요약 생성이 꺼져 있습니다. 트리와 사용한 순서는 동작하고, 새 요약만 만들어지지 않습니다.」, 요청 오류, 이동 결과 |
| 세션 트리 | 제목 「세션 트리 사용한 순서」, 보기 전환(통합, spawn, 이슈), 전체 펼치기·접기, 「종료된 가지 포함」, 트리 행 |
| 항목 패널 | 선택한 노드의 세부 내용. 오른쪽 열에 열린다. 아래 「항목 패널」 |

focus 행은 마지막으로 사용한 세션(행이 나타내는 세션 가운데 `recent_at`이 가장 큰 것)의 행이다. 「현재」 배지와 옅은
선택색 바탕으로 표시하고, 그 세션의 브리핑 한 줄을 요약 아래에 둔다(요약이 없어 브리핑을 대체 문구로 이미 쓴 행은
다시 쓰지 않는다). 페이지를 열면 지난 방문의 선택 대신 이 행이 선택된다. 그 뒤의 선택은 사용자가 옮긴다. API가 마지막
사용 순으로 늘어놓으므로 이 행은 위에서부터 내려가는 첫 경로에 있다. 1400×900에서 트리 첫 행은 스크롤 없이 보인다
(하네스 11d).

15초마다 트리를 다시 읽는다. 페이지가 보이지 않을 때와 이동 모드에서는 읽지 않는다. 응답이 직전과 같으면
다시 그리지 않는다. 보기, 조용한 가지 포함 여부, 선택한 노드는 브라우저 `localStorage`(`claunch.ctxsum.page`)에 남는다.

### 행 표시

- 요약이 없는 세션: task 첫 줄을 쓰고, 이슈 제목이 task와 다르면 그 아래에 둔다. task가 `issue: <id>` 한 줄뿐이면
  task 자리는 비고 이슈 제목을 쓴다. task와 이슈 제목이 모두 없으면 브리핑 한 줄(`briefing`)을 「브리핑」 표시와 함께
  쓰고, 그것도 없으면 최근 구간 요약의 제목, 그다음 세션 이름이다(claunch-5cijd.9 R4). 묶음 라벨도 기준 세션의 `goal`, task 첫 줄, 이슈 제목, 세션 이름 순으로 쓴다.
- 카드 머리의 이슈: id와 제목을 쓰고, 제목이 task와 같으면 id만 쓴다. 머리는 한 줄이고 긴 제목은 그 폭에서 자른다(전체는 툴팁).
- 요약이 없거나 낡은 이유(`summary_state`): 「요약 보류 · 예산 초과」, 「요약 실패 · <오류 문장>」. 설정이 켜져 있고
  둘 다 아니면 「요약 대기 중」.
- 요약: 모든 행이 같은 줄(목표, 상태, 미결)을 쓴다. 경과는 항목 패널에 있다. claunch-5cijd.7의 최근성 단계(이름의
  굵기·불투명도와 오래된 행의 줄 수 감소)는 claunch-5cijd.10에서 없앴다. 시각 글자는 「N분 전」(닿음이 없으면 「생성 N분 전」).
- 버튼(claunch-5cijd.10 R2): 모든 행의 머리 줄 끝에 「패널」(항목 패널, `o`와 같다)을, 세션 행과 세션 묶음 행에는
  「세션 창」(`Shift+O`와 같다)을 더 둔다. 하위 세션 행도 같다. 버튼은 이름 줄보다 높지 않아 행 높이를 늘리지 않는다.
  「패널」을 누르면 그 행이 선택된다.
- 주황 왼쪽 선: 사람의 응답을 기다리는 항목(미응답 질문이 있음)에만 둔다.
- 빈도: 최근 3일 닿음 수(`touches`)를 막대 1~4개로 표시한다(1회 이상 1, 4회 이상 2, 10회 이상 3, 25회 이상 4).
  툴팁은 「최근 닿은 정도: <응답 생성 시각> 기준 최근 3일 동안 닿은 횟수 N회」다.
- 배지: 「작업 중」, 「종료」, 「현재」(focus 행), 「미응답 N」, 묶음의 「살아 있음 N / 전체 M」만 글자로 둔다. 배치 규칙(`via`) 등
  내부 상태는 툴팁에 있다.
- 오류 코드는 한국어 문장으로 바꾼다(`not_enough_members`, `llm_not_configured`, `budget_exceeded`, `summaries_off`,
  `unparsable`).

### 트리 표시 규칙

- 조용한 가지: 기본 요청은 `quiet=0`이다. 제외된 세션 수는 「종료된 가지 포함」 옆과 해당 묶음의 배지(`quiet.sessions`)에
  표시한다. 켜면 `quiet=1`로 다시 읽는다.
- 자식이 하나 남은 묶음: 조용한 자식이 제외되어 자식이 하나만 남은 묶음(`quiet`가 있는 묶음)은 API가 합치지
  않는다. 화면은 그 묶음과 자식을 한 줄로 표시하고(`묶음 라벨 › 자식`), 제외된 수 배지를 그 줄에 둔다. API가 이미
  합친 노드(`merged`)도 같은 형식이다. 기준 세션 이름만 되풀이하는 묶음 라벨과, 라벨이 그 세션의 task나 `goal`과 같은
  묶음은 생략한다. 묶음 자신이 접힌 가지(`pruned`)이면 합치지 않고 접힌 묶음으로 표시한다.
- 세션 묶음(`g:session:X`): 묶음 행이 기준 세션 X를 표시한다. 행에는 X의 이름, 이슈, 배지, 누적 요약과 묶음의
  「살아 있음 N / 전체 M」, 묶음 요약 토글을 두고, X는 자식 행에서 빠진다(`data-host="s:X"`). 이 행에서 `o`·`Shift+O`·
  `m`은 X를 대상으로 하고, `s:X`를 선택하면 이 행이 선택된다. 접힌 묶음은 자식이 없으므로 이 규칙을 적용하지 않는다.
- 접힌 가지(`pruned`): 접힌 상태로 표시한다. 펼치면 `prune=0` 응답을 한 번 읽어 그 노드의 자식을 표시한다.
  「전체 펼치기」는 `prune=0`으로 다시 읽고 모든 가지를 펼친다. 「전체 접기」는 기본 응답으로 돌아가 자식이 있는 가지를 모두 접는다.
- 행 수 상한: 300행. 넘는 행은 「나머지 N행 중 300행 더 표시」 버튼으로 이어 그린다. 근거: 실제 세션 기록 4,453건에서
  기본 응답의 트리는 66행이고, `quiet=1`의 최상위는 1,202개다. 상한은 기본 보기가 닿지 않고 전체를 펼친 보기만 자르는
  값으로 정했다. 그리기 시간은 재지 않았다.
- 주의 표시: focus 행은 「현재」 배지로 표시한다. 종료된 세션(`ended`)은 흐리게 표시한다.
- 묶음 요약: 저장된 요약(`summary`)이 있으면 묶음 줄을 펼칠 때 그대로 표시한다. 없으면 설정이 켜져 있고 요약이 있는
  자식이 2개 이상(`summarized >= 2`)일 때만 「공통 요약 만들기」 토글을 두고, 펼칠 때 한 번 `POST /api/ctxsum/tree/bundles`를
  보낸다(LLM 호출). `stale`이면 「다시 요약」 버튼이 `force`로 다시 보낸다. 페이지를 읽는 것만으로는 이 요청을 보내지 않는다.

### 키

| 키 | 동작 |
|---|---|
| `↑` `↓` (`k` `j`) | 선택 이동 |
| `←` `→` | 접기, 펼치기. 접힌 노드에서 `←`는 부모로 이동 |
| `e` `c` | 전체 펼치기, 전체 접기 |
| `o` | 항목 패널을 연다. 세션 노드와 세션 묶음 행이면 그 세션의 패널을 열고 `POST /api/ctxsum/touch`에 `kind: "panel"`을 보낸다. 그 밖의 묶음 노드는 닿음을 보내지 않는다 |
| `Shift+O` | 세션 창을 연다. `kind: "open"`을 보낸다. 묶음 노드에서는 그 묶음의 `anchor` 세션을 연다 |
| `m` | 이동 모드(통합 보기 전용) |
| `Esc` | 세션 창, 이동 모드, 항목 패널 순서로 하나씩 닫는다 |

### 항목 패널

세션 노드: 누적 요약(목표, 상태, 진행, 미결), 미응답 질문, 구간 목록을 표시한다. 가장 최근 구간은 열린 상태로
표시하고, 구간을 열면 `GET .../segments/{id}`로 요약과 그 구간의 사건을 읽는다. 사건의 id는 링크이고 누르면 세션 창이
그 사건의 종류에 맞는 자리로 열린다. 링크의 주소는 대시보드의 세션 페이지(`#/s/<name>?pane=&item=`)이므로
Ctrl/Cmd+클릭과 가운데 클릭은 그 페이지를 새 탭에서 연다(claunch-5cijd.29).

| 사건 종류 | 세션 창이 여는 자리 |
|---|---|
| `qa` | QA 패널의 그 질문 |
| `thread`, `thread_ask` | 스레드 패널의 그 스레드(`container`) |
| `plan` | plan 패널 |
| `gate` | 런 패널 |

`gate` 사건 행에는 런의 작업 디렉터리가 없으므로 런 페이지(`#/wf/...`) 주소를 만들 수 없다. 그래서 세션 창의 런
패널까지만 연다.

묶음 노드: 라벨, 종류, 세션 수, 묶음 요약(공통점, 차이점)을 표시한다.

### 세션 창

타임라인 페이지의 세션 창과 같은 방식이다. 대시보드를 iframe으로 한 번 띄워 두고(`#/s/<세션>`), 열 때 그 세션의
패널 배치를 넘기고 닫을 때 대시보드의 `localStorage` 값을 되돌린다. 창 안의 대시보드는 탭 목록
(`claunch_session_tabs:<경로>`)을 쓰지 않는다: 창을 열기만 해도 탭이 생기지 않게 하려는 것이다. 코드는 타임라인
페이지에서 옮겨 온 사본이다.

claunch-5cijd.10 R1에서 두 버튼을 고쳤다(`timeline/app.js`도 같은 구조라 함께 고쳤다).

- 📌(pin): 창 안의 누름은 `claunch_session_pins:<경로>`에 쓰인다(막지 않는 키다). 바깥 대시보드는 이 목록을 로드할 때만
  읽고 있어서 탭이 서지 않았고, 다음에 자기 목록을 쓸 때 창에서 더한 pin을 지웠다. 대시보드(`app.js`)가 그 키의
  `storage` 이벤트를 받아 목록을 다시 읽고 탭 막대를 그린다. 그래서 pin은 곧바로 바깥 탭 막대에 서고, 창을 닫은 뒤와
  새로 고친 뒤에도 남는다. pin된 탭 항목은 바깥 대시보드가 자기 목록에 더한다.
- ⇱(카드로 이동): 창 안의 rail은 숨겨져 있어(`FRAME_STYLE`) 그 안에서 카드를 찾으면 보이는 것이 없었다. 페이지가 창
  문서의 `#term-goto` 누름을 capture 단계에서 받아 창을 닫고, 페이지를 넣은 대시보드의
  `gotoSessionCardFromHeader(<세션>)`(인자를 받으면 그 세션의 카드를 찾는다)를 부른다. 페이지를 대시보드 밖에서 직접
  열었으면 대시보드의 `#/s/<세션>`으로 간다(도착 때 그 카드를 보여 준다).

### 이동 모드

통합 보기에서 세션 노드(세션 묶음 행은 그 기준 세션)와 `g:topic:`·`g:user:`·`g:issue:` 묶음을 옮긴다. `m`으로 시작하고, 대상 노드를 선택한 뒤
`Enter`를 누르면 `POST /api/ctxsum/tree/move`에 `{node, parent}`를 보낸다. 상단 막대의 「최상위로」는 `parent: "root"`,
이름을 적고 「새 묶음으로」를 누르면 `{node, new_group}`을 보낸다. 서버가 거절한 이동(순환 등)은 그 문구를 상태 줄에
표시한다. spawn·이슈 보기는 계산된 보기이므로 이동 모드가 없다.

### 기능이 꺼져 있을 때와 빈 원장

- `enabled`가 거짓이면 안내 줄에 위 문구를 표시한다. 배치·닿음은 패스가 계속 계산하므로(「패스」 절) 사용한 순서와
  spawn·이슈 구조는 그대로 나온다.
- 빈 원장에서는 닿음이 없으므로 정렬은 세션 기록의 입력·방문 시각과 생성 시각을 쓰고, 활동 시각이 오래되지 않은 가지와
  시각을 모르는 가지는 접지 않는다. 살아 있는 세션의 가지는 첫 화면에서 펼쳐져 있다.
- 세션이 하나도 없으면 트리 자리에 안내 문구를 표시한다.

### 측정

`tests/web/ctxsumpage_browser.cjs`(`BROWSER_CHECKS`)가 고정 응답 서버로 영역 순서와 `#llm-select`, stack·최근순·focus
카드가 없음과 stack을 읽지 않음, focus 행(열 때 선택, 「현재」, 브리핑 줄), 모든 행의 버튼과 머리 줄 높이, 버튼으로 쓴
하위 세션의 묶음 행이 맨 위로 오는 것과 세 세션의 사용 순서, 대체 문구, 요약 상태 문구, 주황 선의 대상, 1400×900 첫 화면의
트리 첫 행, 세션 묶음 행의 기준 세션 표시, 묶음 토글 조건, 한 줄 표시, 조용한 가지 전환, 접힌 가지, 전체 펼치기·접기,
묶음 요약 요청 시점, 보기 전환, `o`와 `Shift+O`의 닿음 종류, 사건 링크, 이동, 꺼짐·빈 원장 표시를 잰다. 고정 응답
서버는 API와 같은 순서 규칙으로 트리를 늘어놓는다. 순서 규칙 자체는 `tests/test_ctxsum_tree.py`가 잰다.
`tests/web/ctxsumwin_browser.cjs`(`BROWSER_CHECKS`)는 실제 대시보드(`index.html`, `app.js`)를 두 층으로 띄워 세션 창의
pin과 ⇱를 잰다: 창을 열기만 해서는 탭이 생기지 않고, 창 안의 pin은 바깥 탭 막대에 곧바로 서고 창을 닫은 뒤와 새로 고친
뒤에도 남으며, 창 안의 ⇱는 창을 닫고 바깥 rail에서 그 카드를 보이게 한다.
대시보드 등록은 `tests/test_web_topology.py::test_context_tree_page_is_registered`가 잰다.

## HTTP

모든 라우트는 데몬의 Bearer 인증을 거친다.

| 라우트 | 내용 |
|---|---|
| `GET /api/ctxsum` | 설정(`settings`: 정책 값, Jev 키 유무와 출처, `llm:` 설정 유무), 세션별 커서(`sessions`), 24시간 지출(`budget`: `limit_tokens`, `jev_limit_tokens`, `jev_share`, `window`, `used_tokens`, `calls`, `by_kind`, `exceeded`, `jev_exceeded`, `cache`), 요약 대상 세션 수(`targets`: `scope`, `live`, `sessions`, `pending`). `settings`는 `enabled_at`과 요약 preset 필드(`llm_preset`, `llm_preset_missing`, `llm_resolved_preset`, `llm_provider`, `llm_profile`, `llm_presets`)를 싣는다. `llm_presets`에는 키가 없다 |
| `PUT /api/ctxsum` | 설정 부분 변경: `enabled`, `segment_max_chars`, `segment_max_exchanges`, `segment_max_age`, `segment_idle`, `segment_idle_min_chars`, `exchange_max_chars`, `jev_min_confidence`, `jev_max_chars`, `jev_boundary`, `summary_length`, `jev_model`, 3단계의 `tree_prune_after`, `stack_max`, `tree_bundle_min_interval`, `tree_topic_ratio`, `tree_topic_candidates`, 범위와 예산의 `scope`, `scope_sessions`(문자열 목록), `jev_openers`, `budget_tokens`, `budget_jev_share`, 요약 호출 제한 시간 `llm_timeout`(10~1800초), 요약 preset `llm_preset`(저장된 preset id, 빈 문자열은 briefing 설정), 첫 읽기 범위 `backfill`(`none`·`tail`). `enabled`는 true·false만 받는다. 거절 사유는 400 응답의 `error`에 한국어 문장으로 온다. 필드 하나라도 거절되면 아무것도 쓰지 않고, 받은 필드는 설정 파일을 한 번 읽고 한 번 써서 반영한다(`store.update`). 3단계 값은 `settings.tree`로 읽는다 |
| `GET /api/ctxsum/sessions/{name}` | 커서, 최신 누적 요약, 구간 목록(요약 `title`, `summarized`, 사건 수 `events`), 사건(`events`: 최신 200건, 시간순), 미응답 질문(`unanswered`) |
| `GET /api/ctxsum/sessions/{name}/segments/{id}` | 구간, 구간 요약, 교환 목록, 그 구간의 사건(`events`) |
| `GET /api/ctxsum/sessions/{name}/events?kind=&unanswered=1&limit=` | 사건 목록(`events`)과 미응답 수(`unanswered`). `kind`는 위 다섯 값, `unanswered=1`이면 미응답 질문만. 모르는 `kind`와 숫자가 아닌 `limit`은 400 |
| `GET /api/ctxsum/sessions/{name}/judgments?limit=` | 판정 기록(최신순, 기본 50, 최대 500) |
| `POST /api/ctxsum/sessions/{name}/refresh` | 수동 1회 갱신. 본문 `{"close": true}`면 열린 구간을 `manual`로 닫고 요약한다. 설정 `ctxsum`이 꺼져 있어도 동작하고 `ctxsum_scope`를 적용하지 않는다(예산은 적용한다) |

## 설정

`ctxsum`(기본 `false`)이 켜져 있을 때만 시계가 턴 종료를 처리한다. 모든 키는 매 패스마다 다시 읽으므로
데몬 재기동 없이 반영된다(`cli_sessions._LIVE_KEYS`). 키와 기본값은 위 표와 `store.DAEMON_DEFAULTS`의
`ctxsum` 주석에 있다. 라우트와 시계는 데몬이 새 코드로 기동한 뒤에 존재한다.

## 비용

호출은 다섯 종류다. 지출은 호출이 답을 받을 때마다 원장의 `spend` 테이블에 한 행으로 기록된다.

| 종류 (`spend.kind`) | 단계 | 호출 대상 | 발생 시점 |
|---|---|---|---|
| `jev_segment` | 1 | Jev | 턴 종료, `ctxsum_jev_openers`의 대상 교환마다 1회 |
| `segment` | 1 | `llm:` 백엔드 | 구간이 닫힐 때 1회 |
| `session` | 1 | `llm:` 백엔드 | 구간 요약 뒤 1회 |
| `jev_topic` | 3 | Jev | 미배치 세션 하나에 후보 묶음 수만큼(최대 12회) |
| `bundle` | 3 | `llm:` 백엔드 | 묶음 하나에 `ctxsum_tree_bundle_min_interval`당 1회 이하 |

2단계(사건 수집)는 호출이 없다.

### 요청 구성과 프롬프트 캐시

요약 호출 세 종류(`segment`, `session`, `bundle`)는 요청을 두 메시지로 보낸다(claunch-5cijd.8).

| 메시지 | 내용 | 호출 사이의 변화 |
|---|---|---|
| `system` | 지시문: 작업 설명, 규칙(`_RULES`, 사건 규칙), 출력 형식 | 요약 길이(`ctxsum_summary_length`)가 같으면 바이트가 같다 |
| `user` | `segment`: 세션 목표, 구간. `session`: 이전 누적 요약, 새 구간 요약. `bundle`: 묶음 이름과 구성원 | 호출마다 다르다. 덜 바뀌는 부분을 앞에 둔다 |

- 구간 요약의 지시문은 사건이 없는 구간에도 사건 규칙을 싣는다. 사건 유무로 지시문이 갈리면 두 종류의 접두부가 생긴다.
  `## 사건` 절은 사건이 있는 구간의 `user` 메시지에만 들어간다.
- `tests/test_ctxsum.py`의 `test_every_summary_call_opens_with_the_same_instructions`와
  `test_the_instructions_depend_only_on_the_length`가 접두부의 바이트 동일성을 검사한다.
- 기록: `spend.prompt_tokens`·`spend.cached_tokens`(`ctxsum_store.cache_of`), 구간·누적·묶음 요약 행의 `usage`에 같은 두 값.
  `GET /api/ctxsum`의 `budget.cache`는 24시간의 `calls`, `reported_calls`(두 값을 모두 보고한 호출 수), `prompt_tokens`,
  `cached_tokens`, `hit_ratio`(`cached_tokens ÷ prompt_tokens`)와 종류별 값(`by_kind`)이다. 보고한 호출이 없으면
  `hit_ratio`는 `null`이다(모름). 0은 보고된 적중이 0이라는 뜻이다.

| provider 형식 | 입력 토큰 | 캐시 읽기 토큰 | 캐시 동작 | 확인 정도 |
|---|---|---|---|---|
| Anthropic Messages | `input_tokens + cache_read_input_tokens + cache_creation_input_tokens` | `cache_read_input_tokens` | `cache_control` 표시가 있어야 저장한다. 이 기능은 표시를 보내지 않는다(요청은 OpenAI 호환 chat/completions) | 미확인 |
| OpenAI 호환 (`prompt_tokens_details.cached_tokens`) | `prompt_tokens` | `prompt_tokens_details.cached_tokens` | 자동 접두부 캐시 | opengateway(`deepseek/deepseek-v4.1-flash-eco`)에서 실측. 256 토큰 단위로 적중했다(아래 측정) |
| DeepSeek 직접 (`prompt_cache_hit_tokens`) | `prompt_tokens` | `prompt_cache_hit_tokens` | 자동 접두부 캐시 | 미확인 |
| 그 밖 (usage에 캐시 필드 없음) | `prompt_tokens` | 기록하지 않음(NULL) | 미확인 | 미확인 |

`settings.llm_cache`와 `settings.llm_presets[].cache`는 백엔드마다 위 표를 세 값으로 줄여 싣는다(`ctxsum.cache_state`).
설정 영역의 요약 LLM 선택 자리가 이 값을 보인다.

| 값 | 표시 | 조건 |
|---|---|---|
| `measured` | 자동 캐시 실측 | provider 이름 또는 endpoint에 `ctxsum.CACHE_MEASURED_PROVIDERS`의 이름이 있음(지금은 `opengateway`) |
| `no_marker` | 캐시 표시 미전송 | provider·endpoint에 `anthropic`이 있거나 모델이 `claude`로 시작함. 요약 호출은 `cache_control`을 보내지 않으므로 캐시가 적용되지 않는다 |
| `unknown` | 미확인 | 그 밖 |

### 요약 전용 LLM preset (`ctxsum_llm_preset`)

- 값: 설정 페이지 LLM 카드에 저장된 preset의 id(`llm.presets[].id`). 빈 문자열(기본)이면 briefing과 같은 백엔드
  (`llm.preset`이 가리키는 preset, 없으면 `llm:` 블록)를 쓴다. 해석은 `briefing.llm_config(preset=...)`이고
  `ctxsum_tree.llm_for`가 요약 호출 세 종류에 적용한다.
- 저장된 preset에 없는 id(삭제된 preset)는 briefing 설정으로 돌아가고, `settings.llm_preset_missing`이 `true`가 된다.
  `PUT`은 저장된 preset에 없는 id를 400으로 거절한다.
- 바꾼 값은 다음 호출부터 적용된다. 이미 기록된 요약 행은 그 호출이 쓴 `provider`·`model`을 그대로 둔다.
- Jev 모델은 이 값과 별도로 `jev_model_ctxsum`이 정한다. 두 호출 계열은 백엔드가 다르므로(Jev는 jev 모듈의 키) 한 값으로 합치지 않았다.

### 첫 읽기 범위 (`ctxsum_backfill`)

커서가 없는 세션을 처음 읽을 때의 시작 위치다. 커서가 있는 세션은 이 값과 관계없이 커서부터 읽는다.

| 값 | 시작 위치 |
|---|---|
| `none` (기본) | 기능을 켠 시각(`tree_state.enabled_at`) 이후에 기록된 첫 레코드. 시각을 읽을 수 있는 레코드가 없으면 transcript의 끝 |
| `tail` | transcript의 마지막 300개 레코드(이 값을 도입하기 전의 동작) |

- `enabled_at`은 `PUT /api/ctxsum`이 기능을 켤 때 쓰고 끌 때 지운다. `claunch daemon config`처럼 PUT을 거치지 않고 켠
  경우에는 처음으로 그 값이 필요한 읽기가 그 시각을 쓴다. 그 읽기를 일으킨 턴은 요약에 들어가지 않는다.
- PUT을 거치지 않고 끈 경우에는 데몬의 주기 점검(`ContextSummaryClock.tick`)이 꺼진 상태를 처음 관측할 때
  `enabled_at`을 지운다. 그래서 다시 켠 뒤의 첫 읽기는 다시 켠 시각 이후부터다. 점검 주기보다 짧은 사이에 껐다가 다시
  켜면 꺼진 상태가 관측되지 않아 이전 시각이 남는다.
- 시작 위치를 transcript의 끝이 아니라 시각으로 정한다. 기능을 켠 뒤에 시작한 세션은 첫 턴이 끝난 뒤에 처음 읽히므로,
  끝에서 시작하면 그 첫 턴이 빠진다.
- 수동 갱신(`POST .../refresh`)은 이 값과 관계없이 마지막 300개 레코드를 읽는다.
- 기능을 껐다가 다시 켜면 커서가 있는 세션은 그 커서부터 읽으므로 꺼져 있던 기간의 교환도 읽는다.

### 요약 대상 범위 (`ctxsum_scope`)

| 값 | 읽는 세션 |
|---|---|
| `all` (기본) | 모든 세션 |
| `listed` | `ctxsum_scope_sessions`에 이름이 있는 세션. 목록이 비어 있으면 0개 |
| `user_origin` | `opener`가 `user`인 교환이 원장에 있거나 새로 읽은 범위에 있는 세션 |

- 범위 밖 세션은 읽지 않고 `cursors.skip_reason`에 `out_of_scope:not_listed` 또는 `out_of_scope:no_user_exchange`를
  남긴다. 커서의 위치(`next_seq`)는 바꾸지 않으므로 범위에 들어온 뒤에는 마지막으로 저장한 위치부터 읽는다.
- `user_origin`의 판정은 transcript를 읽되 호출은 하지 않는다. 읽은 위치는 `tree_state`의 `scope_scan:<세션>`에 두고
  다음 패스는 그 뒤만 읽는다. 사용자가 준 오프닝 태스크는 `user` 교환이다. 부모 세션이 준 태스크와 mesh·cflow·notice
  전달만 있는 세션은 범위 밖이다. 기능을 세션 도중에 켜면 첫 판정은 `ctxsum_backfill`이 정한 범위만 본다.
- 수동 갱신(`POST /api/ctxsum/sessions/{name}/refresh`)은 범위를 적용하지 않는다.
- 범위 밖 세션은 누적 요약이 없으므로 3단계 묶음 요약의 입력에서도 빠진다.
- 범위 밖 세션은 사건 수집(2단계)도 실행하지 않는다.

### Jev 구간 판정의 대상 (`ctxsum_jev_openers`)

| 값 | Jev에 묻는 교환 |
|---|---|
| `person` (기본) | `opener`가 `user`인 교환, 그리고 thread·qa·plan 전달이 연 교환 |
| `user` | `opener`가 `user`인 교환 |
| `all` | 모든 교환 |

대상이 아닌 교환(mesh, cflow, notice, 하네스 입력만으로 열린 교환)은 `noise`로 표시하지 않고 열린 구간에 넣는다.
판정 기록은 `judge = rule`, `reason = machine_opener`다. 그 구간은 다음 대상 교환의 Jev 판정이나 상한으로 닫힌다.
여러 전달이 한 교환을 열었으면 그 가운데 하나라도 thread·qa·plan이면 대상이다.

### 24시간 예산 (`ctxsum_budget_tokens`, `ctxsum_budget_jev_share`)

- 집계: 지금부터 86400초 이전까지의 `spend.tokens` 합. 다섯 종류가 한 예산을 쓴다. megathread의 Jev 예산
  (`megathread_jev_budget_tokens`)과는 별도다.
- 토큰 수: 응답의 usage가 보고한 값의 합(입력, 출력, 캐시 읽기·쓰기). usage가 없으면 프롬프트 글자 수 ÷ 3에
  보고된 출력 토큰을 더한 추정값을 쓰고 `estimated = 1`로 표시한다.
- 답을 받지 못한 호출(오류, 타임아웃)은 기록하지 않는다. 그 호출의 과금 여부는 백엔드에 따라 다르므로 집계는
  실제 과금보다 작을 수 있다.
- `ctxsum_budget_tokens`(기본 5,000,000)가 0이면 상한이 없다. `ctxsum_budget_jev_share`(기본 0.8)는 Jev 호출을
  멈추는 지점의 비율이다.

| 종류 | 멈추는 조건 | 초과 동작 | 회복 |
|---|---|---|---|
| `jev_segment` | 합 ≥ 예산 × `jev_share` | 묻지 않고 교환을 `continue`로 넣는다(`judge = fallback`, `reason = budget`). 구간은 상한으로만 닫힌다 | 다음 턴 종료부터 자동 |
| `jev_topic` | 합 ≥ 예산 × `jev_share` | 후보가 있는 세션의 판정을 시작하지 않는다. 세션은 `via: "pending"`으로 남는다 | 다음 트리 패스(15초)부터 자동 |
| `segment`, `session` | 합 ≥ 예산 | 호출하지 않는다. 구간은 `closed` 상태로 남고 실패 행을 쓰지 않는다. `tree_state`에 `summary_deferred:<세션>`을 둔다 | 시계가 60초마다 보류된 세션을 2개까지 다시 요약한다. 그 세션의 다음 구간이 닫힐 때도 밀린 구간부터 요약한다 |
| `bundle` | 합 ≥ 예산 | 쓰지 않는다. 시도 행이 없으므로 간격 제한에 걸리지 않는다. 요청 API는 429(`budget_exceeded`) | 다음 트리 패스부터 자동 |

### 요약 호출 제한 시간 (`ctxsum_llm_timeout`)

- 대상: `llm:` 백엔드를 쓰는 요약 호출 세 종류(`segment`, `session`, `bundle`). Jev 호출 두 종류는 대상이 아니다.
- 값: 호출 1회의 제한 시간(초). 기본 180, 허용 범위 10~1800. 범위 밖의 설정값은 범위 끝으로 맞추고, 숫자로 읽을 수
  없는 값은 기본값으로 읽는다. `PUT /api/ctxsum`의 `llm_timeout`은 범위 밖 값을 400으로 거절한다.
- briefing 카드의 제한 시간(`briefing.LLM_TIMEOUT`, 60초)과 별도다. briefing의 다른 호출자는 60초를 그대로 쓴다.
- 제한 시간을 넘긴 호출은 실패 행으로 기록되고 오류 문구는 `llm call timed out after <초>s`다. 연결 실패 같은 다른
  전송 오류는 `llm call failed: <원인>`이다. 실패 행의 재시도 규칙은 다른 실패와 같다.
- 근거(claunch-5cijd.6): 누적 요약 호출 5회 중 3회가 60초에서 끊겼다. 성공한 2회의 출력은 3,362 토큰과 5,958
  토큰이었다. 다른 모델에서의 소요 시간은 확인하지 않았다.

- Jev가 요약보다 먼저 멈춘다. 예산의 나머지(기본 20%)는 이미 열려 있는 구간의 요약에 쓰인다.
- 검사는 호출 직전에 한다. 한 호출의 토큰만큼 예산을 넘을 수 있다.
- 예산 초과는 교환 저장, 구간을 닫는 상한, 사건 수집을 멈추지 않는다. 보류된 요약의 입력은 원장에 남는다.
- `GET /api/ctxsum`의 `budget`이 현재 합, 종류별 호출 수와 토큰, `exceeded`, `jev_exceeded`를 싣는다.

### 프롬프트 캐시 5분과의 관계

- idle 상한(`ctxsum_segment_idle`, 300초)은 요약 대상 세션의 프롬프트 캐시 만료에 맞춘 값이다(「구간이 닫히는 조건」).
  이 값은 구간이 닫히는 빈도를 정하고, 구간 하나가 닫히면 요약 호출이 2회 발생한다. 값을 올리면 구간 수와 요약
  호출 수가 줄고 구간 하나의 입력이 커진다(`ctxsum_segment_max_chars`가 상한).
- 예산 초과는 구간이 닫히는 시점을 바꾸지 않는다. idle 상한은 그대로 적용되고 요약만 보류된다.
- 요약 호출에서 캐시가 덮을 수 있는 부분은 지시문(`system`)뿐이다. 구간 요약의 입력은 구간마다 다르고, 누적 요약의
  입력은 개정마다 바뀐다. 예산은 캐시 읽기 토큰도 같은 값으로 센다.
- provider 캐시의 유지 시간은 이 기능의 idle 상한과 관계가 없다. 요약 호출은 구간이 닫힐 때 일어나고, 같은 종류의 다음
  호출은 어느 세션이든 다음 구간이 닫힐 때다. 세션이 여럿이면 호출 간격이 짧아져 적중 기회가 늘어난다. 그 관계는 측정하지 않았다.
- Jev 호출은 `segment_so_far`가 교환마다 바뀌는 단발 호출이다.

### 측정

2026-11-16, 세션 1개(s7341)의 transcript 사본(4.7MB, 교환 27건: user 1, thread 7, plan 2, mesh 9, cflow 4, notice 3,
harness 1)을 교환 하나씩 늘려 가며 턴 종료 패스를 27회 실행했다. 격리 홈(`tools/isolated_home.py`)과 scratch 원장을
썼고, Jev 모델은 `jev-latest`, 요약 백엔드는 실제 설정의 `llm:` 백엔드다. 1단계만 측정했다(3단계 호출은 측정하지 않았다).

| `ctxsum_jev_openers` | `jev_segment` | `segment` | `session` | 합계 |
|---|---|---|---|---|
| `person` | 10회, 19,271 토큰 | 3회, 22,373 토큰 | 2회, 11,298 토큰 | 15회, 52,942 토큰 |
| `all` | 27회, 52,498 토큰 | 3회, 20,195 토큰 | 2회, 9,072 토큰 | 32회, 81,765 토큰 |

- 모든 행이 usage 보고값이다(`estimated = 0`).
- Jev 호출 1회는 평균 1,927~1,944 토큰, 구간 요약 1회는 평균 6,732~7,458 토큰, 누적 요약 1회는 평균 4,536~5,649 토큰이다.
- `person`은 `all`보다 Jev 호출이 17회 적고 합계 토큰이 35% 적다.
- 두 설정 모두 Jev의 판정 27건(person은 10건)이 전부 `continue`였고, 구간 3개는 `exchange_cap` 2회와 마지막 `manual`
  1회로 닫혔다. 이 transcript에서 두 설정의 구간 경계는 같다.
- 누적 요약 호출 일부가 두 설정 모두 실패했다(`llm call failed: `, 오류 문구 없음). 원인은 60초 제한 시간
  (`briefing.LLM_TIMEOUT`) 초과다. 실패 행의 기록 시각이 직전 기록보다 60.2~60.7초 뒤다(claunch-5cijd.4 REVIEW).
  실패한 호출은 위 표에 없으므로 실제 지출은 표보다 크다. 이 측정 뒤 claunch-5cijd.6이 요약 호출의 제한 시간을
  `ctxsum_llm_timeout`(기본 180초)으로 분리하고 오류 문구를 `llm call timed out after <초>s`로 바꿨다. 이 표는
  변경 전 측정이다.
- 기본 예산 5,000,000 토큰은 `person` 설정에서 이 세션(교환 27건, 52,942 토큰) 약 94개 분량이다. 교환당 평균은
  약 1,960 토큰이다.

### 측정: 프롬프트 캐시 적중 (claunch-5cijd.8)

2026-11-16, 격리 홈(`tools/isolated_home.py`)에서 실제 briefing 백엔드(opengateway, `deepseek/deepseek-v4.1-flash-eco`)로
같은 종류의 호출을 5회 연속 보냈다. 입력은 합성 교환 3개(구간마다 내용이 다름)이고, 「전」은 master의 구성(`user` 메시지 하나),
「후」는 위의 두 메시지 구성이다. 지시문 길이는 구간 요약 529자, 누적 요약 354자다.

| 구성 | 종류 | 적중 호출 | 호출당 입력 토큰 | 입력 토큰 합 | 캐시 읽기 토큰 합 | 적중률 |
|---|---|---|---|---|---|---|
| 전 | `segment` | 1/5 | 1,928 | 9,640 | 256 | 0.027 |
| 전 | `session` | 3/5 | 379~410 | 1,971 | 768 | 0.390 |
| 후 | `segment` | 2/5 | 2,005 | 10,025 | 512 | 0.051 |
| 후 | `session` | 3/5 | 379~410 | 1,971 | 768 | 0.390 |

- 적중은 매번 256 토큰이었다. 지시문이 512 토큰보다 짧아 한 단위만 덮인다.
- 같은 접두부의 연속 호출에서도 적중 여부가 호출마다 달랐다. 원인 미상.
- 두 구성의 차이는 5회 표본에서 구별 가능한 범위 이하다. master의 구성도 지시문이 앞에 있었으므로 접두부의 길이는 거의 같다.
  「후」 구성의 이점은 사건 유무와 세션 목표가 접두부를 바꾸지 않는다는 점이다.
- 「후」의 구간 요약 입력이 77 토큰 많은 것은 사건 규칙을 항상 싣기 때문이다.
- 두 종류 모두 호출 사이에 공유되는 접두부는 지시문뿐이다. `segment` 호출의 입력은 구간마다 겹치지 않는다. `session` 호출의
  입력은 이전 누적 요약으로 시작하지만, 그 요약은 호출마다 다시 쓰이므로 다음 호출의 입력은 직전 호출의 출력으로 시작한다.
  직전 호출의 입력과 같은 접두부가 아니다. 지시문은 512 토큰보다 짧아 256 토큰 한 단위만 캐시된다. 그래서 비용을 정하는 값은
  캐시 적중률보다 호출당 입력 토큰과 호출 수다. `session`의 적중률이 높게 보이는 것은 입력 전체가 작아 지시문의 비중이 크기 때문이다.
- append-only 구성(이전 구간을 앞에 두고 새 구간을 뒤에 붙이는 대화형 요청)은 채택하지 않았다. 캐시 읽기 토큰도 예산에서 같은
  값으로 세므로 입력이 커지는 만큼 예산 소모가 늘고, 이 백엔드의 캐시 할인율은 확인하지 않았다.
- 호출 수를 줄이는 방법: 구간이 닫힐 때의 2회(`segment`, `session`)를 1회로 합치면 지시문이 하나로 줄지만 두 출력 형식이 한
  응답에 섞여 실패 처리와 재시도 단위가 바뀐다. 이 회차에서는 구현하지 않았다. idle 상한과 `ctxsum_segment_max_exchanges`를
  올리면 구간 수가 줄어 호출 수가 준다(「프롬프트 캐시 5분과의 관계」).

## 제약

- 오프닝 태스크는 그 전달이 읽은 범위 안에 있을 때만 교환에 들어간다. 기능을 세션 도중에 켜면 첫 읽기는
  `ctxsum_backfill`이 정하므로(기본 `none`: 켠 뒤의 기록만), 그보다 앞에 있는 오프닝 태스크는 요약에 들어가지 않는다.
- `SessionDef.task`가 비어 있거나 전달된 문구와 첫 줄이 다르면 오프닝 전달은 일반 전달로 처리된다.
- 기계 전달(mesh, notice, cflow)도 교환을 연다. 실측한 세션 하나에서 교환 25개 가운데 `opener`가 `user`인 교환은
  1개였다. 범위 설정과 호출 예산은 「비용」 절에 있다.

## 주의 사건 로그 (claunch-5cijd.11)

주의 경로 복기 화면의 1단계다. 사람의 주의가 옮겨 간 순간을 시각순으로 추가만 하는 로그에 모은다. 화면은 만들지 않는다(렌더링 .12, 상호작용 .13).

### 저장

- 위치: `daemon_dir()/attention.sqlite`. ctxsum 원장(`ctxsum.sqlite`) 옆의 별도 파일이다. 코드는 `src/claude_launcher/daemon/attention_log.py`다.
- 테이블 `events` 하나. 행은 `{at, kind, session, pane, ref, refs, src}`이고, 합류 행의 중복을 막는 `key`(UNIQUE, 대시보드 행은 NULL)와 `created_at`이 붙는다.
- 추가 전용이다. 트리거가 `UPDATE`와 `DELETE`를 거절한다. 이미 쓴 행은 고치지 않는다.

| 열 | 내용 |
|---|---|
| `at` | 일어난 시각(epoch 초). 대시보드 사건은 브라우저 시계, 합류 사건은 원본 기록의 시각. 데몬 시계와 1시간 넘게 차이 나면 데몬 시각으로 쓴다 |
| `kind` | 아래 표의 값 |
| `session` | 관련 세션 이름. 없으면 빈 문자열 |
| `pane` | 사건이 난 화면 부분이나 원본: `terminal`, `log`, `canvas`, 패널 종류(`run`, `plan`, `threads`, `qa` 등), 알림 출처, timeline 원본(`gate`, `qa`, `thread` 등), `session` |
| `ref` | 대상 id. 보낸 쪽이 정한다: `s:<세션>`, `<패널>:<세션>`, 알림의 sync 키, timeline 사건 키 |
| `refs` | 데몬이 채우는 관련 id 목록: `issue:<id>`, `parent:<세션>`, timeline 응답은 `by:<closer>`. 대시보드는 보내지 않는다(보내면 400) |
| `src` | `dashboard`, `terminal`, `timeline`, `daemon` |

### 사건 종류

코드의 정본은 `attention_log.ATTN_KINDS` 하나다. 이 표와 그 상수가 같은지는 `tests/test_attention_log.py`가 확인한다.

| kind | src | 기록하는 것 |
|---|---|---|
| `session.open` | dashboard | 세션 페이지(카드 상세)를 열었다 |
| `session.focus` | dashboard | 열려 있던 세션 페이지의 터미널에 포커스가 들어왔다 |
| `tile.focus` | dashboard | canvas 타일에 키보드 포커스가 들어왔다 |
| `tile.click` | dashboard | canvas 타일을 눌렀다 |
| `tile.maximize` | dashboard | canvas 타일을 최대화했다 |
| `panel.open` | dashboard | 패널(thread·QA·plan·run 등)을 열었다 |
| `panel.focus` | dashboard | 열려 있던 패널에 포커스가 들어왔다 |
| `notice.click` | dashboard | 알림 카드를 눌렀다 |
| `notice.dismiss` | dashboard | 알림 카드를 닫았다 |
| `terminal.input` | terminal | 세션 터미널에 사람이 입력했다(입력 묶음 하나에 한 행) |
| `respond` | timeline | 사람이 게이트·QA·thread·승인 요청에 답했다 |
| `session.spawn` | daemon | 세션이 시작됐다 |
| `session.exit` | daemon | 세션이 끝났다 |

화면에 보이기만 한 것(타일이 보드에 떠 있음, 알림 카드가 표시됨)은 기록하지 않는다.

### 수집

- 대시보드(`web/static/attention.js`): `ClaunchAttention.note(kind, {session, pane, ref})`. `document.hidden`인 동안에는 아무것도 기록하지 않는다. 같은 `(kind, session, pane, ref)`가 2초 안에 다시 오면 버린다. 3초마다(페이지가 숨겨질 때는 즉시) 최대 100건씩 `POST /api/attention/events`로 보낸다. 호출 위치는 `app.js`의 `route()`(세션 페이지), `bindAttention()`(터미널 포커스), `openSplit()`(패널 열기·포커스), `notify()`(알림 클릭·닫기)와 `canvas-page.js`의 타일 `pointerdown`·`focusin`·`toggleMax`다.
- 데몬도 같은 키로 2초 debounce를 한 번 더 건다(탭 두 개가 같은 사건을 보낼 때).
- 터미널 입력: 세션의 입력 경로(`session.py`, 사람이 터미널에서 친 키에서만 갱신되는 `last_input_at` 자리)가 `attention_log.note_terminal_input`을 부른다. 세션마다 60초 동안 입력이 없다가 들어온 첫 키가 한 행이다. `send-keys`는 세지 않는다.
- 합류 패스(30초마다): 세션 기록의 `created_at`·`exited_at`으로 `session.spawn`·`session.exit`를 만들고, timeline 원장(`daemon_dir()/timeline/ledger.sqlite3`)을 읽기 전용으로 열어 `kind='decision'`, `state='user'`인 사건을 `t_close` 시각의 `respond`로 옮긴다. 두 원본은 바꾸지 않는다. timeline 수집기는 누군가 timeline 페이지를 보는 동안에만 돌므로, 그동안 원장에 들어온 응답만 합류된다.

### API

| 경로 | 내용 |
|---|---|
| `GET /api/attention/events?since=&until=&kind=&session=&limit=` | `since <= at < until`인 행을 시각순(`at`, `id`)으로. `since`는 필수, epoch 초나 ISO 8601. `kind`는 쉼표로 여럿. `limit` 기본 1000, 최대 5000. 응답 `{since, until, events, truncated}` |
| `POST /api/attention/events` | 바디 `{events: [{kind, session?, pane?, ref?, at?}]}`. 대시보드 kind만 받는다. 응답 `{added, debounced}` |
| `GET /api/attention/kinds` | 위 표를 `{kinds: [{kind, src, what}]}`로 |

### 측정

하루치 kind별 건수와 파일 크기는 실제 데몬에 이 코드가 올라간 뒤 claunch-5cijd.11 코멘트로 남긴다. 그 수가 2단계의 압축 규칙과 저장 기간을 정한다.

## 범위 밖

- Claude 외 하네스: `chat_stream`에 전략이 생기면 읽는다.
