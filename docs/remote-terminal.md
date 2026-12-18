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
| 승인 주체 | 사용자만. 대시보드(웹 로그인 쿠키)에서만 승인·거절·회수한다. CLI 승인 명령은 요청을 보내지 않고 대시보드를 안내한다(d-approve-path) |
| 슬롯 보호 | 표시만 한다(d-slot-block). 슬롯 안 cwd의 실행을 막지 않는다 |
| grant의 주체 | 세션 이름에 묶는다(d-grant-life). 세션이 끝나면 exit hook이 「세션 종료까지」 grant와 열린 요청을 끝낸다 |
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

등록은 사람이 대시보드의 등록 알림 카드에서 승인해야 끝난다
(`/api/terminals/{id}/approve`, 6절의 쿠키 규칙).

## 3. grant 상태

```
세션 요청(pending) ── 사용자 승인 ──> grant(active) ── 만료 / 회수 / 세션 종료 ──> ended
                  └─ 사용자 거절 ──> rejected
```

- 요청은 세션×터미널마다 하나만 열린다. 같은 세션이 같은 터미널을 다시 요청하면
  열린 요청을 그대로 돌려준다. 이미 active grant가 있으면 그 grant를 돌려준다.
- 기한: `1h`(승인 시각 + 3600초), `session`(세션이 종료되면 끝), `forever`.
  `session`은 세션 매니저의 exit hook이 `TerminalHub.session_ended`를 불러 끝내고,
  같은 순간 그 세션의 열린 요청을 `withdrawn`으로 바꾼다. 만료 시계도 세션이 살아
  있는지 다시 확인한다.
- 명령마다 데몬이 grant를 판정한다. grant가 없거나 끝났으면 403
  `terminal_no_grant`이고 원격 PC로 보내지 않는다. 원격 PC가 job을 가져가는
  시점(`claim`)에 한 번 더 판정해서, 대기열에 있는 동안 grant가 끝난 job은
  보내지 않고 `cancelled`로 끝낸다.
- 회수·만료되면 그 세션이 그 터미널에 보낸 job 가운데 끝나지 않은 것을 중단한다.
- 사용자는 active grant의 기한을 다시 정할 수 있다(`POST /api/terminal-grants/{id}/extend`
  `{expiry}`, claunch-supqt.2). 세션 터미널 창의 `#term-remote` 줄과 Terminals 페이지의
  grant 행에 같은 버튼(`app.js`의 `terminalGrantVerbs`)이 있다.
  - Extend 1h: 1시간 grant의 만료를 지금부터 3600초 뒤로 다시 잡는다.
  - Forever on: 기한을 없앤다(`forever`). 바꾸기 전의 기한을 `before_forever`에 남긴다.
  - Forever off: `before_forever`가 `session`이면 세션 종료까지로, 아니면 지금부터
    1시간으로 되돌린다.
  - 끝난 grant는 409 `grant_ended`이다. 바뀐 기한은 그 세션에 알린다.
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
  적고, 화면과 CLI는 「pool lease in progress」(lease 중)로 표시한다. 판정은
  heartbeat의 `pool_worker` 이름으로 데몬의 풀 등록부를 읽기만 한다. job의 값은
  exec·claim·done 세 시점의 판정을 OR로 합친 것이다: 실행 중 한 번이라도 대여가
  보였으면 `true`로 남는다.
- PowerShell에는 명령을 `-EncodedCommand`(UTF-16LE의 base64)로 넘긴다. Windows
  명령줄의 따옴표·백슬래시 규칙이 명령 내용을 바꾸지 않는다.
- cmd에는 argv 목록을 쓰지 않는다. 목록은 `list2cmdline`을 거치며 안쪽 `"`가
  `\"`로 바뀌는데, cmd는 백슬래시 이스케이프를 읽지 않아 `echo "a b"`가
  `echo \"a b\"`로 실행된다. 원격 쪽은 `chcp 65001 >nul & <명령>` 문자열을
  subprocess의 셸 경로(`<ComSpec> /c "<문자열>"`, CreateProcess에 그대로 전달)로
  실행한다. 줄에 `&`가 있으므로 cmd는 바깥 따옴표 한 쌍만 벗긴다. 이 경로에서는
  `/d`(AutoRun 건너뛰기)를 줄 수 없어서, 원격 PC의 레지스트리 AutoRun이 있으면
  그 명령이 먼저 실행된다.

## 5. 출력의 비밀값 가리기

원격 쪽이 보내기 전과 데몬이 저장·전달하기 전에 두 번 가린다.

- 규칙은 `log_redact.redact`(URL의 사용자 정보, `Authorization` 값, `Bearer` 토큰,
  이름이 token·secret·password 등인 값)에 GitHub 토큰 형식(`ghp_`·`gho_`·`ghu_`·
  `ghs_`·`ghr_`, `github_pat_`)을 더한 것이다.
- 원격 쪽은 자기 데몬 토큰과, 이름이 비밀값을 뜻하는 환경 변수의 값도 가린다.
- 출력은 줄 단위로 모아 가린다(`terminal_redact.LineRedactor`). 줄 끝이 오지 않은
  나머지는 다음 조각과 합친 뒤 가리므로, 토큰이 조각 경계에 걸려도 가려진다. 줄 끝
  없이 8 KiB가 쌓이면 앞부분을 가려 보내고, 마지막 256자 이상은 다음 조각을 위해
  남긴다. 자르는 위치는 남길 부분 앞의 마지막 구분자(공백, `,;"'&`, 탭) 뒤이다.
  그 위치가 `Bearer `·`Authorization: `·`password = `·`"api_key": "` 같은 머리말
  바로 뒤이거나, 가리기 규칙(`Authorization` 값, `Bearer` 토큰, 이름이 비밀값인
  `이름=값`, URL 사용자 정보, GitHub 토큰)에 맞는 구간의 가운데이면 그 구간 앞으로
  옮긴다. 줄 전체가 한 구간이면 아무것도 보내지 않고 기다리다가, 한도의 두 배를
  넘으면 고정 위치에서 자른다.
  구분자가 없는 긴 줄(base64 덩어리 등)은 고정 위치에서 자르므로, 그 위치에 걸친
  비밀값은 일부만 가려질 수 있다.
