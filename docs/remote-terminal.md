# 원격 터미널 (claunch-supqt)

관리 세션이 사용자 승인(grant)을 받아, 데몬에 등록된 원격 PC(Windows, Linux·WSL,
macOS)에서 명령을 단발로 실행하는 기능이다. 이 문서가 프로토콜·API의 정본이다.

계기는 풀 PC에서 `git lfs` 진단 명령을 사람이 손으로 실행해야 했던 일이다(Thread
#19). 이 기능이 있으면 세션이 승인을 받아 그 진단을 직접 실행한다.

구현 위치:

| 영역 | 파일 |
|---|---|
| 데몬 등록부(터미널·요청·grant·job) | `src/claude_launcher/daemon/terminal_hub.py` |
| 데몬 라우트 | `src/claude_launcher/daemon/terminal_api.py` |
| 원격 쪽 설정 파일 | `src/claude_launcher/terminal_config.py` |
| 원격 쪽 상주 프로세스와 실행기 | `src/claude_launcher/terminal_process.py` |
| 출력의 비밀값 가리기 | `src/claude_launcher/terminal_redact.py` (`log_redact` 위에 얹음) |
| CLI | `src/claude_launcher/cli_terminal.py` (`claunch terminal ...`) |
| MCP 도구 | `src/claude_launcher/terminal_mcp.py` (`terminal_*`) |
| 웹 | `web/static/app.js`의 `#term-remote` 줄과 알림 카드(`terminal`) |

## 0. 결정 사항 (plan th-f92092 설문)

| 항목 | 결정 |
|---|---|
| 원격 프로그램 | 풀 워커와 별개인 `claunch terminal add-daemon` / `claunch terminal run`. `worker_process.py`는 고치지 않고 전송·플랫폼·종료 함수만 import한다 |
| 실행 방식 | 단발 실행. 명령마다 job id를 매기고, 긴 명령은 job id로 출력을 이어 읽거나 중단한다. 대화형 셸(PTY)은 없다 |
| Windows 기본 셸 | PowerShell. 호출마다 `shell`로 바꿀 수 있다 |
| grant | 세션×터미널 단위. 기한은 승인할 때 고른다(1시간 / 세션 종료까지 / 무기한). 언제든 회수한다 |
| 승인 주체 | 사용자만. 세션·워크플로가 선언한 요청의 승인·거절·회수는 403이다 |
| 헤더 줄 | 세션 터미널 패널 위 `#term-window` 바로 아래의 `#term-remote` |
| 풀 대여 중 실행 | 허용한다. 결과와 헤더 줄에 「lease 중」을 표시한다. 기본 cwd는 슬롯 밖(원격 사용자 홈)이다 |
| 실행 기록 | 명령·세션·터미널·종료 코드·시각과 출력 앞부분(2 KiB) |

## 1. 연결 경로

연결은 언제나 원격 PC → 데몬 방향이다. 풀 워커와 같은 두 경로를 쓴다
(`worker_transport.LanTransport` / `RelayTransport`).

```
claunch terminal add-daemon http://host:port [--name KEY]
claunch terminal add-daemon --relay wss://relay --relay-token T --backend B [--name KEY]
claunch terminal run [--name NAME]
```

relay 경로의 backend 이름은 `claunch-terminal-<이름>`이다(풀 워커는
`claunch-worker-<이름>`). 같은 PC에서 두 프로세스가 함께 돌아도 이름이 겹치지 않는다.

설정 파일은 `<런처 홈>/terminal/config.json`이고 풀 워커의 `worker/config.json`과
별개다. 토큰을 담으므로 POSIX에서는 소유자만 읽는다.

## 2. 원격 쪽 라우트 (`/terminal/*`)

모든 바디는 `protocol: 1`을 싣는다. 등록 두 개를 빼면 `Authorization: Bearer
<터미널 토큰>`이 필요하다.

| 라우트 | 바디 | 응답 |
|---|---|---|
| `POST /terminal/register` | `name`, `platform`, `version`, `enroll_secret`(32자 이상), `hostname` | 202 `{terminal_id, status: "pending"}` |
| `POST /terminal/register/status` | `terminal_id`, `enroll_secret` | `{status}`. 승인됐으면 `token`을 첫 사용 전까지 다시 준다 |
| `POST /terminal/heartbeat` | `platform`, `version`, `home`, `pool_worker`, `slot_root`, `running` | `{cancel: [job id]}` |
| `POST /terminal/poll` | `wait`(최대 25초) | 200 `{job}` 또는 204 |
| `POST /terminal/job/{id}/output` | `data`(문자열) | `{cancel: bool}` |
| `POST /terminal/job/{id}/done` | `exit_code`, `timed_out`, `error` | `{}` |

등록은 사람이 `/api/terminals/{id}/approve`로 승인해야 끝난다(풀 워커와 같다).

## 3. grant 상태

```
세션 요청(pending) ── 사용자 승인 ──> grant(active) ── 만료 / 회수 / 세션 종료 ──> ended
                  └─ 사용자 거절 ──> rejected
```

- 요청은 세션×터미널마다 하나만 열린다. 같은 세션이 같은 터미널을 다시 요청하면
  열린 요청을 그대로 돌려준다. 이미 active grant가 있으면 그 grant를 돌려준다.
- 기한: `1h`(승인 시각 + 3600초), `session`(세션이 종료되면 끝), `forever`.
- 명령마다 데몬이 grant를 판정한다. grant가 없거나 끝났으면 403
  `terminal_no_grant`이고 원격 PC로 보내지 않는다.
- 회수·만료되면 그 세션이 그 터미널에 보낸 job 가운데 끝나지 않은 것을 중단한다.
- 승인·거절·회수·만료는 요청한 세션의 터미널에 `[claunch terminal]` 블록으로 알린다.

## 4. 명령 실행

세션이 `POST /api/terminals/{id}/exec`로 `{session, command, cwd?, shell?,
timeout?, wait?}`를 보낸다.

- job은 `queued → running → done | failed | timeout | cancelled | lost`로 간다.
  `lost`는 실행 중에 데몬이 재기동한 job이다.
- `wait`초(기본 30, 최대 120) 안에 끝나면 응답에 종료 코드와 출력 전체가 실린다.
  끝나지 않으면 job id와 그때까지의 출력이 실리고, 세션은
  `GET /api/terminal-jobs/{id}?offset=N&wait=S`로 이어 읽거나
  `POST /api/terminal-jobs/{id}/cancel`로 중단한다.
- `timeout` 기본 600초, 최대 21600초. 넘으면 원격 쪽이 프로세스 트리를 종료한다
  (`test_exec.kill_tree`).
- 셸: Windows는 `powershell`(pwsh가 있으면 pwsh) / `cmd`, POSIX는 `bash`(없으면
  `sh`) / `sh` / `zsh`. PowerShell은 출력 인코딩을 UTF-8로 맞춘 뒤 명령을 실행한다.
- cwd 기본값은 원격 사용자의 홈이다. cwd가 풀 워커의 슬롯 루트
  (`<런처 홈>/worker/slots`) 안이면 job에 `in_lease_slot: true`를 적는다. 실행은 막지
  않는다.
- 같은 PC의 풀 워커가 대여(lease) 중이면 job과 헤더 줄에 `pool_lease_active: true`를
  적는다. 판정은 heartbeat의 `pool_worker` 이름으로 데몬의 풀 등록부를 읽기만 한다.

## 5. 출력의 비밀값 가리기

원격 쪽이 보내기 전과 데몬이 저장·전달하기 전에 두 번 가린다.

- 규칙은 `log_redact.redact`(URL의 사용자 정보, `Authorization` 값, `Bearer` 토큰,
  이름이 token·secret·password 등인 값)에 GitHub 토큰 형식(`ghp_`·`gho_`·`ghu_`·
  `ghs_`·`ghr_`, `github_pat_`)을 더한 것이다.
- 원격 쪽은 자기 데몬 토큰과, 이름이 비밀값을 뜻하는 환경 변수의 값도 가린다.
- 출력은 줄 단위로 모아 가린다(`terminal_redact.LineRedactor`). 줄 끝이 오지 않은
  나머지는 다음 조각과 합친 뒤 가리므로, 토큰이 조각 경계에 걸려도 가려진다. 줄 끝
  없이 8 KiB가 쌓이면 그 지점까지 가려 보낸다.
- 모든 비밀값을 잡지는 못한다. 가리기를 끄는 설정은 없다.

## 6. 사용자·세션 API

사용자 라우트는 세션·워크플로를 선언한 요청을 403 `agent_refused`로 거절한다
(`worker_pool`·`vm_api`와 같은 규칙. 선언은 증명이 아니다 — 같은 한계가 데몬 전체에
있다, `daemon/actors.py`).

| 누가 | 라우트 |
|---|---|
| 누구나 | `GET /api/terminals`(터미널·요청·grant 목록), `GET /api/sessions/{name}/terminal`(헤더 줄) |
| 사용자 | `POST /api/terminals/{id}/{approve,reject,revoke}`(등록), `POST /api/terminal-requests/{id}/approve` `{expiry}`, `POST /api/terminal-requests/{id}/reject`, `POST /api/terminal-grants/{id}/revoke` |
| 세션 | `POST /api/terminal-requests` `{session, terminal, reason}`, `POST /api/terminals/{id}/exec`, `GET /api/terminal-jobs/{id}`, `POST /api/terminal-jobs/{id}/cancel` |

세션 라우트는 바디의 `session`이 선언된 세션과 같아야 한다.

## 7. 기록

- 상태: `<데몬 디렉터리>/terminal/state.json`(터미널, 요청, grant, 최근 job 200개).
- 출력: `<데몬 디렉터리>/terminal/jobs/<job id>.log`(가린 뒤, job당 4 MiB까지).
- 감사 기록: `<데몬 디렉터리>/terminal/audit.jsonl` — job마다 한 줄(명령, 세션,
  터미널, 셸, cwd, 종료 코드, 상태, 시작·종료 시각, 출력 앞 2 KiB).

## 8. 하지 않는 것

- 대화형 셸(PTY), 파일 전송, 명령별 승인.
- 풀 워커의 대여·스윕 동작과 VM 기능은 바꾸지 않는다.
