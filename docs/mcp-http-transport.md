# claunch MCP의 HTTP 전송 (`daemon.mcp_transport`)

claunch-2tt2r.2. Claude Code 세션은 claunch MCP 서버에 두 방식으로 연결된다.

| 값 | 연결 방식 | 세션당 프로세스 |
|---|---|---|
| `http` (기본값) | 데몬의 `/mcp`에 `type: http`로 직접 연결한다 | 없음 |
| `stdio` | 세션마다 `claunch mcp`를 띄우고, 그 프로세스가 일부 도구를 데몬에 전달한다 | `claunch mcp` 1개 |

이 설정은 Claude Code 세션에만 적용된다. codex·kimi·cursor·devin 설정 파일에는
계속 stdio 항목(`claunch mcp`)을 쓴다.

## 항목의 형태

`http`일 때 `claunch` 항목은 다음과 같다(`install.http_server_def`).

```json
{
  "type": "http",
  "url": "${CLAUNCH_MCP_URL:-http://127.0.0.1:8378/mcp}",
  "headers": {
    "X-Claunch-Session": "${CLAUNCH_SESSION:-}",
    "X-Claunch-Actor": "agent:${CLAUNCH_SESSION:-}",
    "Authorization": "Bearer ${CLAUNCH_MCP_TOKEN:-}"
  }
}
```

Claude Code는 `url`과 `headers`의 `${VAR}`를 자기 환경변수로 펼친다. 데몬은 세션을
띄울 때 세 변수를 세션 환경에 넣는다(`daemon/harness.py`).

- `CLAUNCH_SESSION`: 세션 이름.
- `CLAUNCH_MCP_TOKEN`: `mcp_forward.session_token`(데몬 키로 만든 세션 이름의 HMAC).
- `CLAUNCH_MCP_URL`: 이 데몬의 `/mcp` 주소(`daemon.json`의 host·port). 포트가 다른
  이름 붙은 인스턴스도 설정 파일을 고치지 않고 연결된다.

`:-` 뒤의 기본값은 변수가 없을 때 Claude Code가 항목을 거절하지 않게 하려는 값이다.
데몬 밖에서 띄운 claude는 토큰이 없으므로 403을 받는다.

`X-Claunch-Actor`는 이 항목을 그대로 베껴 데몬의 `/api/...`를 직접 부를 때(에이전트가
MCP 연결을 잃었을 때의 폴백) 발신자가 세션으로 기록되게 하려는 선언이다. 세션
변수가 비면 값이 `agent:`(이름 없음)가 되는데, `daemon/actors.for_request`는 이름 없는
`agent`/`cflow` 선언을 선언으로 읽지 않고 다음 축(`X-Claunch-Session`, 본문
`session`)으로 내려간다 — 그 값이 조용히 `user`로 접히지 않는다(claunch-lgpaw).

## `/mcp`가 답하는 규칙

`daemon/mcp_endpoint.py`의 모듈 문서가 정본이다. 요약:

- `POST /mcp`: JSON-RPC 메시지 하나(또는 배치). `initialize`가 MCP 세션을 열고 응답
  헤더 `Mcp-Session-Id`로 id를 준다. 이후 요청은 그 헤더를 실어야 한다.
  - 헤더 없음: 400. Claude Code 2.1.332는 `initialize` 전에 `server/discover`를 먼저
    보내고, 400을 받은 뒤 `initialize`로 넘어간다(아래 실측).
  - 모르는 id, 만료된 id, 다른 claunch 세션의 id: **404**. Claude Code는 404에서만
    다시 `initialize`한다(claunch-397do.1 실측: 404는 같은 호출 안에서 재초기화 후
    성공, 400은 재초기화 0회).
  - 알림(`notifications/*`): 202, 본문 없음.
- `DELETE /mcp`: 헤더가 가리키는 MCP 세션을 닫는다.
- `GET /mcp`: 405. 서버 측 스트림을 제공하지 않으므로 이 전송에서는 도구의
  `notifications/progress`가 전달되지 않는다.
- 인증: `X-Claunch-Session`과 `Authorization: Bearer <그 세션의 토큰>`이 모두 맞아야
  한다. 하나라도 없거나 다른 세션의 토큰이면 아무것도 실행하지 않고 403이다. 데몬이
  띄우지 않은 세션 이름도 403이다. 이 토큰은 다른 세션 이름으로 들어오는 요청
  (잘못 물려받은 환경, 다른 세션의 이름을 쓴 요청)을 거절한다. 데몬 토큰 파일을 읽는
  프로세스는 어떤 세션의 토큰이든 계산할 수 있으므로, 그 경우는 이 검사로 막지 못한다
  (`mcp_forward` 모듈 문서와 같은 한계).