- 명령 텍스트와 원격 쪽이 보낸 오류 문자열도 같은 규칙으로 가린 뒤 `state.json`,
  감사 기록, job 응답에 남긴다. 원격 PC에는 세션이 보낸 원문을 그대로 보낸다.
- 모든 비밀값을 잡지는 못한다. 가리기를 끄는 설정은 없다.

## 6. 사용자·세션 API

사용자 라우트는 대시보드의 요청만 받는다(d-approve-path). 판정은
`terminal_api.dashboard_refusal` 한 곳이다.

- 웹 로그인 쿠키로 인증하지 않은 요청(공유 bearer 토큰)은 헤더와 관계없이 403
  `dashboard_only`다. bearer 토큰은 모든 셸과 세션이 가지고 있으므로, 세션이
  `CLAUNCH_SESSION`을 지운 셸에서 보낸 요청도 여기서 거절된다.
- 쿠키 요청이라도 `X-Claunch-Actor`가 세션·워크플로를 선언하거나
  `X-Claunch-Session`이 있으면 403 `agent_refused`다.
- 그래서 `claunch terminal approve|reject|revoke|grant|deny|revoke-grant`는 데몬에
  요청을 보내지 않고, 대시보드의 어느 자리에서 누르는지 안내한 뒤 1로 끝난다.

| 누가 | 라우트 |
|---|---|
| 누구나 | `GET /api/terminals`(터미널·요청·grant 목록), `GET /api/sessions/{name}/terminal`(헤더 줄) |
| 사용자 | `GET /api/terminal-audit?limit=&terminal=&session=`(명령 기록, 7절), `POST /api/terminals/{id}/{approve,reject,revoke}`(등록), `POST /api/terminal-requests/{id}/approve` `{expiry}`, `POST /api/terminal-requests/{id}/reject`, `POST /api/terminal-grants/{id}/revoke`, `POST /api/terminal-grants/{id}/extend` `{expiry}` |
| 세션 | `POST /api/terminal-requests` `{session, terminal, reason}`, `POST /api/terminals/{id}/exec`, `GET /api/terminal-jobs/{id}`, `POST /api/terminal-jobs/{id}/cancel` |

세션 라우트의 세션은 요청 헤더(`X-Claunch-Actor: agent:<이름>` 또는
`X-Claunch-Session`)가 정한다. 바디·쿼리의 `session`은 그 값과 같은지만 확인하고
(다르면 403 `session_mismatch`), 헤더가 없으면 바디에 이름이 있어도 403
`session_only`다.

### 남는 위험

- 슬롯 보호는 표시만 한다(d-slot-block). 세션이 cwd를 풀 워커의 슬롯 안으로 주면
  `in_lease_slot: true`가 붙을 뿐 명령은 실행되고, 측정 중인 체크아웃을 바꿀 수 있다.
- grant는 세션 이름에 묶인다(d-grant-life). 「무기한」 grant는 세션이 끝나도 남으므로,
  나중에 같은 이름으로 만든 세션이 그 grant를 그대로 이어받는다. 필요 없으면
  대시보드에서 회수한다.
- 세션 헤더도 선언이고 증명이 아니다. 세션은 자기 셸에서 다른 세션 이름을 헤더에
  적어 보낼 수 있다(`daemon/actors.py`의 데몬 전체 한계). 승인은 쿠키를 요구하므로
  이 한계로 grant를 새로 얻을 수는 없지만, 다른 세션이 이미 받은 grant로 명령을
  실행할 수는 있다.

## 7. 기록

- 상태: `<데몬 디렉터리>/terminal/state.json`(터미널, 요청, grant, 최근 job 200개).
- 출력: `<데몬 디렉터리>/terminal/jobs/<job id>.log`(가린 뒤, job당 4 MiB까지).
- 감사 기록: `<데몬 디렉터리>/terminal/audit.jsonl` — job마다 한 줄(명령, 세션,
  터미널, 셸, cwd, 종료 코드, 상태, 시작·종료 시각, 출력 앞 2 KiB).
- 대시보드의 Terminals 페이지(`#/terminals`, `terminals-page.js`, claunch-supqt.2)가
  이 기록을 `GET /api/terminal-audit`로 읽는다. 응답의 `active`는 아직 대기·실행 중인
  job이고, `ended`는 감사 기록의 최신 줄부터 `limit`개(기본 50, 최대 500)다. 데몬은
  파일 끝 4 MiB만 읽으며, 그보다 앞의 줄이 있으면 `truncated: true`다. 이 라우트는
  모든 세션의 명령을 보여 주므로 사용자 라우트(쿠키)이고, 세션은 자기 job을
  `GET /api/terminal-mine`으로 읽는다. 같은 페이지가 터미널 목록, 대기 중인 등록과
  세션 요청(왼쪽 메뉴 배지의 수), grant를 보여 주고, 버튼은 위 6절의 사용자 라우트를
  그대로 쓴다.

## 8. 하지 않는 것

- 대화형 셸(PTY), 파일 전송, 명령별 승인.
- 풀 워커의 대여·스윕 동작과 VM 기능은 바꾸지 않는다.