- 호출의 세션·환경·cwd: 요청이 보내지 않는다. 데몬이 그 세션을 띄울 때 쓴 환경과
  cwd(`manager`가 `session.launch_env`·`launch_cwd`로 기록)로 실행한다.
  PTY host가 재기동을 넘겨 데몬이 넘겨받은 세션(`manager._adopt_begin`)은 스폰을
  거치지 않으므로, 데몬이 그 프로세스의 `/proc/<pid>/environ`을 읽어 `launch_env`로
  쓴다(`mcp_transport.adopted_env`). 그 env의 `CLAUNCH_SESSION`이 세션 이름과 같을
  때만 쓰고, env를 디스크에 쓰지 않는다. cwd는 세션 정의의 `cwd`(`sdef.cwd`)다 —
  스폰도 같은 값을 쓴다(`harness.build_command`가 `sdef.cwd`를 돌려준다).

## MCP 세션의 만료 (결정 d-expiry)

- claunch 세션 하나당 MCP 세션 4개까지(`MAX_MCP_SESSIONS`). 다섯 번째를 열면 가장
  오래 쓰지 않은 것을 닫는다.
- 1시간(`MCP_SESSION_IDLE` = 3600 s) 동안 쓰지 않은 MCP 세션은 닫는다. 60 s마다
  정리하고, 요청이 올 때도 검사한다.
- claunch 세션이 끝나면 그 세션의 MCP 세션을 모두 닫는다(`forget_session`, 데몬의
  세션 종료 훅).
- 닫힌 MCP 세션은 처음부터 없던 id와 같이 404를 받으므로 클라이언트는 다시
  초기화한다. 닫힐 때 진행 중이던 호출에는 취소 신호가 간다.

## 오래 기다리는 도구

`wait`, `await_connect`, `timer`, `await_daemon_restart`, `flow_report`, `next`
(`LONG_TOOLS`)는 별도 스레드 풀(`LONG_POOL_SIZE` = 64)에서, 세션당 동시에 2개
(`PER_SESSION_LONG`)까지 실행한다. 짧은 호출은 기존 풀에서 세션당 4개다. 모든
호출은 executor에서 돌고 이벤트 루프는 결과를 기다리기만 한다.
`tests/test_mcp_http.py::test_a_long_wait_holds_neither_a_short_workers_slot_nor_the_loop`가
그 측정이다: 한 세션의 긴 대기 2개가 슬롯을 채운 동안 같은 세션의 짧은 호출 8개가
응답하고, 10 ms sleep 50회의 최대 지연이 250 ms 미만이어야 통과한다.

`await_daemon_restart`는 HTTP 전송에서 데몬 안에서 실행되고 데몬이 멈추면 호출도
끝난다. 그래서 대기를 등록하지 않고 바로 `supported: false`를 답한다.

## 데몬이 내려가 있는 동안

claunch-397do.1의 `down` 시나리오 실측이다.

1. 데몬이 내려가 있는 동안 도구 호출은 바로 연결 오류(ECONNREFUSED)로 실패한다.
   Claude Code는 그 호출을 다시 시도하지 않는다.
2. 데몬이 다시 뜬 뒤 첫 호출은 이전 데몬이 발급한 `Mcp-Session-Id`를 싣고 오므로
   404를 받는다. Claude Code는 다시 `initialize`하고 같은 호출을 이어서 성공한다
   (실측 0.09 s).
   PTY host가 넘긴 세션도 같다. 새 데몬이 그 세션의 env를 프로세스에서 다시 읽으므로
   (위 「호출의 세션·환경·cwd」) 재초기화가 403 없이 200으로 끝난다
   (`tests/test_ptyhost_adopt.py::test_an_adopted_session_initializes_on_the_http_mcp_route`).
   **한계:** procfs가 없는 플랫폼(macOS)이나 `/proc/<pid>/environ`을 읽지 못한 경우,
   또는 읽은 env의 `CLAUNCH_SESSION`이 그 세션이 아니면 데몬은 그 세션의 env를 갖지
   못한다. 그 세션의 `initialize`는 404 뒤에 403으로 끝나고 Claude Code는 403을 다시
   시도하지 않으므로, 세션이 다시 뜰 때까지 claunch 도구를 쓸 수 없다. 데몬 로그에
   `no launch env for adopted session` 줄이 남는다.
   **복구 창:** 데몬은 포트를 먼저 열고 함대를 나중에 복구하므로(재기동 한 번에
   수십 초), 그 사이의 요청은 아직 `manager`에 없는 세션을 가리킨다. 이때 응답은
   403이 아니라 **그 세션 하나를 복구될 때까지 기다린 뒤**(최대 120초, `mcp_endpoint.RESTORE_WAIT_SECONDS`)
   처리이고, 끝내 복구되지 않으면 재시도 가능한 **503 `code=restoring`**이다
   (claunch-164hi). 이 대기는 복구가 진행 중일 때만이 아니라 **복구가 예정된 순간부터**
   돈다 — 데몬은 포트를 열기 전에 `expect_restore()`로 그 사실을 세우고, 판정은
   `manager.restoring`(`_loading or restore_pending`)이다. 그래서 포트가 열린 뒤 복구가
   시작되기 전의 짧은 창도 403이 아니라 대기가 된다(claunch-g9rgf). 위의 「env를 못
   읽었다」 갈래만 403으로 남는다.
3. 새 데몬은 MCP 세션 표를 메모리에만 두므로 재기동 뒤에는 표가 비어 있다. 버려진
   MCP 세션은 위의 만료 규칙이 정리한다.

stdio 전송에서는 `claunch mcp` 프로세스가 데몬과 별도로 살아 있으므로, 데몬에 전달하던
도구(`mcp_forward.FORWARD`)만 실패하거나 로컬에서 실행된다.

## 전환과 되돌리기

- 설정 위치: 웹 UI Settings의 **MCP transport** 카드, CLI
  `claunch daemon config mcp_transport http|stdio`,
  `~/.claude-launcher/.claunch.yaml`의 `daemon.mcp_transport`.
- 적용 시점: claude 세션을 띄울 때마다 데몬이 그 세션이 읽을 설정 파일의 `claunch`
  항목을 설정값에 맞춘다(`daemon/mcp_transport.align`). 대상은 프로필의
  `.claude.json`(프로필이 없으면 기본 `.claude.json`)과 cwd에서 위로 올라가며 찾은
  `.mcp.json` 중 `claunch` 항목이 있는 것이다. claunch가 쓴 형태가 아닌 항목과
  `claunch` 항목이 없는 파일은 건드리지 않는다. 이미 맞는 파일은 쓰지 않는다.
- 실행 중인 세션: Claude Code는 시작할 때 MCP 설정을 읽으므로, 재시작할 때까지 시작할
  때의 전송을 유지한다. 그래서 같은 프로필 안에 stdio 세션과 http 세션이 함께 있을 수
  있다. 데몬의 `/api/mcp/*`(stdio 프록시 경로)와 `/mcp`는 함께 동작한다.
- 되돌리기: `stdio`로 바꾸면 다음에 띄우는 세션부터 stdio 항목이 다시 쓰인다.
  `claunch install`도 설정값에 따라 쓴다.
- 데몬 코드 변경은 사용자가 데몬을 재기동한 뒤에 반영된다.
- 알려진 경합: 데몬의 설정 파일 갱신은 읽기-수정-쓰기다. 같은 프로필의 다른 claude가
  그 사이에 `.claude.json`을 쓰면 그 쓰기가 사라진다. 전환 한 번에 파일마다 한 번
  일어날 수 있고, 교체는 원자적(`os.replace`)이다.

## 실측: Claude Code 2.1.332와 `/mcp`

`$CLAUNCH_SCRATCH/live-http/run.sh`(2026-11-27)의 방법과 결과다. 실제 `Endpoint`를
장난감 서버 하나와 함께 127.0.0.1:28941에 띄우고, 격리한 `CLAUDE_CONFIG_DIR`의
`.claude.json`에 `install.mcp_server_def('http')` 항목을 쓴 뒤 `claude mcp list`를
실행했다.

| 경우 | `claude mcp list` 결과 | 서버가 받은 요청 |
|---|---|---|
| 맞는 세션·토큰 | `✔ Connected` | `server/discover` 400 → `initialize` 200 → `notifications/initialized` 202 → `GET` 405 → `tools/list` 200 |
| 틀린 토큰 | `✘ Failed to connect — Server rejected the configured Authorization header (HTTP 403)`와 403 본문 | `server/discover` 403 → `initialize` 403 |
| claunch 환경변수 없음 | `✘ Failed to connect — MCP endpoint not found` | 없음. URL이 기본값 8378로 펼쳐져 이 측정 서버에 오지 않았다 |

`${VAR:-default}` 형태의 `url`과 `headers`가 펼쳐졌고, `notifications/initialized`로
`on_initialized`가 불렸다. 모델 호출(`tools/call`)은 이 측정에 넣지 않았다. 그 경로는
`tests/test_mcp_http.py`가 잰다.
