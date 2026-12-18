# test worker 풀 프로토콜 (claunch-i5bqz)

데몬과 별개 프로세스인 test worker(`claunch worker`)가 데몬에 등록하고, 데몬이
발급하는 lease로 테스트 실행을 받아 결과를 돌려주는 계약이다. 이 문서가 정본이고,
후속 일감(claunch-i5bqz.2 worker 프로세스, .4 자동 배정, .6 웹 UI)과 worker 설정
모듈(claunch-i5bqz.3)이 이 문서의 필드 이름과 오류 코드를 따른다.

데몬 쪽 구현은 `src/claude_launcher/daemon/worker_pool.py`(등록부)와
`daemon/api.py`의 `/pool/*`·`/api/pool/*` 라우트다. 기존 borrow 실행기
(`daemon/window_borrow.py`, `/peer/window/*`)와는 별도 경로이고, 그 동작은
바꾸지 않는다.

## 1. 연결 경로

연결은 언제나 worker → 데몬 방향이다. 데몬은 worker에 먼저 연결하지 않는다.
데몬이 worker에 보낼 것(설정 변경 요청, lease 취소)은 worker의 요청에 대한 응답에
싣는다.

### 1.1 LAN 직접 연결

worker 설정에 데몬 주소를 직접 적는다(`claunch worker add-daemon <url>`, 사용자
결정 d-lan). worker는 `<url>/pool/...`로 HTTP 요청을 보낸다.

- 데몬의 기본 바인드 주소는 `127.0.0.1`(`store.DAEMON_DEFAULTS["host"]`)이다. 다른
  머신의 worker가 LAN으로 닿으려면 운영자가 `daemon.host`를 LAN 인터페이스 주소
  (또는 `0.0.0.0`)로 바꾸고 데몬을 재기동해야 한다. 재기동은 사용자의 명령이다.
- 발견(discovery)은 없다. 주소는 사람이 입력한다.

### 1.2 relay 경유 (결정: relay backend 등록 후 PEER_OPEN)

**결정**: worker는 relay에 자기 이름으로 backend 등록(REGISTER)을 하고, 데몬의
backend 이름으로 `PEER_OPEN`을 열어 HTTP/1.1 요청 하나를 보낸다. relay 서버는
바꾸지 않는다.

근거:

- daemon 간 peer 호출이 이미 이 방식이다. `RelayUplink.peer_http`
  (`daemon/relay_uplink.py:458`)가 `PEER_OPEN`으로 스트림을 받아 raw HTTP 요청
  하나(`Connection: close` + `Content-Length`)를 보내고, 받는 데몬은 relay가 연
  스트림을 자기 loopback HTTP 포트로 그대로 잇는다(`relay_uplink.py` 모듈 docstring).
  경로를 거르지 않으므로 `/pool/*`도 같은 길로 닿는다. borrow의 `/peer/window/*`
  가 이 길로 동작한다(`daemon/window_borrow.py` docstring).
- 필요한 relay 기능은 `CAP_PEERING`(REGISTER_OK caps bit, `relay_wire.py:41`)과
  relay 쪽 `allow_backend_peering`이다. 둘 다 mesh·borrow가 이미 요구하는 것이다
  (`docs/mesh-design.md` 「Federation」 절의 Transport).
- worker는 데몬의 relay 설정과 같은 모양(`url`, `token`, `name`,
  `store.relays_config`)으로 relay를 설정한다. `token`은 그 relay의 backend
  토큰이다. relay 하나는 운영자 하나라는 신뢰 모델(`docs/mesh-design.md`, 「one
  relay = one operator (single backend token)」)을 그대로 따른다.

채택하지 않은 경로: relay의 `/t/<name>/` HTTP 경유. 이 경로는 브라우저가 relay에
로그인한 뒤 쓰는 바깥 관문이고(`relay_uplink.py:1-8`), 비대화형 클라이언트가 relay
로그인을 통과하는 방식은 이 저장소에 구현되어 있지 않다(확인 범위: `relay_uplink.py`,
`docs/mesh-design.md`, `docs/pr-tab.md`). 이 경로를 쓰려면 relay 서버 쪽 확인이나
변경이 필요하므로 채택하지 않는다.

이 결정의 결과:

- worker의 backend 이름은 `claunch-worker-<worker 이름>`으로 한다. relay의
  `PEER_LIST`에 worker가 데몬과 함께 나오므로, 데몬 화면은 이 접두사로 worker를
  구분한다.
- relay는 요청을 보낸 backend를 받는 쪽에 알려 주지 않는다(`window_borrow.py`
  docstring). 그래서 승인 뒤의 모든 요청은 worker 토큰으로 인증한다(2.3).
- worker에 들어오는 스트림(다른 backend의 `PEER_OPEN`)에 worker는 HTTP 404로
  답하고 닫는다.
- 한 번의 relay 호출 상한은 30 s다(`relay_uplink.peer_http`의 `timeout`). long-poll
  대기(4.2의 `wait`)는 그보다 짧아야 한다.
- worker 머신이 relay의 backend 토큰을 가지므로, 그 머신은 같은 relay에 등록된
  모든 데몬의 `/peer/*`(세션·저장소 목록, borrow의 queue·borrow 등)를 호출할 수
  있다. 신뢰 범위가 데몬 머신에서 worker 머신으로 넓어진다. 이 범위 확대의 수용
  여부는 사용자 결정 사항이다(s7463의 plan 결정). 결정이 바뀌기 전까지 이 문서와
  구현은 backend 등록 방식을 따른다.

### 1.3 TLS 인증서 검증 (`verify_tls`, claunch-i5bqz.47)

기본값은 검증이다. 자체 서명 인증서를 쓰는 relay(`wss://`)나 https LAN 주소에
붙어야 할 때만 검증을 끈다.

- 끄기: `claunch worker add-daemon --no-verify-tls <url>` 또는
  `claunch worker add-daemon --relay <ws-url> ... --no-verify-tls`. 켜기 또는
  끄기는 `claunch worker config daemon-verify-tls <이름> on|off`, 또는 worker 설정
  페이지(`claunch worker settings`)의 「verify the TLS certificate」 칸으로 한다.
- 저장 위치: relay 엔트리는 `daemons[<이름>].relay.verify_tls`, LAN 엔트리는
  `daemons[<이름>].verify_tls`다. 값이 없으면 true다. 두 위치를 읽는 함수는
  `worker_config.effective_verify_tls` 하나다.
- 위험: 검증을 끄면 worker와 데몬 사이에 끼어든 쪽(중간자 공격)이 데몬을 사칭할
  수 있다. worker가 보내는 등록 토큰과 작업 요청이 그 쪽으로 간다.
- 원격 변경 불가: 데몬의 원격 설정 변경(`apply_remote_change`)은 `verify_tls`를
  거절한다(`unknown_field`). `daemons`가 `NON_REMOTE_FIELDS`에 있어 그 아래의
  두 위치도 바꿀 수 없다. 값은 worker 머신에서만 바꾼다.
- 적용: 값을 바꾸면 그 relay의 옛 uplink를 닫고(task 취소와 종료 대기 뒤)
  새 값으로 다시 연결한다. 같은 워커 이름으로 relay에 두 번 등록되지 않는다.
- 같은 relay를 쓰는 데몬: 같은 relay `url`과 `token`을 쓰는 데몬들은 한 uplink를
  나눠 쓰므로 `verify_tls` 값이 모두 같아야 한다. 하나라도 다르면 설정 적재와
  `daemon-verify-tls`가 `ConfigError`로 거절한다(`worker_config.relay_verify_clash`).
- 실패 문구: 인증서 검증이 실패하면 `claunch worker daemons`의 error에
  「TLS certificate verification failed」와 `--no-verify-tls` 안내가 남는다
  (`daemon/relay_uplink.describe_failure`).

## 2. 등록·승인·토큰

### 2.1 worker 레코드 상태

| 상태 | 뜻 | 다음 상태 |
|---|---|---|
| `pending` | 등록 요청이 들어왔고 사람이 아직 판정하지 않았다 | `approved`, `rejected` |
| `approved` | 사람이 승인했다. 토큰이 발급됐다 | `revoked` |
| `rejected` | 사람이 거절했다 | (끝) |
| `revoked` | 승인 뒤 사람이 회수했다. 토큰이 무효다 | (끝) |

`rejected`·`revoked` 레코드는 목록에 남는다. 같은 이름으로 다시 등록하면 새
`pending` 레코드가 생기고, 앞 레코드는 그대로 남는다.

생존 여부(`liveness`)는 상태와 별개로 계산한다: `approved`이고 마지막 heartbeat가
`pool_worker_timeout`초 안이면 `online`, 아니면 `offline`. 한 번도 heartbeat가
없었으면 `never`.

### 2.2 등록 요청

`POST /pool/register`

```json
{
  "protocol": 1,
  "name": "build-pc-3",
  "platform": {"os": "windows", "arch": "x86_64", "release": "10.0.22631", "python": "3.12.4"},
  "version": "0.42.0",
  "workspaces": ["claunch"],
  "budget": {"total": 4, "sweep_width": 4, "targeted_width": 2},
  "transport": "relay",
  "enroll_secret": "<worker가 만든 임의 문자열, 32자 이상>"
}
```

- `name`: 1–64자, `[A-Za-z0-9._-]`. 사람이 목록에서 알아보는 이름이다.
- `platform.os`: `windows` | `linux` | `macos`. WSL은 `linux`이고
  `platform.wsl: true`를 더한다. 결과의 실행 플랫폼 기록은 이 값을 쓴다.
- `platform.python`: worker가 테스트를 돌리는 Python 버전(`major.minor.micro`,
  필수). uv가 받는 인터프리터의 버전이다.
- 플랫폼 키: `<os>[-wsl]-py<major.minor>`(예: `linux-wsl-py3.12`,
  `windows-py3.12`). 플랫폼별 기준 실행(claunch-i5bqz.5)이 이 키로 기존 실패
  목록을 나눈다. 등록부의 `platform_key(platform)`가 이 규칙의 구현이다.
- `transport`: `lan` | `relay`, 선택. worker가 이 데몬에 닿는 연결 경로다
  (claunch-i5bqz.6 CONTRACT). relay 요청은 relay가 데몬의 loopback 포트로 잇기
  때문에 데몬은 요청 주소로 두 경로를 구분할 수 없다. 그래서 worker가 자기
  전송 방식을 보고하고, 웹 UI가 그 값을 그대로 표시한다. 이 키가 없거나 다른
  값이면 레코드의 `transport`는 `null`이고 화면은 「경로 알 수 없음」으로 표시한다.
  heartbeat가 같은 키를 실어 갱신할 수 있다(3절).
- `process_started_at`: ISO 8601 UTC 문자열, 선택(claunch-i5bqz.29). worker
  프로세스가 기동할 때 한 번 정한 시각이고, 한 프로세스의 모든 요청이 같은
  값을 싣는다(heartbeat 시각이나 데몬 수신 시각이 아니다). 재시작하면 값이
  바뀐다. 데몬은 레코드에 저장해 `/api/pool/workers`로 내고, 웹 UI가 워커 행에
  보인다. 이 키가 없거나 ISO 시각이 아니면(이전 버전 worker) 레코드는 이전 값을
  유지하고, 값이 한 번도 없으면 화면은 「기동 시각 알 수 없음」을 보인다.
  heartbeat가 같은 키를 실어 갱신한다(3절).
- `workspaces`: worker가 받겠다는 워크스페이스 이름 목록(worker 설정의 허용
  워크스페이스).
- `enroll_secret`: 승인 결과를 받아 갈 때 쓰는 비밀이다. 데몬은 SHA-256 해시만
  저장한다.

응답 `202`:

```json
{"worker_id": "w-3f9a1c2d", "status": "pending"}
```

### 2.3 승인 결과 수령과 토큰

`POST /pool/register/status`

```json
{"protocol": 1, "worker_id": "w-3f9a1c2d", "enroll_secret": "<등록 때 보낸 값>"}
```

응답 `200`: `{"worker_id", "status", "token"?}`.

- `status`가 `approved`이고 그 토큰으로 인증된 요청이 아직 없으면 `token`을
  싣는다. 응답이 유실되어도 worker는 같은 `enroll_secret`으로 다시 물어 같은 토큰을
  받는다. 그 토큰으로 인증된 첫 요청(heartbeat 등)이 오면 데몬은 평문을 버리고, 그
  뒤의 `register/status`는 `token`을 싣지 않는다. 평문은 그때까지만 레코드에 있고,
  데몬은 인증에 토큰의 SHA-256 해시만 쓴다. worker는 받은 토큰을 자기 설정의 그
  데몬 항목에 저장한다.
- 첫 인증 뒤에 토큰을 잃은 worker는 다시 등록한다(새 승인이 필요하다).
- `pending`이면 worker는 `pool_heartbeat`초 간격으로 다시 묻는다.
- `rejected`·`revoked`면 worker는 그 데몬에 대한 요청을 멈추고 사람에게 표시한다.

승인 뒤의 모든 `/pool/*` 요청(아래 3·4·5절)은 헤더
`Authorization: Bearer <worker token>`을 싣는다. 이 헤더는 `/api/*`의 데몬
Bearer 토큰과 다른 값이다. `/pool/*`은 `/api/` 밖에 있어 데몬의 인증 미들웨어
(`api.build_auth_middleware`)가 적용되지 않고, 각 핸들러가 worker 토큰을 직접
검사한다(`/peer/*`와 같은 방식).

### 2.4 사람용 API (데몬 Bearer·쿠키 인증 아래)

| 메서드·경로 | 동작 |
|---|---|
| `GET /api/pool/workers` | `{"workers": [...], "settings": {...}}`. worker 레코드 목록(`tokens`·`enroll_secret` 해시는 싣지 않는다). 레코드는 저장된 필드에 더해 `liveness`, `platform_key`, `last_heartbeat_at`, `leases`(활성 lease id), `budget_use`(`{total, sweep, targeted}`: 활성 lease 수와 종류별 수, shard는 sweep), `unassignable`(스케줄러가 이 worker에 일을 주지 않는 사유 목록 `[{code, workspace?, text}]`: 미승인·오프라인·작업공간 불허·정책·플랫폼 불일치·baseline 미완료·budget 소진. 비어 있으면 받을 수 있다)을 싣는다 |
| `POST /api/pool/workers/{worker_id}/approve` | `pending` → `approved`, 토큰 발급 |
| `POST /api/pool/workers/{worker_id}/reject` | `pending` → `rejected` |
| `POST /api/pool/workers/{worker_id}/revoke` | `approved` → `revoked`, 그 worker의 lease를 모두 회수 |
| `DELETE /api/pool/workers/{worker_id}` | worker 레코드 삭제(사람만). 승인된 worker가 online이면 `409 worker_online`, 활성 lease가 있으면 `409 worker_busy`다. 없는 worker는 `404 unknown_worker` |
| `POST /api/pool/workers/{worker_id}/config` | 설정 변경 요청 등록 (5절) |
| `GET /api/pool/leases` | 대기 job과 lease 목록. lease마다 `job`(`{kind, workspace, commit, origin}`)이 붙는다(claunch-i5bqz.6) |
| `GET /api/pool-setting` | 풀 데몬 설정 `{"values", "defaults", "limits", "kinds"}` (필드: `enabled`, `heartbeat`, `lease_timeout`, `worker_timeout`과 스케줄러 키 `schedule`, `dispatch_order`, `max_attempts`, `claim_timeout`, `push_remote`, `push_protected`, `push_timeout`, `require_platform`; `kinds`는 필드별 형식 bool·number·int·text·list·order·platform) |
| `GET /api/pool/dispatch` | `{order, slots, decisions}` — 설정된 순서, 실제 적용되는 자리 순서(`slots`: `{slot, name, registered?, unassignable?}`), 최근 배정(`decisions`, 최신 먼저, 최대 200건, 데몬 재기동 때 비워진다). 10.1a |
| `PUT /api/pool-setting` | 위 필드를 쓴다. `null`은 기본값으로 되돌린다(7절의 키). 범위 밖 값이나 형식이 틀린 값은 `400 bad_request`(요청의 모든 필드를 검증한 뒤에만 쓴다), 필드를 하나도 주지 않아도 `400`. `int` 형식은 정수로 떨어지는 값(`3.0`)을 받아 정수(`3`)로 저장한다 |

에이전트 세션의 요청(`actors.from_request(request)["kind"]`가 `agent` 또는
`cflow`)은 approve·reject·revoke·config·worker 레코드 삭제와 `PUT /api/pool-setting` 모두 `403`으로 거절한다. 기준은 borrow
라우트(`api.h_window_borrow`)와 같다. 목록 조회(GET)는 거절하지 않는다.

`unassignable`의 baseline 사유는 기준 실행 문서가 있는 쌍(failed·running·requested)이거나,
문서가 없어도 그 workspace의 풀 대상 pytest 요청이 실제로 대기 중일 때만 나온다
(claunch-7h20e). command 요청만 오는 workspace는 사유로 뜨지 않는다.

## 3. heartbeat

`POST /pool/heartbeat` (worker 토큰)

```json
{
  "protocol": 1,
  "version": "0.42.0",
  "platform": {"os": "linux", "arch": "x86_64", "wsl": true, "python": "3.12.4"},
  "workspaces": ["claunch"],
  "budget": {"total": 4, "sweep_width": 4, "targeted_width": 2},
  "policy_state": {
    "mode": "workstation",
    "eligible": false,
    "reasons": ["idle 42s < min_idle_seconds 300"],
    "input_idle_signal": false
  },
  "config": { "...": "5.1의 설정 (daemons 제외)" },
  "last_change": {"by": "local", "at": "2026-11-26T12:00:00Z"},
  "remote_edit": true,
  "transport": "relay",
  "process_started_at": "2026-12-04T06:50:12Z",
  "leases": [{"lease_id": "l-...", "phase": "testing"}]
}
```

- `policy_state.eligible`: worker 정책(.3)이 지금 새 일을 받을 수 있다고 판정했는가.
  `reasons`는 받을 수 없는 이유(사람이 읽는 문장) 목록이다.
  `input_idle_signal`(bool, 선택, claunch-i5bqz.6 CONTRACT)은 그 플랫폼에 입력
  유휴 신호가 있는가이고, `worker_policy.Decision.input_idle_signal`의 값이다.
  false면 웹 UI가 「입력 유휴 신호 없음」을 표시한다(WSL·헤드리스 Linux는 CPU와
  메모리만으로 판정한다).
- `remote_edit`: 이 데몬에 대한 worker 쪽 「원격 편집 허용」 값
  (`daemons[<이 데몬>].remote_edit`).
- `leases`: worker가 지금 쥐고 있다고 믿는 lease. 각 lease의 만료 시각이 연장된다.

응답 `200`:

```json
{
  "interval": 15,
  "status": "approved",
  "cancel": ["l-..."],
  "config_change": {"change_id": "c-...", "daemon": "yusanghyun-d06", "set": {"mode": "dedicated"}}
}
```

- `interval`: 다음 heartbeat까지의 초(`pool_heartbeat`).
- `cancel`: worker가 쥐고 있다고 보고했지만 데몬 쪽에서는 이미 회수·반납·완료된
  lease. worker는 그 실행을 멈추고 결과를 보내지 않는다.
- `config_change`: 처리되지 않은 원격 설정 변경 요청(5.2). 없으면 키가 없다.

데몬은 heartbeat를 받을 때마다 레코드의 `last_heartbeat`, `version`, `platform`,
`budget`, `policy_state`, `config`, `last_change`, `remote_edit`를 갱신한다.

## 4. lease

### 4.1 job과 lease

등록부는 실행할 일(job)의 대기열과 발급된 lease를 가진다. job을 대기열에 넣는
것은 스케줄러(claunch-i5bqz.4)의 몫이고, 등록부는 `offer(job)`·`withdraw(job_id)`
함수를 제공한다. 이 일감에는 HTTP로 job을 넣는 경로가 없다.

job 필드:

| 필드 | 형식 | 뜻 |
|---|---|---|
| `job_id` | str | 데몬이 붙이는 id (`j-...`). 스케줄러가 줄 때는 `[A-Za-z0-9._-]{1,64}`여야 하고, 아니면 `offer`가 거절한다(결과 파일 이름 `results/<job_id>.json`이 된다) |
| `kind` | `sweep` \| `shard` \| `targeted` | 일의 종류 |
| `workspace` | str | 워크스페이스 이름. worker의 `workspaces`에 있어야 배정된다 |
| `commit` | str | 실행할 commit SHA |
| `tree` | str | 기대 tree hash. worker는 체크아웃 뒤 같은지 확인한다 |
| `ref` | str? | worker가 fetch할 원격 ref 이름 `refs/claunch/pool/<job id>` (10.2, claunch-i5bqz.19) |
| `args` | list[str] | pytest 인자. `@file` 인자는 넣지 않는다(`offer`가 거절한다) |
| `files` | list[str]? | 실행할 테스트 파일 목록(저장소 루트 기준 상대 경로). shard가 쓴다 |
| `shard` | {index, total}? | shard일 때 |
| `require_platform` | {os?, wsl?, python?}? | 이 플랫폼의 worker에만 배정. 생략하면 조건 없음 |
| `timeout` | int? | 실행 상한(초) |
| `exclude_workers` | list[str]? | 이 job을 배정하지 않을 worker id. 반납(4.5)한 worker가 더해진다(claunch-i5bqz.8). worker에게 주는 job에는 싣지 않는다 |
| `origin` | dict | 요청자 정보 (window grant id 등). worker는 해석하지 않고 결과에 그대로 돌려준다 |

- `files`: 스윕 shard는 `tools/sweep.py`의 `shard_plan`이 나눈 파일 목록을
  `pytest @argsfile`로 받는다(Windows의 명령 줄 길이 8191자 제한 때문). `@file`
  인자는 worker로 넘어가지 않는다 — borrow도 `@file` 인자를 거절한다
  (`window_borrow.vet_borrow`). 그래서 job은 목록 자체를 `files`로 싣고, worker가
  자기 체크아웃 밖의 임시 디렉터리에 argsfile을 써서 `@<그 파일>`을 `args` 뒤에
  붙인다. 각 항목은 저장소 안의 상대 경로여야 하고(`..`·절대 경로 거절), worker는
  실행 전에 다시 확인한다.
- `require_platform`: 기본은 조건 없음이다(모든 OS의 worker를 대체 가능한 용량으로
  본다, 상위 이슈의 사용자 결정). 기준 실행(claunch-i5bqz.5)처럼 특정 플랫폼에서만
  의미가 있는 job만 이 필드를 단다. 준 키마다 worker의 `platform`과 같아야 배정된다.
  `python`은 `major.minor`로 비교한다(`"3.12"`는 `3.12.4`와 맞다). `wsl`을 주지
  않으면 WSL 여부를 보지 않는다.
- 워크스페이스별 준비 명령(claunch 저장소는 `uv sync --extra test`)은 job에 싣지
  않는다. worker가 준비 프로토콜(11.3a)로 정한다.
- `command`(claunch-i5bqz.32): pytest가 아닌 요청(`claunch window run -- <명령>`)의
  단어 목록. 있으면 `args`·`files`는 비고, worker는 pytest 대신 이 명령을 실행한다.
  Python 인터프리터 자리는 `{python}` 토큰이다(10.1b).

job 상태: `queued` → `leased` → `done` (또는 회수·반납 시 `queued`로 돌아감,
`withdraw` 시 `withdrawn`).

lease 상태: `active` → `done` | `released` | `expired` | `revoked` | `cancelled`.

### 4.2 lease 수령 (long-poll)

`POST /pool/lease` (worker 토큰)

```json
{"protocol": 1, "wait": 25, "kinds": ["sweep", "shard", "targeted"], "workspaces": ["claunch"]}
```

- `wait`: 대기 상한(초). 0–25. relay 호출 상한(30 s) 안에 들어가게 25로 자른다.
- `kinds`·`workspaces`: 지금 받을 수 있는 종류와 워크스페이스. worker가 budget과
  정책으로 줄여 보낸다. 생략하면 레코드의 값 전체다.

응답:

- `200` `{"lease": {"lease_id", "job": {...4.1의 job...}, "expires_at", "issued_at"}}`
- `204` (본문 없음): `wait` 동안 맞는 job이 없었다. worker는 바로 다시 요청한다.

worker 하나가 lease 여러 개를 동시에 쥘 수 있다. 몇 개를 쥘지는 worker의 budget이
정한다(요청을 몇 개 동시에 열어 두는가).

### 4.3 진행 보고

`POST /pool/lease/{lease_id}/progress` (worker 토큰)

```json
{"protocol": 1, "phase": "testing", "detail": "412/1123"}
```

- `phase`: `fetching` | `checkout` | `setup` | `testing` | `reporting`.
- 응답 `200` `{"expires_at", "cancel": false}`. `cancel: true`면 worker는 실행을
  멈춘다(job이 철회됐다).
- 진행 보고와 heartbeat 모두 lease 만료 시각을 `now + pool_lease_timeout`으로
  연장한다.

### 4.3a 로그 (claunch-i5bqz.26)

worker는 lease의 단계별 출력과 자기 프로세스 로그를 실행 중에 데몬으로 보낸다.
두 경로 모두 worker 토큰으로 인증한다. 조각(piece)의 위치는 **worker가 센 바이트
오프셋**이다(마스킹 전 원문의 UTF-8 바이트 수). 데몬은 저장한 위치와 같은 오프셋의
조각만 받는다.

`POST /pool/lease/{lease_id}/log`

```json
{"protocol": 1, "streams": [
  {"phase": "testing", "offset": 40960, "text": "....F..\n"},
  {"phase": "setup", "from": 1200, "offset": 9000, "text": "..."}]}
```

- 그 lease를 받은 worker만 쓸 수 있다(다른 worker는 `409 lease_not_yours`).
  lease의 상태는 묻지 않는다. 결과 제출·반납 뒤에 도착한 마지막 조각도 받는다.
  없는 lease는 `404 unknown_lease`이다.
- `phase`는 4.3의 다섯 값 중 하나이고, 그 밖의 값은 경로를 만들기 전에 `400`으로
  거절한다. `lease_id`·`worker_id`도 `[A-Za-z0-9._-]{1,64}`(`.`·`..` 제외)만 받는다.
- `text`는 조각당 256 KiB 이하다(넘으면 `413 too_large`). worker는 64 KiB씩,
  한 요청에 192 KiB까지 보낸다.
- `from`은 worker가 버퍼 한도를 넘겨 보내지 못한 구간을 선언한다. `from`은 데몬이
  가진 위치와 같아야 하고, 데몬은 그 자리에 `[N bytes the worker could not send]`
  한 줄을 쓴다.
- 응답 `200` `{"stored": {"<phase>": n}, "refused": ["<phase>"], "active": bool}`.
  `stored`는 단계마다 데몬이 가진 위치(worker 오프셋)이다. 오프셋이 맞지 않은
  단계는 `refused`에 오르고, worker는 `stored`의 위치에서 다시 보낸다.

`POST /pool/worker-log`

```json
{"protocol": 1, "session": "9f2c41aa0b7d3e11", "offset": 0, "text": "..."}
```

- `session`은 worker 프로세스마다 새로 만드는 값이다. 값이 바뀌면 데몬은
  `[worker process restarted at <시각>]` 한 줄을 쓰고 오프셋을 0부터 다시 센다.
- 응답 `200` `{"stored": n, "refused": bool}`.

worker 쪽 동작(`worker_logs.py`):

- lease 출력은 `worker_logs.FLUSH_EVERY`(3초)마다, 그리고 결과 제출·반납 직전에
  남은 것을 최대 10초 동안 보낸다. 각 단계 로그에는 실행한 명령(`$ ...`), 출력,
  종료(`[exit N after Xs]`, 시간 초과는 `[killed: ...]`)가 들어간다. fetching은
  `git fetch` 명령 줄과 git이 거절한 경우 그 마지막 오류 줄을, reporting은
  결과(`[outcome ..., exit ..., ...s]`)를 적는다.
- 프로세스 로그(`claunch.worker`, `claude_launcher` 로거, INFO 이상)는 연결마다
  heartbeat 뒤에 보낸다. 데몬 연결의 상태·오류는 바뀔 때만, 정책 판정은 결과가
  바뀔 때만 적는다. lease 시작·종료와 예외(traceback 포함)도 적는다.
- 보내지 않은 바이트는 스트림마다 1 MiB까지 들고 있다. 넘으면 오래된 것을 버리고
  다음 조각에 `from`을 단다.
- **옛 데몬과의 조합.** 이 경로가 없는 데몬은 `code` 없는 404로 답한다. lease
  로그는 그 lease에서 더 보내지 않고, 프로세스 로그는 그 연결에서 600초 동안 보내지
  않는다. lease는 그대로 진행하고 결과의 `output_tail`도 전과 같다. 옛 worker는 이
  경로를 부르지 않으므로 그 lease의 로그는 비어 있고, lease 목록의 `log_bytes`가 0이다.

마스킹(`log_redact.py`)은 worker가 보내기 전에 한 번, 데몬이 저장하기 전에 한 번
한다. 대상: URL의 userinfo(`https://user:pw@host`), `Authorization` 헤더 값,
`Bearer <token>`, 이름에 token·secret·password·passwd·api key·credential·auth가 든
`name=value`·`name: value`(`::`는 제외해 pytest 노드 id는 남는다), 그리고 worker의
환경변수 중 이름이 그런 것들의 값과 데몬 토큰의 값(6자 이상). 부분 줄은 줄 끝이
오거나 4 KiB를 넘거나 다음 업로드가 올 때까지 기다렸다가 마스킹한다.

조회(데몬 Bearer·쿠키 인증, `/api/pool`과 같다):

- `GET /api/pool/leases/{lease_id}/log` →
  `{lease_id, state, phase, phases: [{phase, size, dropped}], tails: [{phase, text, start, end, size, dropped}]}`.
  `tails`는 단계마다 최근 부분이다.
- `GET /api/pool/leases/{lease_id}/log?phase=testing&offset=N&limit=M` →
  `tails` 대신 `chunk: {phase, text, start, end, size, dropped}`. 오프셋은 데몬
  파일 기준(마커·마스킹 포함)이다. `offset`을 빼면 최근 `limit` 바이트(최대 256 KiB),
  `start`가 `offset`보다 크면 그 사이는 보존 한도로 지워졌다. 레지스트리에서 정리된
  lease도 로그가 남아 있는 동안 답한다.
- `GET /api/pool/workers/{worker_id}/log[?offset=N&limit=M]` → `{worker_id, chunk}`.
- `GET /api/pool/leases`의 각 lease에 `log_bytes`(단계 합계)가 붙는다.
- CLI: `claunch window pool log <lease> [--phase P] [--offset N] [--follow] [--json]`,
  `claunch window pool worker-log <worker> [--follow] [--json]`.

### 4.4 결과 제출

`POST /pool/lease/{lease_id}/result` (worker 토큰)

```json
{
  "protocol": 1,
  "outcome": "passed",
  "exit_code": 0,
  "platform": {"os": "windows", "arch": "x86_64"},
  "commit": "<실행한 SHA>",
  "tree": "<체크아웃에서 잰 tree hash>",
  "duration": 512.3,
  "counts": {"passed": 1120, "failed": 0, "skipped": 3, "errors": 0},
  "output_tail": "<마지막 256 KiB>",
  "junit": "<junit XML, 4 MiB 이하>?",
  "junit_mode": "full | minimal | failed-only | dropped | none",
  "junit_bytes": 4476123,
  "origin": {"...": "job.origin 그대로"}
}
```

- `junit_mode`·`junit_bytes`(claunch-i5bqz.44): `junit`이 무엇인지와 pytest가 쓴 junit 파일의
  원래 크기(바이트, 파일이 없으면 null)다. junit 파일이 `JUNIT_MAX`(4 MiB)를 넘으면 worker는
  파일을 버리지 않고 `minimal`로 다시 쓴다: testcase마다 `classname`·`name`·`file`·`time`을 남기고
  결과는 빈 `<failure/>`·`<error/>` 자식으로, skip은 `type`·`message`(와 collection skip의 사유
  텍스트)를 가진 `<skipped>`로 적는다. 데몬이 junit에서 읽는 것(`pool_baseline.parse_junit`)은
  속성과 자식 태그 이름뿐이라 failed·passed 목록이 원본과 같고, 같은 결과를 받는 요청자
  (`tools/sweep.py`의 `parse_module_seconds`·`parse_skips`, `tools/changed_tests.py`의
  `junit_cases`)도 원본과 같은 시간·skip 사유를 읽는다(xfail은 `type`으로 구별한다).
  `minimal`에서 사라지는 것은 실패 메시지·트레이스백·`system-out`·`line` 등 그 밖의 속성과
  자식이다. `minimal`도 한도를 넘으면 통과·skip testcase를 빼고 failed·error만 담는
  `failed-only`로 보낸다(이 결과로는 `now_passing`이 갱신되지 않고, 요청자에게 간 결과의
  `junit_mode`가 `failed-only`이면 `tools/changed_tests.py`는 영수증의 `module_seconds`·`skips`·
  `slow_new_tests`를, `tools/sweep.py`는 `skips`를 0이 아니라 null(모름)로 둔다. 빌린 실행 기록
  `window.borrowed`에도 `junit_mode`가 적힌다). 파일이 없거나 XML로
  파싱되지 않으면 `dropped`이고 `junit`은 null이다. 명령 job은 `none`이다. 크기가 넘어 `full`이
  아니게 된 lease는 그 lease 로그에 `[junit <크기> bytes, over the <한도> limit: sent as <mode>, <전송 크기> bytes]`
  한 줄을 남긴다 — baseline이 junit 없이 재시도되는 원인이 크기인지 확인하는 방법이다
  (웹 풀 화면의 lease 로그, 또는 worker의 `reporting` 단계 로그). `counts`는 `minimal`·`failed-only`에서도
  원본 전체의 testcase에서 센 값이다. 이 두 필드가 없는 옛 worker의 결과는 4 MiB를 넘는
  junit을 기록 없이 버리므로, 옛 데몬과 새 worker 조합은 축약 junit을 보통의 junit으로 읽고,
  새 데몬과 옛 worker 조합은 필드가 없는 결과를 아래 baseline 문구로 가른다.
- `outcome`: `passed` | `failed` | `error`(실행 준비 실패: fetch·tree 불일치·uv
  실패 등) | `timeout`.
- 본문 상한은 8 MiB다(borrow의 `RESULT_BODY_MAX`와 같다). 데몬 앱 전체의
  `client_max_size`는 이보다 작으므로 `/pool/*` 핸들러는 본문을
  `request.clone(client_max_size=8 MiB)`로 읽는다(borrow의 결과 라우트
  `api.h_peer_window_result`와 같은 방식). 넘으면 `413 too_large`.
- 응답 `200` `{"accepted": true}`. lease는 `done`, job은 `done`이 된다.
- 결과 본문 전체(`output_tail`, `junit` 포함)는 job별 파일
  `<데몬 디렉터리>/pool/results/<job_id>.json`에 쓴다. job(과 `leases.json`)에는
  요약(`outcome`, `exit_code`, `platform`, `commit`, `tree`, `duration`, `counts`,
  `origin`, `worker_id`, `worker`, `submitted_at`)만 남는다.
- 결과 전달(스케줄러 claunch-i5bqz.4와의 계약): 등록부는 완료 콜백(`on_done`)을 한
  번 부르지만, 그것만으로는 전달을 보장하지 않는다(결과 수락과 스케줄러의 처리
  사이에 데몬이 재기동될 수 있다). 그래서 완료된 job은 `acked: false`로 남고,
  스케줄러는 `pending_results()`(수령 확인 전의 완료 job, 제출 순)로 결과를 읽고
  `result_body(job_id)`로 본문 전체를 읽은 뒤 `ack(job_id)`를 부른다. `ack` 전까지
  결과 본문 파일과 job은 정리(`KEEP_FINISHED`) 대상이 아니며, `ack`가 본문 파일을
  지운다. 스케줄러는 기동할 때 `pending_results()`를 한 번 읽는다.

### 4.5 반납

`POST /pool/lease/{lease_id}/release` (worker 토큰)

```json
{"protocol": 1, "reason": "policy: user became active"}
```

lease는 `released`, job은 `queued`로 돌아간다. 응답 `200` `{"released": true}`.
반납한 worker의 id가 그 job의 `exclude_workers`에 더해져, 같은 job은 그 worker에
다시 배정되지 않는다(claunch-i5bqz.8). 다른 worker가 받거나, 받을 worker가 없으면
대기열에 남는다. 만료·회수(4.6)는 제외 목록에 더하지 않는다.

### 4.5a 사람이 lease를 끊는다 (claunch-i5bqz.22)

실행 중인 lease가 진행 없이 오래 남아 worker의 budget을 점유하는데, heartbeat는
계속 오면 만료 회수(4.6)가 동작하지 않는다. worker 전체 회수(revoke)는 그 worker의
다른 실행까지 멈추고 재승인을 요구한다. 그래서 lease 하나를 사람이 끝내는 세 동작을
둔다. worker는 새 프로토콜 없이 4.3·4.6의 `cancel` 경로로 멈춘다.

| 동작 | lease | job | 창 요청(스케줄러) | 기준 실행(10.6) |
|---|---|---|---|---|
| `return` | `active` → `released` | `leased` → `queued`(맨 앞), `exclude_workers += worker` | `on_requeue` → `give_back`: 시도 +1, `pool_max_attempts`에서 `refused` | `_baseline_retry`: 새 기준 job(시도 +1), 한도면 `failed` |
| `skip` | `active` → `cancelled` | `leased` → `withdrawn` | `on_stop` → `give_back`: 시도 +1 | `baselines.fail`(그 플랫폼 `failed`) |
| `reject` | `active` → `cancelled` | `leased` → `withdrawn` | `on_stop` → `refuse`: 이 머신에서 실행 | `baselines.fail` |
| 대기 job `skip` | — (lease 없음) | `queued` → `withdrawn` | `on_stop` → `give_back` | `baselines.fail` |

- **반환**은 4.5의 반납과 같은 규칙이다: 그 worker는 같은 job을 다시 받지 않고,
  다른 worker가 받는다. 여기에 사람의 행위자 기록(`audit`)이 더해진다. 스케줄러가
  설치된 데몬에서는 반환의 `on_requeue` → `give_back`이 그 job을 `withdrawn`으로
  끝내고 다음 시도가 새 `job_id`로 선다 — 표의 job 칸(`queued`)은 그 job 행의
  상태이고, 창 큐에 서는 것은 스케줄러가 다음 시도에 새로 만드는 job이다.
- **건너뛰기**는 「다른 worker나 나중에 다시 시도한다」는 뜻이라 시도를 한 번 더
  센다. **거부**는 「이 회차는 여기서 실행한다」는 뜻이라 시도를 더하지 않고 창
  요청을 즉시 로컬 실행으로 돌린다(`refused` 표시, 10.3).
- **기준 실행 job**(`origin.by: pool-baseline`)의 skip·reject는 그 플랫폼의 기준을
  `failed`로 남긴다. 사람이 `POST /api/pool/baselines/<workspace>/<platform>/rerun`으로
  다시 요청할 때까지 그 플랫폼의 worker는 그 워크스페이스 job을 받지 않는다(10.6).
  반환은 기준을 자동으로 다시 요청한다 — 멈춘 것은 그 worker이지 그 실행의 뜻이
  아니기 때문이다.
- **worker가 멈추는 경로**: lease가 `active`가 아니게 되면 다음 진행 보고가 `410
  lease_gone`, 다음 heartbeat의 `cancel` 목록이 그 lease id를 싣는다(4.3·4.6). worker는
  그 신호로 실행을 끝내고 결과를 보내지 않는다(`worker_lease`, `worker_process`).
- **감사**: lease와 대기 job에 `audit: {action, by, at, reason}`를 남긴다(`by`는
  `user:<이름>` 또는 `user:cli`). `_lease_view`와 `GET /api/pool/leases`가 그대로
  싣는다.

**API** (모두 `person_route` — 세션의 요청은 `403 agent_refused`):

| 라우트 | 본문 | 응답 |
|---|---|---|
| `POST /api/pool/leases/{lease_id}/return` | `{"reason": str?}` | `200 {"action", "lease", "job"}` — lease·job의 새 상태(`_lease_view`) |
| `POST /api/pool/leases/{lease_id}/skip` | 같음 | 같음 |
| `POST /api/pool/leases/{lease_id}/reject` | 같음 | 같음 |
| `POST /api/pool/jobs/{job_id}/skip` | 같음 | `200 {"action", "job"}` — 아직 아무도 받지 않은 대기 job |
| `DELETE /api/pool/leases/{lease_id}` | 없음 | `200 {"lease_id", "removed": true}` — 끝난 lease 레코드 삭제(사람만). 실행 중 lease는 `409 lease_active`(먼저 반환·건너뛰기·거부), 없는 lease는 `404 unknown_lease` |

없는 lease는 `404 unknown_lease`, 이미 끝난 lease는 `410 lease_gone`, 대기 상태가
아닌 job의 skip은 `409 not_waiting`(그 job은 worker가 쥐고 있으니 lease id로 끊는다),
이미 끝난 job은 `410 job_gone`, 모르는 동작은 `400 bad_request`다. `reason`은
200자로 자른다.

**CLI** (사람의 세션에서):

```
claunch window pool leases [--json]
claunch window pool lease <lease_id> return|skip|reject [--reason TEXT] [--json]
claunch window pool job <job_id> skip [--reason TEXT] [--json]
```

`leases`는 실행 중 lease마다 phase·worker·요청자·commit·**배정 뒤 경과와 마지막
진행 보고 뒤 경과**를 보여 준다(정체 판단의 근거). `GET /api/pool/leases`의 각 lease가
`issued_at`·`last_progress_at`을 싣는다 — `last_progress_at`은 진행 보고(그 lease의
`/pool/lease/<id>/progress`, phase·detail)가 올 때마다 갱신된다. heartbeat는 올려 주지
않는다: worker가 heartbeat마다 실행 중인 lease 전부를 실어 보내므로 거기서 갱신하면
정체된 lease도 늘 방금 진행한 것으로 보인다(`expires_at`은 만료 시각이라 정체 판단에
쓰지 않는다).

**웹 UI**: Window 페이지의 풀 구역, 실행 중 lease 행마다 `반환`·`건너뛰기`·`거부`
버튼과 확인 대화상자, phase·배정·마지막 진행 경과. 대기 job 행에는 `로컬로 실행`
버튼(같은 skip 경로)이 있다. 끝난 lease 행과 기준 실행 행, 회수·거절·오프라인 worker
행에는 목록에서 기록을 지우는 `기록 삭제` 버튼과 확인 대화상자가 있다(승인된 online
worker와 실행 중 lease에는 없다). 배정 순서 줄의 사유는 i18n 문구로, 데몬 원문은
tooltip으로 보여 준다.

### 4.6 회수

- **무응답 회수**: lease의 만료 시각이 지나면(진행 보고·heartbeat 모두 없이
  `pool_lease_timeout`초) 등록부의 `reap()`이 lease를 `expired`로, job을
  `queued`로 돌린다. 데몬은 `pool_heartbeat`초마다 `reap()`을 돈다.
- **worker 회수**: 사람이 worker를 revoke하면 그 worker의 active lease가 모두
  `revoked`, job은 `queued`가 된다.
- **job 철회**: 스케줄러가 `withdraw(job_id)`를 부르면 active lease는
  `cancelled`, job은 `withdrawn`이 된다. worker는 다음 진행 보고·heartbeat의
  `cancel`로 알게 된다.
- 회수·철회·반납된 lease에 worker가 보내는 진행 보고·결과는 `410 lease_gone`이다.
  결과는 버려진다.
- **사람이 끊은 lease**(4.5a)도 같은 방식으로 끝난다: `released`(반환)이거나
  `cancelled`(건너뛰기·거부)가 되면 worker는 410과 `cancel` 목록으로 알게 된다.
- **정체한 lease** (claunch-i5bqz.23): heartbeat는 만료 시각만 연장하므로, 진행 보고
  없이 heartbeat만 오는 lease는 `pool_lease_timeout`으로는 회수되지 않는다. 그래서
  `reap()`이 heartbeat와 무관하게 정체 상한을 따로 본다. 기준 시각은 `last_progress_at`
  (없으면 `issued_at`)과 `last_output_at` 중 늦은 것이고, 지난 시간이 상한을 넘으면
  lease는 `expired`, job은 `queued`로 돌아간다. 사유는 lease의 `end_reason`과 job의
  `requeue_reason`에 남는다(`stalled in <phase>: no phase report or output for <s>s
  (limit <s>s), the worker still beats`). 상한은 `testing` 단계 `pool_stall_timeout_testing`
  (기본 7200 s), 나머지 단계 `pool_stall_timeout`(기본 1800 s)이다. 사람이 lease 하나를
  끊는 4.5a는 그대로 남는다.
- **heartbeat의 단계 내 진행** (claunch-i5bqz.23, .26과 합의): `leases[]` 각 항목은 명령이
  실행 중일 때 `output_idle`(초, worker의 monotonic 경과: 마지막 출력 이후)과
  `proc_alive`(bool)를 더 싣는다. 데몬은 `last_output_at = 받은 시각 − output_idle`로
  저장한다. 명령 사이에는 두 필드가 없다.
- **heartbeat의 `activity{}`** (claunch-i5bqz.26.1): `leases[]` 각 항목은 lease가 도는
  동안 `activity`를 싣는다 — `phase_age`(초, 이 단계에 들어온 뒤 worker의 monotonic
  경과), `command`(이 단계의 마지막 명령, worker가 `log_redact`로 가린 뒤 200자),
  `pid`(실행 중인 프로세스가 있을 때), `pytest`(`testing` 단계에서 출력의 `[ NN%]`와
  `collected N items`/`[N items]`를 읽은 `{percent, total}`, 읽은 것만). 데몬은 형식이
  맞는 필드만 lease에 저장하고(나머지는 버린다 — heartbeat는 거절하지 않는다) 받은 시각을
  `activity_at`으로 둔다. `GET /api/pool/leases`가 둘을 그대로 싣는다. `phase_age`는
  `activity_at` 시점의 값이다. 보내지 않는 옛 worker의 lease에는 `activity`가 없다.
  웹 WORKER 화면의 lease 행이 이 값과 `last_output_at`·`proc_alive`를 한 줄로 보이고,
  lease 행과 worker 행의 「로그」 버튼이 위 로그 읽기 경로를 열어 실행 중에는 매
  폴마다 끝에서부터 이어 읽는다. lease가 끝나면 열린 패널은 닫히지 않고 한 번 더
  읽어 worker가 마지막으로 보낸 줄(testing의 끝, reporting의 `[outcome ...]`)까지
  보인 뒤 사람이 닫을 때까지 남는다. 같은 화면의 「끝난 lease」 목록은
  `GET /api/pool/leases`가 싣는 끝난 lease(최근 `KEEP_FINISHED`=50건) 가운데 끝난
  시각이 늦은 10건을 행마다 로그 버튼과 함께 보인다. 그보다 오래된 lease의 로그는
  보존 한도(`pool_log_keep_days`) 안에서 `claunch window pool log <lease>`로 읽는다.
- **데몬 재기동**: job과 lease는 영속되므로(8절) 재기동 뒤에도 같은 `lease_id`가
  유효하다. 데몬은 기동할 때 active lease의 만료 시각을 모두
  `기동 시각 + max(pool_lease_timeout, 300)`초 이후로 미룬다. 300 s는 window 대기자가
  재기동 뒤 다시 붙을 때까지 자리를 지키는 시간(`daemon/window.py`의
  `REATTACH_GRACE`)과 같은 값이다. 그 안에 worker의 heartbeat·진행 보고·결과가
  오면 lease는 이어지고, 오지 않으면 다음 `reap()`이 회수한다.
  정체 판정(`stall_basis`)에도 기동 시각이 들어간다(`restarted_at`): 데몬이 정체
  상한보다 오래 내려가 있었어도 첫 `reap()`은 저장된 진행·출력 시각으로 lease를
  회수하지 않고, 정체 회수는 기동 시각 + 그 단계의 상한 이후에 선다(claunch-i5bqz.27).

## 5. worker 설정 조회와 원격 변경

규칙(claunch-i5bqz.1 「범위 변경」 코멘트): 설정의 정본은 worker의 설정 파일
하나다. 원격 편집은 승인된 데몬이 변경을 요청하고, worker가 적용한 뒤 적용된 값을
보고한다. 여러 데몬과 localhost의 편집이 겹치면 마지막에 적용된 값이 유효하다.

### 5.1 설정 필드 (claunch-i5bqz.3과 합의, 그 이슈의 CONTRACT 코멘트)

파일: `<런처 홈>/worker/config.json` (worker 머신의 런처 홈).

| 필드 | 형식·범위 | 기본값 | 원격 변경 |
|---|---|---|---|
| `mode` | `dedicated` \| `workstation` \| `disabled` | `workstation` | 가능 |
| `min_idle_seconds` | int ≥ 0 | 300 | 가능 |
| `min_free_memory_mb` | int ≥ 0 | 4096 | 가능 |
| `min_free_cpu_pct` | 0–100 | 70 | 가능 |
| `min_free_disk_mb` | int ≥ 0 (0: 검사 안 함) | 15360 | 가능 |
| `slot_idle_days` | ≥ 0 (0: 삭제 안 함) | 7 | 가능 |
| `cpu_count` | int ≥ 1 | 논리 코어 수 | 가능 |
| `cpu_multiplier` | float > 0 | 1.0 | 가능 |
| `budget.total` | int ≥ 1 | (.3이 정함) | 가능 |
| `budget.sweep_width` | int ≥ 1 | (.3이 정함) | 가능 |
| `budget.targeted_width` | int ≥ 1 | (.3이 정함) | 가능 |
| `uv_system_certs` | bool (`true` \| `false`, 숫자 0·1은 거절) | false | 가능 |
| `allow_commands` | bool (`true` \| `false`, 숫자 0·1은 거절) | true | 가능 |
| `daemons[<데몬 이름>].remote_edit` | bool | true | **불가** (localhost에서만) |
| `daemons[<데몬 이름>].verify_tls` (LAN) | bool | true | **불가** (localhost에서만, `--no-verify-tls`) |
| `daemons[<데몬 이름>].relay.verify_tls` (relay) | bool | true | **불가** (localhost에서만, `--no-verify-tls`) |
| `last_change` | `{by: <데몬 이름> \| "local", at: ISO8601 UTC}` | — | worker가 기록 |

값 범위 검사와 적용은 worker 쪽 `worker_config.apply_remote_change(config,
request) -> (새 config, 거절 사유 목록)`이 한다(claunch-i5bqz.3).

`min_free_disk_mb`(claunch-f4ucp)는 체크아웃 슬롯 루트(`<런처 홈>/worker/slots`)가
있는 볼륨의 여유 디스크 기준이다. mode가 `dedicated`이든 `workstation`이든 lease를
받을 때마다 그 볼륨을 새로 측정한다. 기준보다 적으면 worker는 먼저 잠기지 않은
슬롯을 마지막 사용 시각이 오래된 순서로 하나씩 지우고, 기준을 넘으면 멈춘다. 그래도
기준보다 적으면 lease를 받지 않으며 `policy_state`의 code는 `low_disk`, 사유는
`C:\ 9800 MB free, needs 15360 MB` 형식이다. 슬롯의 마지막 사용 시각은 `lock` 옆의
`used` 파일에 기록되고(lease가 슬롯을 잡을 때와 돌려줄 때), 이 파일이 없는 옛 슬롯은
디렉터리·`lock`·`checkout`의 가장 최근 mtime으로 계산한다. `slot_idle_days`보다 오래
쓰이지 않은 잠기지 않은 슬롯은 `worker run` 시작 시점과 lease가 슬롯을 돌려준 뒤에
지운다. 두 정리 모두 기존 삭제 경로(`_remove_free` → `_try_remove`)를 쓰므로 lease가
잠근 슬롯은 지우지 않는다. worker는 heartbeat의 `disk`(`free_mb`, `min_free_mb`,
`path`, `low`)로 측정값과 기준을 보고하고, 데몬은 worker 기록에 그 값을 보관하며
window 페이지의 worker 행이 `여유 / 최소`를 표시한다. 이 필드를 보내지 않는 worker는
「알 수 없음」으로 표시된다.

`uv_system_certs`(claunch-i5bqz.21)가 true이면 worker가 워크스페이스 setup 명령
(`uv sync`)을 `UV_SYSTEM_CERTS=1` 환경에서 실행한다. 사내 TLS 프록시가 자체 인증
기관으로 HTTPS를 가로채는 머신에서 `invalid peer certificate: UnknownIssuer`로
기준 실행이 실패하는 경우에 쓴다. pytest 실행 환경에는 싣지 않는다. worker의 환경에
`UV_SYSTEM_CERTS`가 이미 있으면 그 값이 설정보다 우선한다(설정이 false여도 지우지
않고, true여도 덮어쓰지 않는다). lease는 시작할 때 이 값을 읽으므로 변경은 다음
lease부터 적용되고 실행 중인 lease에는 영향이 없다.

`allow_commands`(claunch-i5bqz.32, .38)는 worker 전체에 하나인 bool이고 기본은 true다.
true이면 worker는 자기가 허용한 워크스페이스에 대해 pytest가 아닌 요청(`claunch window
run`의 명령)을 실행한다. 데몬은 명령 job을 이 값이 true인 worker에만 배정하고
(`worker_pool.commands_allowed`, `_match`, heartbeat의 `config.allow_commands`), false인
worker는 명령 job을 실행 전에 거절한다(result `outcome: error`, 요청은 로컬로 돈다).
pytest 명령은 이 값과 무관하게 pytest job으로 간다(10.1b). 명령은 요청자가 보낸 코드를
그대로 실행하므로, 이 worker로 커밋을 보낼 수 있는 사람을 모두 믿을 수 없으면 false로
둔다.

데몬이 heartbeat의 `config`를 읽는 규칙(`worker_pool.commands_allowed`):

| heartbeat의 `config` | 데몬의 판정 |
|---|---|
| `allow_commands`가 bool | 그 값 (worker가 허용한 워크스페이스에 한해) |
| `allow_commands`가 없고 `command_workspaces`가 목록 (이 변경 전 worker) | 옛 의미 그대로, 목록에 든 워크스페이스만 허용 |
| 둘 다 없음 (명령을 모르는 옛 worker) | 거부 |
| `allow_commands`가 bool이 아님 | 목록이 있으면 목록, 없으면 거부 |

이 변경 전의 worker는 자기 목록 밖의 워크스페이스 명령을 스스로 거절하므로, 데몬이 목록을
옛 의미로 읽어야 그 worker가 실행하지 못할 job을 배정하지 않는다. 값이 없는 worker는
명령 job을 알지 못하므로 거부로 읽는다(이 변경 전과 같음).

worker 설정 파일에 있는 옛 `command_workspaces` 값은 목록의 내용과 빈 목록 여부와
무관하게 읽지 않는다. `allow_commands`는 기본 true로 시작하고, 다음 저장 때 옛 필드는
파일에서 없어진다. 옛 기본값이 빈 목록이어서 빈 목록은 사용자가 고른 값과 구별되지
않고, 사용자 결정(th-d65bab m-9704f1a6)이 기본 true이기 때문이다.

바꾸는 경로는 셋이다: worker 머신의 설정 페이지(Commands 절), `claunch worker config
set allow_commands false`, 데몬 화면의 pool 폼(5.2, 사용자 결정 allow-edit-path).
원격 변경은 그 데몬의 `remote_edit`이 켜져 있을 때만 적용된다
(`worker_config.apply_remote_change`). **한계**: 데몬은 원격 변경을 요청한 주체를
구분하지 못한다. 요청의 주체는 데몬 토큰을 가진 호출자가 스스로 선언한 actor 헤더이고,
에이전트 세션도 같은 토큰을 쓴다. 그래서 「에이전트 세션은 이 필드를 켜지 않는다」는
규칙은 기술적으로 강제되지 않는다 — 막는 장치는 worker의 `remote_edit` 스위치뿐이다.

### 5.2 변경 요청과 전달

사람이 데몬 화면에서 바꾸면 `POST /api/pool/workers/{worker_id}/config`
`{"set": {"mode": "dedicated", "budget": {"total": 2}}}`.

- 데몬은 `set`의 키가 위 표에서 원격 변경 가능한 필드인지만 확인한다(범위 검사는
  worker가 한다). 아닌 키가 있으면 `400 not_remote_editable`.
- 그 worker의 마지막 heartbeat가 `remote_edit: false`였으면 `409 remote_edit_disabled`.
- worker가 `approved`가 아니면 `409 not_approved`.
- 받아들이면 `202` `{"change_id": "c-...", "status": "pending"}`. worker당 대기
  중인 변경은 하나이고, 새 요청은 앞의 대기 요청을 대체한다(앞 요청은
  `superseded`).
- 데몬은 다음 heartbeat 응답의 `config_change`로 요청
  `{"change_id", "daemon": <이 데몬 이름>, "set"}`을 싣는다. worker 쪽 요청 형식
  `{"daemon", "set"}`(.3 CONTRACT)과 같고 `change_id`가 더해진다.
- worker는 `config_change.daemon` 값 대신 그 요청이 도착한 연결의 설정 키
  (`daemons[<키>]`, `claunch worker add-daemon --name`)를 데몬 이름으로 써서
  `apply_remote_change`를 부른다(claunch-i5bqz.2 결정 d2). 인증된 연결이 출처의
  근거이고, worker는 데몬이 스스로 부르는 이름(relay 이름 또는 hostname)을 모른다.
  그래서 `last_change.by`에는 worker 쪽 설정 키가 기록된다. 두 이름을 같게 두려면
  `add-daemon --name`에 데몬의 이름을 준다.

### 5.3 적용 결과 보고

`POST /pool/config/result` (worker 토큰)

```json
{
  "protocol": 1,
  "change_id": "c-...",
  "applied": false,
  "reasons": [{"code": "out_of_range", "field": "min_free_cpu_pct", "detail": "120 > 100"}],
  "config": { "...": "적용 후(또는 거절 후) 설정 전체, daemons 제외" },
  "last_change": {"by": "yusanghyun-d06", "at": "2026-11-26T13:00:00Z"}
}
```

거절 사유 `code`:

| code | 뜻 |
|---|---|
| `unknown_field` | 설정에 없는 필드 |
| `out_of_range` | 범위 밖 값 또는 형식 불일치 |
| `not_remote_editable` | 원격에서 바꿀 수 없는 필드(`daemons.*`, `last_change`) |
| `remote_edit_disabled` | 이 데몬의 `remote_edit`가 false |
| `daemon_not_registered` | 요청한 데몬이 worker 설정에 등록되어 있지 않음(`field`: `daemon`) |
| `bad_request` | 요청 형태 불량(`set`이 비었거나 객체가 아님 등) |

거절이 하나라도 있으면 요청 전체를 적용하지 않는다(부분 적용 없음).
`change_id`는 worker 설정 모듈의 `apply_remote_change`가 보지 않고, 그 함수를 부르는
worker 프로세스가 받은 값을 이 보고에 그대로 싣는다. 응답 `200`
`{"recorded": true}`. 등록부는 변경 요청을 `applied` 또는 `rejected`로 닫고,
레코드의 `config`·`last_change`를 보고 값으로 바꾼다.

## 6. 오류 형식과 코드

모든 오류 응답은 `{"error": "<사람이 읽는 문장>", "code": "<코드>"}`다.

| HTTP | code | 상황 |
|---|---|---|
| 400 | `bad_request` | 본문이 JSON이 아니거나 필수 필드 누락·형식 오류 |
| 400 | `protocol_unsupported` | `protocol`이 데몬이 아는 값(지금 1)이 아님 |
| 400 | `not_remote_editable` | 사람용 config 요청에 원격 변경 불가 필드 |
| 401 | `token_required` | `Authorization: Bearer` 헤더 없음 |
| 401 | `token_mismatch` | 어떤 approved worker의 토큰과도 맞지 않음, 또는 `enroll_secret` 불일치 |
| 403 | `not_approved` | 토큰은 맞지만 worker가 `revoked` |
| 403 | `agent_refused` | 에이전트 세션의 사람용 변경 요청 |
| 404 | `unknown_worker` | 없는 `worker_id` |
| 404 | `unknown_lease` | 없는 `lease_id` (완료 뒤 목록에서 정리된 lease 포함) |
| 404 | `unknown_change` | 그 worker에 대기 중인 `change_id`가 없음 |
| 409 | `lease_not_yours` | 다른 worker의 lease |
| 409 | `not_approved` | 사람용 approve/reject/revoke/config가 현재 상태에서 불가 |
| 409 | `remote_edit_disabled` | 그 worker가 이 데몬의 원격 편집을 껐다 |
| 410 | `lease_gone` | 이미 `expired`·`released`·`revoked`·`cancelled`·`done`인 lease |
| 413 | `too_large` | 결과 본문이 8 MiB 초과 |
| 429 | `too_many_pending` | `pending` 레코드가 32개 이상 (등록 요청 거절) |
| 503 | `pool_disabled` | `pool_enabled`가 false |

## 7. 데몬 설정 키 (`store.DAEMON_DEFAULTS`)

| 키 | 기본값 | 뜻 |
|---|---|---|
| `pool_enabled` | `true` | false면 `/pool/*`이 모두 `503 pool_disabled`. 사람용 목록 API는 동작한다 |
| `pool_heartbeat` | `15` | worker의 heartbeat·pending 재문의 간격(초), 데몬의 `reap()` 간격 |
| `pool_lease_timeout` | `60` | 진행 보고·heartbeat 없이 이 초가 지나면 lease 회수(응답이 끊긴 lease에만 해당. 실행 시간 상한은 `pool_lease_limit`) |
| `pool_lease_limit` | `10800` | lease 하나가 시작부터 끝까지 실행될 수 있는 최대 시간(초, 60–604800). worker가 계속 보고해도 넘으면 worker가 lease의 프로세스 트리를 종료하고 `timeout` 결과를 보낸 뒤 budget을 반납한다. 데몬이 lease 발급 때 job의 `lease_limit`에 싣고, 없는 job(이 키 이전 데몬)에는 worker가 같은 10800을 쓴다. job의 `timeout`도 그대로 적용되어 짧은 쪽이 실행을 끝낸다. `pool_lease_timeout`(무응답 회수)과 다른 값이다 |
| `pool_worker_timeout` | `60` | heartbeat 없이 이 초가 지나면 `liveness: offline` |
| `pool_stall_timeout` | `1800` | `testing` 밖의 단계에서 진행 보고·출력 없이 이 초가 지나면 heartbeat가 와도 lease 회수 (60–604800) |
| `pool_stall_timeout_testing` | `7200` | `testing` 단계의 같은 상한 (60–604800) |
| `pool_stall_timeout_checkout` | `1800` | `checkout` 단계의 같은 상한 (60–604800, claunch-efwmg). 데몬이 lease에 `checkout_seconds`(체크아웃 단계 소요, 성공·실패 모두)를 남기므로 기본값은 그 값을 측정해 다시 정한다 |
| `pool_checkout_repeat` | `2` | 한 lease에서 같은 오류(슬롯 경로를 지운 첫 줄)로 실패한 슬롯이 이 수에 이르면 worker가 슬롯을 더 만들지 않고 lease를 `checkout_failed`와 함께 release한다 (1–64). 데몬은 lease를 `checkout-failed`로 끝내고 `end_reason`에 오류 첫 줄을 남기며, 요청은 이 머신에서 실행한다 |
| `pool_checkout_fail_cooldown` | `3600` | `checkout-failed`로 끝난 worker에게 같은 workspace·commit의 요청을 주지 않는 시간(초, 1–604800). 상태는 `scheduler.json`의 `cooldowns` |
| `pool_baseline_retry_interval` | `300` | 실패한 baseline을 다시 시도하기까지의 최소 간격(초, 1–86400). 횟수는 `pool_max_attempts` |
| `pool_log_lease_bytes` | `2097152` | lease의 testing 단계 로그 한도(바이트). 넘으면 최근 3/4을 남긴다 |
| `pool_log_phase_bytes` | `262144` | 다른 단계 로그 각각의 한도 |
| `pool_log_worker_bytes` | `1048576` | worker 프로세스 로그 한도 |
| `pool_log_keep_days` | `7` | 끝난 lease와 worker의 로그를 이 일수가 지나면 지운다 |
| `pool_log_total_bytes` | `268435456` | 로그 전체가 이보다 크면 오래된 것부터 지운다. 실행 중인 lease는 지우지 않는다 |

웹 UI의 설정 카드(Settings·Window 페이지)는 `PUT /api/pool-setting`으로 위 다섯
키와 10절의 스케줄러 키 여덟 개를 쓴다. 허용 범위: `pool_heartbeat` 1–3600,
`pool_lease_timeout`·`pool_worker_timeout`·`pool_claim_timeout` 1–86400, `pool_lease_limit` 60–604800,
`pool_dispatch_order` 서로 다른 단어 50개까지의 목록(`local`과 worker id, 빈 목록 허용), `pool_max_attempts` 1–20(정수), `pool_push_timeout`
1–3600, `pool_ref_grace` 1–604800, `pool_ref_sweep` 1–86400, `pool_snapshot_untracked` 불리언, `pool_remotes` {workspace 이름 또는 `*`: 1–255자 remote 이름} 매핑, `pool_push_protected` 문자열 50개까지의 목록(빈 목록 허용),
`pool_require_platform` `{os?, wsl?, python?}`(빈 객체는 모든 플랫폼),
`pool_log_lease_bytes` 65536–67108864, `pool_log_phase_bytes` 16384–16777216,
`pool_log_worker_bytes` 16384–67108864, `pool_log_keep_days` 0.04–365,
`pool_log_total_bytes` 1048576–68719476736(바이트 키는 정수). 키 목록과 형식은
`worker_pool.POOL_SETTING_KEYS` 한 곳에 있고 기본값은 `pool_scheduler.DEFAULTS`와 같다.
숫자 칸에 숫자가 아닌 글자(`1e`, `--`)가 들어 있으면 칸의 값은 빈 문자열로 읽히지만 빈 칸이 아니다 —
설정 카드와 worker 정책 폼은 그 입력을 저장·전송하지 않고 필드 이름과 함께 「숫자여야 합니다」를 보인다
(빈 칸은 기본값 복원, 정책 폼에서는 비울 수 있는 필드의 「머신에서 도출」이다).

## 8. 영속 저장

- worker 레코드와 대기 중인 설정 변경은 `<데몬 디렉터리>/pool/workers.json`에,
  job과 lease는 `<데몬 디렉터리>/pool/leases.json`에 원자적 쓰기
  (`atomic.scratch` + `atomic.replace`)로 저장한다. `enroll_secret`은 SHA-256
  해시로만 저장한다. 토큰도 인증에는 해시만 쓰고, 평문은 첫 인증 전까지만(2.3)
  레코드에 있다. 데몬 디렉터리는 런처 홈 아래이므로 테스트 격리 가드
  (`config.RealHomeInTest`)가 적용된다.
- 결과 본문은 `pool/results/<job_id>.json`에 따로 쓴다(4.4). `leases.json`은
  grant·진행 보고·반납·회수마다 다시 쓰이므로 본문을 싣지 않는다. 수령 확인
  (`ack`) 전의 결과는 재기동 뒤에도 `pending_results()`로 다시 읽힌다.
- 로그는 `pool/logs/leases/<lease_id>/<phase>.log`와 `pool/logs/workers/<worker_id>.log`에
  쓰고, 옆의 `<이름>.meta.json`에 지운 바이트 수(`dropped`), worker 오프셋과의 차이
  (`shift`), worker 프로세스 `session`을 둔다. 회수 루프가 600초마다 7절의 보존
  한도를 적용한다(`WorkerPool.sweep_logs`).
- heartbeat가 lease 만료 시각만 연장할 때는 파일을 다시 쓰지 않는다. 재기동 뒤의
  만료 시각은 4.6의 유예가 정한다.
- 스케줄러(.4)가 재기동 뒤 같은 요청을 다시 `offer`하면 job이 둘이 된다. 그래서
  `offer`는 `job_id`를 받을 수 있고, 같은 `job_id`의 job이 이미 있으면 새로 만들지
  않고 그 id를 돌려준다.

## 9. 상태 전이 요약

```
worker:  (register) -> pending --approve--> approved --revoke--> revoked
                              \--reject--> rejected
job:     offer -> queued --lease--> leased --result--> done
                    ^                 |
                    +--release/expire/revoke--+
         queued|leased --withdraw--> withdrawn
lease:   active -> done | released | expired | revoked | cancelled
change:  pending -> applied | rejected | superseded
```

## 10. 스케줄러 (claunch-i5bqz.4, `daemon/pool_scheduler.py`)

스케줄러는 window queue의 요청을 등록부 job으로 바꿔 worker에 넘기고, 결과를 그
요청의 대기자에게 돌려준다. 클라이언트(`test_window.acquire`, `tools/sweep.py`)는
바뀌지 않는다. 스케줄러는 window의 borrow 경로(`WindowManager.borrow` /
`borrow_beat` / `borrow_result` / `borrow_release`)를 내부 차용자 `pool`로 쓰고,
대기자는 지금까지 peer borrow 결과를 받던 경로(`RemoteResult`, `replay_remote`)로
결과를 받는다.

### 10.1 넘기는 요청

- 넘길 수 있는 요청: `borrow_info`가 있고, 클라이언트가 측정 ref(`borrow_info.ref`,
  10.2)를 보고했고, toplevel이 있으며, `rel_cwd`가 비었고, toplevel이 등록된 workspace에
  속하는 요청. ref가 없는 요청(`CLAUNCH_WINDOW_REF=0`, ref가 없는 옛 클라이언트, 스냅샷을 만들지
  못한 요청)은 worker가 가져올 커밋이 없으므로 로컬에서만 돈다. 변경이 있는 트리도 스냅샷
  커밋이 있으면 넘긴다(claunch-i5bqz.19). 스냅샷에 untracked 파일이 있으면 설정
  `pool_snapshot_untracked`가 켜져 있을 때만 넘긴다. 속함은 등록 경로
  안에 있거나(세션 워크트리), 그 저장소의 git worktree인 것이다: 경로 포함이 실패하면
  `git rev-parse --git-common-dir`의 main 체크아웃이 등록된 workspace에 속하는지 본다
  (claunch-i5bqz.18). 지연 스윕의 체크아웃(`<런처 홈>/daemon/sessions/<세션>/scratch/
  delayed-sweep-<id>/<n>/checkout`, detached HEAD)이 이 경로로 풀린다. 결과는 toplevel별로
  기억하고(없음은 30 s), git 호출은 한 번이고 5 s를 넘으면 없음으로 읽는다. `info.pool`이
  false(`CLAUNCH_WINDOW_POOL=0`)이거나 이미 `refused` 표시가 붙은 요청은 넘기지
  않는다.
- 종류: `info.files`가 있으면 shard, 명령 분류가 sweep이면 sweep, 나머지는 표적.
  sweep은 acquire 시점에 바로, 대기 중이면 다음 회차에 넘긴다. shard도 대기 중인
  즉시 넘긴다. 표적도 같은 규칙이다: 종류별 구분은 없고 10.1a의 순서 목록 하나가 자리를 정한다.
- 넘기지 않은 사유: 대기 중인 요청의 `pool.refused`(로컬 실행으로 확정된 사유)와
  `pool.why`(아직 넘기지 않은 사유: 넘길 수 없는 요청의 사유,
  허용·online·정책·플랫폼 worker 없음, 기준 미준비, 슬롯 모두 사용 중)와
  `pool.order`(그 요청이 자리마다 받은 판정, 10.1a)를 스케줄러가
  매 회차 갱신한다. 웹 UI window 화면의 Queue 행이 `pool: <사유>` 태그로 보인다.
- shard는 `pytest_args`에 `@shard-files`를 두고 파일 목록을 `info.files`로 보낸다.
  `@` 인자는 peer borrow가 거절하므로(`window_borrow.vet_borrow`) shard는 풀만
  가져간다. job에는 `@` 인자를 빼고 파일 목록을 붙인다.
- 표적 게이트(`tools/changed_tests.py`, claunch-i5bqz.9, 사용자 결정 d-targeted-gate):
  `test_window.acquire`에 `borrow_args`·`borrow_cwd`를 싣는다. 인자는 선택이 끝난 것이다
  — 모듈 목록, `-m` 표현식, `--deselect`. 이 머신의 `--basetemp`는 뺀다. 표본·시간 예산은
  대기 뒤 이쪽에서 정하므로 worker는 선택 전체를 돌리고, sampling 모드의 영수증은 표본이 선택
  전체일 때와 같은 한 번 통과 모양(`sample: null`)으로 남는다. `borrow_files`는 쓰지 않는다
  (`info.files`가 있으면 shard로 분류되어 대기 없이 넘어간다). `full` 모드는 인자를 싣지 않고 로컬에서만 돈다. 미커밋 변경이 있는
  체크아웃은 `borrow_tree`(게이트가 잰 트리)를 함께 싣는다: 클라이언트가 만든 스냅샷의 트리가
  그 값과 같을 때만 ref를 보고하고(`test_window.acquire`), 다르면(잰 뒤 파일이 바뀜) ref가 없어
  로컬에서만 돈다.
  순서 목록에서 local이 먼저이고 창이 비어 있으면 종전대로 로컬 실행이다.
- 표적 worker 영수증: 로컬 영수증의 키에 더해 `remote`(`machine`, `platform`, `worker`,
  `worker_id`, `job_id`, `python`, `tree`, `duration`)가 붙고 `window.source`가 `borrowed`다.
  판정은 sweep과 같다(10.6): 그 플랫폼의 기존 실패를 뺀 나머지가 모두 통과이면 exit 0이고,
  제외 건수는 영수증 `known_failures` dict `{excluded, nodeids, key, commit}`에 적힌다.
  `--known-failures` 파일을 함께 준 실행은 그 경로를 같은 dict의 `path`에 둔다. worker가 실행한
  트리가 이 실행이 잰 트리와 다르거나 exit가 테스트의 판정이 아니면(0·1·5 밖: 시간 초과,
  오류, lease 소실) 영수증을 남기지 않고 exit 2(cannot_tell)로 끝난다. worker가 결과 없이
  요청을 돌려주면 창이 그 요청을 대기열에 되돌려 로컬 grant로 이어진다(`_await_borrowed`).
  red 실행의 base 비교는 worker 실행에서 하지 않는다.
  기존 실패를 빼는 판정은 게이트 실행에만 선다: `changed_tests.py`가 acquire에
  `borrow_judge`를 주면 borrow info의 `judge`가 job `origin.judge`가 되고, 스케줄러는 그
  표지가 있는 표적 job만 judge한다. 표지 없는 표적(손으로 친 pytest, `replay_remote`)은
  빌려 준 pytest의 exit와 모든 실패를 그대로 두며, `pool.baseline.skipped`가
  `a targeted run keeps every failure`다.
  `remote.tree`는 worker가 체크아웃한 git tree 해시다(`worker_lease.py`가 체크아웃 뒤
  `test_exec.tree_of`로 읽어 lease의 tree와 다르면 release하고, 결과의 `tree`가 그 값이다).
  게이트는 그 값이 자기가 잰 트리와 같을 때만 영수증을 남긴다.
  relay peer borrow(`window_borrow`)도 같은 borrow 인자로 게이트 실행을 가져갈 수 있다. 그
  결과에는 `pool`이 없어 제외가 없고(그 머신의 원 결과 그대로) 영수증의 `remote.worker`·
  `job_id`가 비며 `machine`이 `pool:<worker>`가 아닌 peer 이름이다. 영수증은 이 두 가지를
  `remote.worker`·`job_id`(worker만 채워짐)와 `known_failures`(worker만 있음)로 구분한다.
  `changed_tests.describe`와 `merge_ready`의 증거 줄은 `ran remotely on <worker>
  (<platform>, job <id>)`와 제외 건수를 보인다.
- 용량: 승인되고 online이며 그 workspace를 허용하고 정책상 eligible이고
  `pool_require_platform`에 맞고 그 플랫폼의 기준이 ready인(10.6) worker의
  `budget.total`에서 진행 중 lease와 대기 중 job을 뺀 값. 0이면 넘기지 않는다.
  OS는 조건이 아니다.

### 10.1b 명령 요청 (claunch-i5bqz.32)

`claunch window run -- <명령>`은 대기할 때 `borrow_command`로 명령을 싣는다
(`test_window.command_borrow_info`). 명령이 pytest 실행이면 pytest job으로, 아니면
명령 job으로 분류한다(claunch-i5bqz.38).

- pytest 명령 감지(`test_window.pytest_command`, 표 시험은 `tests/test_window_borrow.py`).
  다음 형태는 pytest 실행으로 분류하고, 인자는 `pytest_args`로 싣고 `command`는 싣지 않는다.
  그러면 이 요청은 conftest의 창 가드가 보내는 손으로 친 표적 pytest와 같은 경로다: 그 플랫폼의 기준
  실행(10.6)이 ready인 worker에만 배정되고, `allow_commands`와 무관하며,
  모든 실패를 남긴다(사용자 결정 d-targeted-gate: `changed_tests` 영수증의 judge 표시가
  있을 때만 기준과 대조).
  - `pytest …`, `py.test …` (경로가 붙어도 됨)
  - `<python> -m pytest …` (인터프리터 경로, `{python}` 토큰)
  - 위 둘 앞에 `uv run [uv 옵션]`이 붙은 형태. 요청자 머신의 동기화 동작만 바꾸는 옵션
    (`--no-sync`, `--frozen`, `--locked`, `--offline`, `--no-progress`, `-q`·`--quiet`,
    `-v`·`--verbose`)은 버린다. worker는 자기 준비 단계(`uv sync --extra test`, 또는
    저장소의 `.claunch/pool.yaml`)로 환경을 만든 뒤 `python -m pytest <인자>`를 직접
    실행하므로(`worker_lease`) 이 옵션을 버려도 실행 결과가 같다.
  - `uv run`의 그 밖의 옵션(`--extra`, `--with`, `--python`, `--group`, `--env-file`, 이
    목록에 없는 옵션)이 붙은 pytest는 실행 환경의 내용을 바꾸는데 worker의 준비 단계가
    같은 환경을 만든다는 보장이 없다. 이 요청은 풀에 내지 않고 로컬에서만 돈다
    (`pool.why`: `its command cannot run on another machine: pytest with uv option
    --extra changes the environment a pool worker would not reproduce; runs locally`).
  - 프로그램은 옵션 뒤 첫 낱말이다(`--extra`처럼 값을 갖는 uv 옵션의 값은 건너뛴다). 그 뒤의
    `pytest` 낱말은 인자이므로 `uv run --extra test python tools/run.py pytest`는
    pytest 실행이 아니고 명령 job이다.
  - pytest로 분류됐어도 worker가 거절할 인자(`-p`, `-c`, `-o`, `--rootdir`처럼 설정·플러그인을
    바꾸는 옵션, 체크아웃 밖 경로, 이식할 수 없는 인자; `test_exec.vet_borrow`와 같은 검사)가
    있으면 풀에 내지 않고 로컬에서만 돈다(`pool.why`: `pytest cannot run on a pool worker: <사유>`).
    `--` 이후의 낱말은 그대로 `pytest_args`로 간다.
  - 인식하지 못하는 형태는 pytest 실행으로 분류하지 않는다: 셸 문자열(`bash -c "pytest"`),
    스크립트 안의 pytest, 환경변수 접두(`FOO=1 pytest`), 인터프리터 옵션이 붙은
    `python -u -m pytest`. 이 요청은 아래 명령 job으로 남는다.
  - 로컬에서 도는 경우 `window run`은 원래 명령 전체(`uv run --no-sync pytest …`)를 그대로
    실행한다. 풀이 돌려준 결과는 명령 job과 같은 모양으로 재생한다: 출력은 stdout,
    `window run: REMOTE RESULT exit <n> on <machine> (<platform>, tree <12자>)`는
    stderr, 종료 코드는 pytest의 exit다. 한 가지 차이로, peer borrow
    (`window_borrow.recipe`)는 pytest 요청으로 분류된 `window run`도 받을 수 있다.

pytest가 아닌 실행기(예: gds6의 테스트 실행기)가 창을 요청하는 경로는 다음과 같다.

- 이식: 첫 단어가 Python 인터프리터이면 `{python}` 토큰으로 바꾼다(worker가 자기
  인터프리터로 되돌린다). 인자 전체가 저장소 안의 절대 경로이면(`--opt=` 값 포함) 저장소
  상대 경로로 바꾼다. 다음 중 하나가 있으면 `command`가 비고 `command_why`가 사유를
  적으며, 그 요청은 로컬에서만 돈다(`pool.why`: `its command cannot run on another
  machine: …`).
  - 저장소 밖의 절대 경로 프로그램, 또는 저장소 밖 경로를 가리키는 인자
  - 인자 안에 섞인 절대 경로: 셸 문자열(`bash -c 'pytest > /home/x/o.txt'`), `KEY=/abs`,
    리다이렉션. `/dev/null`·`/dev/stdout`·`/dev/stderr`·`/dev/stdin`만 예외다.
  - 환경변수 참조(`$NAME`, `${NAME}`, `%NAME%`): worker의 셸이나 프로그램은 그 값을
    worker의 환경에서 푼다.

  측정 ref는 pytest 요청과 같다(10.2).
- 명령이 쓰는 파일은 worker의 체크아웃에 생기고 요청 머신으로 돌아오지 않는다. 돌아오는
  것은 stdout·stderr와 exit뿐이다. 결과를 파일로 남기는 실행기는 원격 실행에서 그 파일
  대신 `REMOTE RESULT` 줄(아래 결과 항목)의 exit를 판정으로 읽어야 한다(gds6는 gds6-goul).
- 배정: `allow_commands`(5.1)가 true인 worker만 자리가 된다. 없으면
  `pool.why`가 `it is a command, not pytest, and no worker allows commands for
  workspace <이름>`이다. 기준 실행(10.6)의 준비 여부는 보지 않고, 결과를 judge하지
  않는다(사용자 결정 a-baseline: 기준 실행을 요구하지 않는다).
- peer borrow(`window_borrow.recipe`)는 명령 요청을 받지 않는다(`it is not a pytest run`).
- 결과: worker가 명령의 출력과 exit를 돌려주고, 요청자 `window run`은 출력을 stdout에
  쓴 뒤 stderr에 `window run: REMOTE RESULT exit <n> on <machine> (<platform>, tree
  <12자>)`를 남기고 그 exit로 끝난다. 명령의 exit 0은 `passed`, 그 밖은 `failed`다.
  `error`는 요청을 로컬로 되돌리므로 준비 실패와 거절에만 쓴다.

### 10.1a 배정 순서 (claunch-i5bqz.24)

실행 자리 `local`과 worker들을 한 줄로 나열한 순서 목록(`pool_dispatch_order`) 하나를 모든 실행 종류
(스윕·shard·표적·프리뷰·트레인 접두)에 같은 순서로 쓴다(사용자 결정 d-pool-priority B안,
d-pool-targeted-wait 대기 없음). 이전의 「스윕은 worker 먼저, 표적은 local 먼저에 120초 대기」
구분은 없다. `pool_targeted_after`는 없어졌고 저장된 옛 값은 읽지 않는다.

- 판정(`PoolScheduler.place`): 순서 목록 앞에서부터 요청을 받을 빈 용량이 있는 첫 자리에 기다리지 않고
  배정한다. 찬 자리는 건너뛴다. worker 자리가 비었다는 것은 승인·online·정책·플랫폼·workspace·기준 실행
  완료 조건(`worker_gate`·`workspace_gate`)을 통과하고, 그 요청을 놓은 적이 없으며, 그 worker의 budget
  (`worker_free`: 총량 − 진행 lease − 그 worker에 정해진 대기 job − 정해졌으나 아직 offer하지 않은 요청)과
  `capacity`가 남았다는 뜻이다. local 자리가 비었다는 것은 window가 이 요청을 지금 부여할 수 있다는
  뜻이다(`WindowManager._local_free`: `_blocker`가 없고 앞서는 대기 요청이 없음).
- 획득 시점(`wants`)에 판정하고, 빈 자리가 없어 대기열에 남은 요청은 매 회차 다시 판정한다. 정해진 worker는
  job의 `only_workers`로 고정되어 다른 worker가 그 job을 가져가지 않는다. 그 worker가 `pool_claim_timeout` 안에
  가져가지 않으면 돌려받아 다시 판정한다(시도 횟수에 든다).
- 목록과 등록의 불일치: 목록에 없는 등록 worker(편집 뒤 새로 승인된 것 포함)는 목록 뒤에 등록 순서로 붙고,
  목록이 local을 빼면 local이 마지막이다. 목록에 있으나 등록에 없는 id는 건너뛰고 화면에 「등록 안 됨」으로
  남으며 웹 UI의 제거 버튼으로 지운다. 저장은 형식 오류와 중복 항목을 거절한다.
- 자격이 없는 요청(`ineligible`이 사유를 내는 것: 측정 ref 없음, 하위 디렉터리 실행, 등록되지 않은 저장소,
  시도 초과 등)은 목록과 무관하게 local에서 돈다. 이 일감은 그 규칙을 바꾸지 않는다.
- 기록: 배정마다 `{at, grant_id, cls, kind, label, slot, slots}`를 남기고 `slots`는 본 자리마다
  `{slot, name, code, why, taken}`이다. `code`는 `free`(빈 자리), `full`(local이 참), `budget`,
  `released`(그 worker가 놓은 요청), `unregistered`, worker 조건의 코드(`not_approved`·`offline`·`policy`·`platform`·
  `workspace`·`baseline`), `later`(앞 자리가 이미 가져가 보지 않음), `ineligible`이다. 대기 중인 요청의 판정은
  window 행의 `pool.order`, 끝난 배정은 `GET /api/pool/dispatch`의 `decisions`(최대 200건)이고 웹 UI의
  WORKER 화면 「배정 순서」 카드가 둘을 보인다. 그 카드가 순서 목록을 편집한다(위·아래 이동, 등록 안 된 자리
  제거, 초기화).

### 10.2 측정 ref와 push (claunch-i5bqz.19)

worker가 가져갈 커밋은 요청이 스스로 보고한다. 요청마다 클라이언트(`test_window.acquire`,
`claude_launcher/pool_ref.py`)가 로컬 ref `refs/claunch/window/<토큰>`을 만들어
`borrow_info.ref`로 보고한다: `{name, commit, tree, snapshot, untracked, untracked_total}`.
토큰은 요청마다 다르므로 같은 이름이 다른 커밋을 가리키는 일이 없고, 강제 push가 필요한
일도 없다. `CLAUNCH_WINDOW_REF=0`이면 ref를 보고하지 않는다(그 요청은 대리 실행에서 빠진다).

- 작업 트리가 깨끗하면 ref는 HEAD를 가리킨다. 커밋을 만들지 않는다. 내용을 바꾸지 않은
  변경(파일 touch)도 같다.
- 변경이 있으면 스냅샷 커밋이다: 부모는 HEAD이고 트리는 작업 디렉터리의 내용(추적 파일의
  변경과 `.gitignore`가 제외하지 않는 untracked 파일)이다. 빈 임시 index에서 `add -A`와
  `write-tree`, `commit-tree`로 만들므로 브랜치·사용자 index·작업 트리를 건드리지 않는다
  (`changed_tests.worktree_tree`와 같은 방식이라 같은 내용은 같은 트리다). 스냅샷은 쌓이지
  않는다: 요청마다 HEAD의 자식 하나이고 이전 스냅샷 위에 얹지 않는다. 스냅샷이 담은
  untracked 파일 수(`untracked_total`)와 이름(최대 100개, `untracked`)이 대기열 행과 영수증에
  보인다. `CLAUNCH_WINDOW_SNAPSHOT_UNTRACKED=0`이면 클라이언트가 untracked를 담지 않는다. 데몬의
  `pool_snapshot_untracked`를 끄면 untracked가 든 스냅샷은 worker에 넘기지 않고 로컬에서
  돈다(자격 증명이 든 파일이 remote로 나가지 않게 하는 설정).
- worker에 넘기기로 확정된 뒤(용량 있는 worker가 있고 window의 borrow가 성립한 뒤), offer
  직전에 그 커밋을 `git push <그 workspace의 remote> <commit>:refs/claunch/pool/<job id>`로
  보낸다. 강제 push는 하지 않는다. `GIT_TERMINAL_PROMPT=0`과 `pool_push_timeout`을 건다.
  로컬에서 끝나는 요청은 push하지 않는다. 사용자의 작업 브랜치는 어떤 경우에도 push하지
  않는다(.18까지의 브랜치 push·detached ref 선택·protected 판정은 이 경로로 대체되어
  없어졌다). worker는 job의 `ref`(`refs/claunch/pool/<job id>`)를 fetch해 커밋을
  체크아웃하고 트리 해시를 lease의 `tree`와 대조한다(`worker_lease.py`, 11.3).
- push할 remote는 `pool_remotes`에서 요청 체크아웃의 workspace 항목, 없으면 `*` 항목, 그것도
  없으면 `origin`이다. worker는 자기 clone의 remote(workspace 설정 `remote`, 기본 `origin`)에서
  fetch하므로, 이름이 같아도 두 쪽이 다른 저장소를 가리킬 수 있다(claunch-r1u0c: 보내는 쪽
  `origin`은 github.com, worker clone의 `origin`은 github.ncsoft.com이었다). 그래서 job은
  push한 remote의 이름과 URL을 `push: {remote, url}`로 싣고(URL의 userinfo는 뗀다,
  `pool_ref.public_url`), worker는 그 URL과 자기 remote의 URL을 호스트·경로로 대조한다
  (`pool_ref.repo_key`). 다르면 fetching 단계 로그에 두 URL을 적고, fetch가 실패하면
  반려 사유 `commit not available: ...`에 두 URL을 함께 적는다. 커밋이 이미 clone에 있으면
  대조 결과와 관계없이 진행한다. `push`가 없는 job(이전 데몬)은 대조하지 않는다.
- 실측(2026-12-02, GitHub Enterprise `github.ncsoft.com`): 브랜치 밖 이름공간 `refs/claunch/pool/*`
  에 이 계정이 push·fetch·삭제할 수 있다. 같은 ref를 무관한 커밋으로 옮기는 push는
  non-fast-forward로 거절된다. remote에는 `refs/claunch/preview/*`(트레인 프리뷰)가 이미
  있다. push가 CI를 시작하는지, remote의 ref 개수 상한은 실측하지 않았다.
- 다음 경우에는 그 요청을 `refused`로 표시하고 borrow를 풀어 로컬에서 실행하게 한다:
  그 remote가 없음, 커밋이 ref의 트리와 다름(객체가 사라짐), push 거절·시간 초과.
- 정리(자동): job이 끝나면(결과 전달, 반납·회수·취소로 요청이 큐로 돌아감, 재시도 소진)
  그 remote ref를 삭제한다. 삭제는 `git push <remote> :<ref>`이고 실패하면 스케줄러 상태
  (`scheduler.json`의 `garbage`)에 남아 다음 회차에 다시 시도한다(5회까지). 요청이 큐를
  떠나면 로컬 `refs/claunch/window/<토큰>`도 지운다. 데몬 재기동·크래시로 남은 ref는 주기
  점검(`pool_ref_sweep`초마다)이 찾는다: 어느 요청·job도 가리키지 않는 ref가
  `pool_ref_grace`초 동안 계속 그렇게 보이면 삭제한다(push가 진행 중인 ref를 지우지 않기
  위한 유예). 점검은 등록된 workspace의 저장소마다 `refs/claunch/window/*`와 remote의
  `refs/claunch/pool/*`만 보고, 그 밖의 ref(`refs/claunch/preview/*`, 브랜치)는 어떤 경로로도
  지우지 않는다. preview ref는 이 자동 경로가 지우지 않지만 회수 주체가 따로 있다 —
  `claunch window refs --preview [--older-than N] [--clean [--apply]]`(기본 계획, 삭제는 사람만,
  14일 기본값)이고 정본은 `daemon/preview_refs.py`다(claunch-c3o8x).
- 정리(수동): `GET /api/pool/refs`가 ref 목록과 상태(`live`, `orphan`, `unreachable`)를 낸다.
  `POST /api/pool/refs/cleanup {apply, refs}`는 orphan만 삭제한다(`refs` 없음 = 모든
  orphan, `apply` 없음 = 무엇이 지워질지만). 요청·job이 가리키는 ref와 풀 이름공간 밖의 ref는
  거절한다. 삭제는 사람의 것이다: 세션(agent)의 요청은 403 `agent_refused`이고, 세션은 목록만
  읽고 orphan을 발견하면 사용자에게 알린다. CLI는 `claunch window refs [--all]`(목록)과
  `claunch window refs --clean [--apply]`(기본 dry-run)이고, 웹 UI의 Pool 화면에 목록과
  삭제 버튼이 있다.
- 프리뷰 테스트(`tools/preview_land.py`)와 지연 스윕은 같은 경로를 쓴다: grant를 먼저 잡지 않고
  `changed_tests`/`sweep.py`가 자기 요청을 큐에 세우므로 그 체크아웃(detached HEAD의 로컬 커밋이나
  병합한 작업 트리)의 측정 ref가 worker에 실려 간다. 병합 트레인의 측정(`MergeTrainClock`,
  `--train`)도 같은 경로를 탄다(claunch-i5bqz.19.1): `merge_train.run_train`은 트레인 전체 grant를
  잡지 않고, 도구의 환경에 요청 기본값(`CLAUNCH_WINDOW_PRIORITY=-1`·`CLAUNCH_WINDOW_WAIT`·
  `CLAUNCH_WINDOW_MAX_WORKERS`)과 `CLAUNCH_WINDOW_REQUESTED_BY=merge-train`을 싣는다. 접두 후보마다
  안쪽 `changed_tests`의 acquire가 자기 요청을 큐에 세우고, 그 작업 트리는 깨끗하며 HEAD가 병합
  커밋이므로 측정 ref는 그 커밋이다(원격 브랜치에 없는 로컬 커밋이 `refs/claunch/pool/<job id>`로
  push되고 job이 끝나면 지워진다). 우선순위 -1, 폭, 요청자 이름은 예전 grant와 같고, 같은 저장소에서
  트레인이 하나만 도는 규칙은 클럭의 `pick`이 정한다. 요청 기본값은 그 요청 하나에만 쓰이고 측정
  pytest의 환경에는 넘어가지 않는다(`WindowGrant.child_env`). 접두 요청도 10.1a의 순서 목록을 따른다:
  local이 차 있으면 기다리지 않고 worker로 간다. worker 인프라 실패
  (lease 종료·`error` 결과·claim timeout)는 요청을 window queue로 돌려 로컬 grant로 실행하므로 트레인이
  빨갛게 되지 않는다. 영수증의 `grants`가 경로(`per-prefix`/`train-wide`)와 접두별 실행 위치·제외된 알려진
  실패 수(`train-window:` 줄; 공백이 든 worker 이름은 `_`로 바꿔 한 토큰으로 적는다)를 싣는다. 이 줄은 측정 직후 그 tree의 가장 새 영수증을 읽으므로, 이번 측정이 영수증 없이 끝나면(cannot tell) 같은 tree의 이전 영수증 값이 찍힌다 — 표시용이고 판정은 읽지 않는다. `test_window.py`에 요청 기본값 env가 없는 체크아웃은 예전의
  트레인 전체 grant 경로를 쓴다(`merge_train.supports_window_env`).
  `use_preview_test=false`·`emergency_merge=true`의 기존 동작은 바뀌지 않는다.
- 비용(실측, 2026-12-02, 이 저장소, 변경이 있는 작업 트리): 스냅샷 생성은 `acquire`당 0.30 s
  (콜드 캐시 첫 회 1.0 s)이고 풀에 worker가 없어도 든다. 깨끗한 트리는 `git status`만 든다.
- 로컬 ref의 삭제(자동): 요청이 끝나면 클라이언트가 자기 ref를 지운다 — grant의 `release`·
  `handoff`, 원격 결과나 거절·오류로 grant 없이 끝나는 경로(`test_window.acquire`).
  데몬은 대기 중에 사라진 요청의 ref(`_drop_local`)와 위 주기 점검으로 누락분을 거둔다. 이 머신에서
  실행 중인 요청의 로컬 ref는 데몬이 추적하지 않아 목록에 `orphan`으로 보일 수 있고, 지워도 실행에는
  영향이 없다.
- 정리 작업의 위치: 원격 삭제·주기 점검은 `_pass`가 아니라 별도 태스크(`cleanup_once`)에서 돌고,
  git은 스레드에서 돌되 스레드는 스케줄러의 dict를 읽거나 쓰지 않는다(루프가 사본 `_plan`을 떠 넘기고
  결과 `_stamp`는 루프에서 적는다). 원격이 응답하지 않아도 loan의 beat와 결과 전달은 멈추지 않는다.
- 대기열 행과 영수증: 행의 `pool.ref`가 `{snapshot, untracked_total, untracked(최대 20)}`을 싣고
  웹 창 화면이 「snapshot, N untracked」 태그로 보인다. 영수증은 `window.borrowed.pool.ref`에
  `{commit, tree, snapshot, untracked_total, untracked}`를 남긴다.

### 10.3 회수와 재시도

- lease 만료·반납·회수(`on_requeue`), `error` 결과, `pool_claim_timeout`초 안에
  아무 worker도 가져가지 않은 job은 withdraw하고 borrow를 풀어 요청을 window
  queue의 원래 자리로 돌린다. 이것은 시도 1회로 센다.
- job id는 `<grant_id>.<시도>`다. 시도가 `pool_max_attempts`에 이르면 그 요청을
  `refused`로 표시하고 이후 로컬에서만 실행한다.
- 반납(4.5)으로 돌아온 요청은 반납한 worker를 기억한다(claunch-i5bqz.8). 다음
  시도의 job은 그 worker들을 `exclude_workers`로 싣고, 용량 계산도 그 worker를
  빼고 센다. 남는 worker가 없으면 그 요청은 넘기지 않으므로 window queue에서
  로컬 grant를 받는다. 만료·회수·`error` 결과는 제외하지 않는다.
- 대기자가 취소되면(window의 borrow beat가 실패하면) job을 withdraw한다.

### 10.7 사람이 요청을 풀에서 빼는 경로 (claunch-i5bqz.22)

4.5a의 세 동작이 스케줄러 쪽에서 무엇을 하는지의 계약이다. 등록부(`worker_pool`)는
lease와 job만 옮기고, 창 요청의 처분은 스케줄러 훅이 한다 — 등록부가 스케줄러를
아는 유일한 자리다(훅이 없으면 등록부 전이만 한다).

- **`on_stop(job, action, reason)`** — 사람이 lease나 대기 job을 끝냈을 때
  (`intervene`의 `skip`/`reject`, `skip_waiting`, 둘 다 job을 `withdrawn`으로 만들고
  부른다). 스케줄러는 `origin.by`로 갈래를 나눈다:
  - `pool-baseline` — `baselines.fail(workspace, key, why)`. skip과 reject를 가르지
    않는다: 둘 다 이 실행의 결과를 쓰지 않는다고 사람이 정한 것이다. 반환은 이
    훅을 지나지 않는다(lease가 `released`라 `on_requeue` → `_baseline_retry`).
    끊은 job이 그 플랫폼의 **현재 run이 아니면**(사람이 그 사이 rerun을 눌러 새
    job_id가 실렸거나 run이 이미 끝났다) 그 run은 건드리지 않고
    `log.warning("... has no run of its own on <workspace>/<key>; left as it is")`
    한 줄만 남긴다 — 다른 실행의 결과를 이 job의 운명으로 덮지 않는다. lease와
    job은 등록부가 이미 옮겼으므로 사람의 끊기는 그대로 유효하다.
  - 이 스케줄러의 job(`origin.by: window`) — `lease → job → origin.grant_id`로 창
    요청을 찾고, `loans[grant_id].job_id`가 그 job인지 대조한다(`_loan_of`).
    `skip`은 `give_back`(시도 +1, `pool_note` 갱신), `reject`는 `refuse`(로컬 실행,
    `pool_note.refused`)다.
  - 다른 주체의 job — 건드리지 않는다(`on_done`·`on_requeue`와 같은 경계).
- **loan이 없을 때** — 창 요청이 이미 떠났거나(`_forget`), 애초에 이 스케줄러의
  job이 아니다. job은 이미 `withdrawn`이고 요청을 기다리는 사람은 없다. 남을 수 있는
  것은 그 job이 만든 측정 ref(`refs/claunch/pool/<job id>`)다: 등록부 job의 `ref`와
  워크스페이스의 등록 체크아웃으로 `_discard`를 예약해 `_collect`가 지운다. 체크아웃을
  알 수 없으면 예약하지 않고, `sweep_refs`가 고아로 보고 `pool_ref_grace` 뒤 지운다
  (10.2).
- **반환의 시도 계수** — 반환은 4.5 반납과 같은 `give_back`을 지나므로 시도를 한 번
  더 센다. 같은 worker가 반복해서 멈추는 요청은 `pool_max_attempts`에서 `refused`가
  되어 로컬에서만 실행된다.
- **정체 판단의 근거** — `GET /api/pool/leases`의 lease는 `issued_at`,
  `last_progress_at`, `phase`, `detail`을 싣는다. 사람은 그 값으로 끊을 lease를 고르고,
  감사(`audit{action, by, at, reason}`)가 lease에 남는다.

### 10.4 결과 전달

- 결과 본문을 window 결과 형식으로 바꿔 `borrow_result`에 넘긴다. `machine`은
  `pool:<worker 이름>`이고 `worker`·`worker_id`·`pool{job_id, kind, platform,
  outcome}`을 덧붙인다. `tools/sweep.py`의 영수증 `borrowed`가 `worker`·
  `worker_id`·`pool`을 싣는다.
- window가 결과를 받으면 `ack`한다. 대기자가 아직 받을 수 없으면 ack하지 않고 다음
  회차에 다시 넘긴다. 데몬 기동 시 `pending_results()`를 먼저 처리한다.
- 스케줄러가 만든 job은 `origin.by: "window"`를 싣는다. 그 표시가 없는 job(다른 offer 주체)의 결과·반납은 건드리지 않고 ack하지 않는다.
- 대여 상태는 `<pool 디렉터리>/scheduler.json`에 남는다.

### 10.5 설정 키

| 키 | 기본값 | 뜻 |
|---|---|---|
| `pool_schedule` | `true` | false면 스케줄러가 아무 요청도 넘기지 않는다 |
| `pool_dispatch_order` | `[]` | 요청이 가는 자리의 순서(`local`과 worker id). 빈 목록은 local 먼저, 이어서 등록 순서의 worker. 10.1a |
| `pool_max_attempts` | `2` | 요청 하나를 worker에 넘기는 최대 횟수 |
| `pool_claim_timeout` | `120` | offer한 job을 아무도 가져가지 않으면 돌려받는 시간(초) |
| `pool_remotes` | `{}` | 측정 ref를 push할 remote. `{<workspace 이름>: <remote 이름>, "*": <나머지 workspace>}` 매핑이고, 항목도 `*`도 없는 workspace는 `origin`을 쓴다(claunch-r1u0c). 옛 키 `pool_push_remote`(문자열)는 데몬이 시작할 때 `store.migrate_pool_remotes`가 `*`로 옮기고 지운다. 이미 `*`가 있으면 그 값을 유지하고 옛 값은 버린다. 코드는 옛 키를 읽지 않는다. 웹 설정 칸은 `claude-launcher=github.ncsoft.com, *=origin` 형식의 한 줄로 읽고 쓴다. 키는 `claunch workspace list`가 보여 주는 이름이고, worker 로그의 `targeted job <id> of <workspace>`에 찍히는 값과 같다. 값은 그 workspace 체크아웃의 remote 이름(`git remote -v`)이고 URL이 아니다. 어느 workspace 이름도 아닌 키는 데몬 로그에 경고로 한 번 남는다. 이 remote는 push, ref 삭제, 기준 실행의 기본 브랜치 조회에 모두 쓰인다 |
| `pool_push_protected` | `["master", "main"]` | remote에 HEAD가 없을 때 기준 실행(10.6)이 측정하는 브랜치 후보. 요청의 push에는 쓰지 않는다 |
| `pool_push_timeout` | `60` | push·삭제 시간 상한(초) |
| `pool_ref_grace` | `900` | 어느 요청·job도 가리키지 않는 ref를 지우기 전 유예(초) |
| `pool_ref_sweep` | `300` | 그 ref를 찾는 주기 점검의 간격(초) |
| `pool_snapshot_untracked` | `true` | false면 untracked 파일이 든 스냅샷을 worker에 넘기지 않는다 |
| `pool_require_platform` | `{}` | 모든 job에 싣는 `require_platform`. 형식은 4.1의 객체 하나 `{os?, wsl?, python?}`(목록 아님). 빈 객체·미설정이면 조건 없음(모든 플랫폼). 객체가 아닌 값은 빈 객체로 읽는다. 판정 규칙: `os`가 있으면 같아야 하고, `wsl` 키가 있으면 참·거짓이 같아야 하고, `python`이 있으면 major.minor가 같아야 한다(`worker_pool.platform_matches`). 기준 job은 이 규칙으로 자기 플랫폼 키에 고정된다(10.6) |

`pool_enabled` true(기본값)라도 승인된 worker가 없으면 window queue는 지금과 같이
로컬에서 돈다(`tests/test_pool_scheduler.py`가 고정한다).

### 10.6 플랫폼별 기준 실행과 기존 실패 목록 (claunch-i5bqz.5)

worker의 플랫폼에서만 실패하는 테스트가 있으면 그 worker가 돌린 스윕이 회차 변경과
무관하게 red가 된다. 그래서 플랫폼마다 기본 브랜치 tip을 한 번 돌려 그 실패를
**기존 실패 목록**으로 두고, 그 플랫폼의 결과에서는 목록 밖 실패만 판정에 센다.
코드는 `daemon/pool_baseline.py`(저장소·junit 판독·판정)와
`daemon/pool_scheduler.py`(요청·배정·전달)에 있다.

**플랫폼 키.** `worker_pool.platform_key`: `<os>[-wsl]-py<major.minor>`
(예: `windows-py3.12`, `linux-wsl-py3.12`). 등록·heartbeat의 `platform`(4.1)에서 만든다.
목록의 단위는 (workspace, 플랫폼 키)다. 인자는 키에 들어가지 않는다 — 인자가 다른
스윕·shard도 같은 목록을 쓰고, 기준이 어떤 인자로 돌았는지는 기록만 한다(사용자 결정
d-args). 목록은 제외에만 쓰이므로 기준에서 실패하지 않은 테스트의 실패는 항상 센다.

**기준 실행의 계기와 내용.**
- 스케줄러가 요청을 볼 때(acquire의 `wants`, 매 회차) worker 자리를 살피게 되면 그 요청의
  workspace를 허용하는 승인·online worker 중 그 (workspace, 키)의 문서가 없는 것이
  있으면 기준을 요청한다. 요청이 한 번도 오지 않은 workspace에는 기준이 생기지 않는다.
- 인자: 계기가 된 요청의 `pytest_args`에서 `@file`을 뺀 것. 표적 요청이 계기면 그 인자는
  일부 테스트의 선택이라 쓰지 않고 `-q -m "<test_tiers.SWEEP_EXPR>"`(`TARGETED_BASELINE_ARGS`)로
  돈다. 경로 인자를 두지 않아 workspace의 pytest `testpaths`가 전체를 정한다(`tests/`가
  없는 workspace의 기준 실행이 exit 4로 failed가 되어 그 플랫폼을 막지 않는다). `-m` 식은
  스윕과 같아 표적이 계기인 기준도 스윕 기준과 같은 집합을 잰다. shard가 계기면 파일
  목록 없이 돌므로 pytest의 `testpaths` 전체를 돈다.
- 체크아웃: git을 부르는 자리는 workspace의 등록 경로(`workspaces.get`)이고, 없으면
  계기가 된 요청의 체크아웃(문서의 `toplevel`)이다. 요청자는 대개 세션 워크트리라
  세션이 끝나면 지워지므로 등록 경로를 먼저 쓴다. 둘 다 없으면 `failed`.
- 커밋: 그 체크아웃의 `refs/remotes/<그 workspace의 remote>/HEAD`가 가리키는
  브랜치, 없으면 `pool_push_protected` 순서로 처음 있는 원격 브랜치의 tip. 어느 것도
  없으면 `failed`. fetch는 하지 않는다 — 기준 커밋은 로컬 remote-tracking ref의
  값이므로, fetch가 오래된 저장소에서는 오래된 tip이 기준이 된다. `behind`도 같은
  ref로 잰다.
- job: `kind: sweep`, `ref`는 그 브랜치, `require_platform`은 그 플랫폼의
  `{os, wsl, python}`(wsl은 항상 싣는다), `origin.by: "pool-baseline"`.
- 결과가 `passed`/`failed`이고 exit 0·1이며 junit이 읽히면 junit의 `failure`·`error`
  testcase가 목록이 된다(state `ready`). 그 밖(error·timeout·exit 2 이상·junit 없음)
  이나 lease가 결과 없이 끝나면 `pool_max_attempts`까지 다시 offer하고, 그 뒤
  `failed`(사유 `reason`). `failed`는 스스로 다시 돌지 않는다 — 사람이 재요청한다.
  ready 목록 없이 `failed`로 끝난 플랫폼은 사람이 rerun할 때까지 그 workspace의
  job을 받지 못한다. ready 목록이 있는 상태에서 재요청이 `failed`로 끝나면 그 목록을
  계속 쓴다.

junit이 없어 재시도할 때의 사유(`reason`)는 worker가 보낸 `junit_mode`로 가른다
(`pool_scheduler.no_junit_reason`): `dropped`면 「worker <이름> could not send its junit report
(<크기> bytes; the limit is 4194304): see the lease log」, `full`·`minimal`·`failed-only`인데
읽히지 않으면 「sent a junit report (<mode>) that does not parse」, 필드가 없고 junit이 null이면
「sent no junit report (it does not say why: a worker that predates junit_mode drops a report
over 4194304 bytes unrecorded)」다. 같은 4 MiB 초과 junit이 전체 실행(22.5k testcase)에서
나는지는 실측했다: 이 저장소의 `pytest --collect-only` nodeid 22,549건(측정 입력: 실제 nodeid, xunit1 형식,
testcase마다 `time` 속성, skip 약 1천건, 실패 약 150건)으로 junit을
만들면 4.27 MiB이고 `time`·skip `type`/`message`를 실은 최소본은 3.72 MiB다(한도 4 MiB의 93%,
`time`을 싣기 전 3.38 MiB에서 약 0.34 MiB 늘었다).
최소본은 testcase마다 약 173바이트라 testcase가 약 24,200건을 넘으면 최소본도 한도에 닿고,
그때부터 worker는 `failed-only`로 보낸다 — baseline 판정은 그대로 서지만 sweep·shard 결과로
`now_passing`이 갱신되지 않고, 그 사실이 데몬 로그와 `GET /api/pool/baselines`의 `now_passing_stalled`
(마지막으로 그런 결과가 온 commit·시각·worker)에 남는다. 한도(`test_exec.JUNIT_MAX`)를 올릴지는
이 수치와 결과 본문 상한(8 MiB, 4.4)을 보고 정한다.

**기준이 ready가 되기 전.** 그 플랫폼의 worker는 그 workspace의 일반 job을 받지
않는다: 용량(10.1)에서 빠지고, 스케줄러가 offer하는 job의 `exclude_workers`에 들어간다.
기준 job만 받는다. 그 동안 요청은 다른 플랫폼 worker나 로컬에서 돈다(사용자 결정 d-pre).

**판정.** 결과를 window에 넘기기 전(10.4) 그 플랫폼의 ready 목록으로 판정한다.
- 대상: sweep·shard·표적 job(표적은 claunch-i5bqz.9, 사용자 결정 d-targeted-gate부터).
  표적 job은 통과 기록(`now_passing`)만 갱신하지 않는다 — 선택의 일부만 돈 결과는
  기준 목록의 어느 테스트가 통과로 돌아섰는지 말하지 못한다.
- 제외 조건(모두): worker exit 1, outcome `failed`, junit 파싱 성공, junit의
  failure+error testcase 수 = worker `counts`의 failed+errors = 출력 요약줄의
  failed+error. testcase id는 junit에서 만든 pytest node id다
  (`pool_baseline.parse_junit`): `file`이 있으면(xunit1, `claunch worker`가 쓰는 형식)
  그 경로 뒤에 classname에서 모듈 경로를 뺀 클래스와 name을 붙이고, 없으면(xunit2)
  classname에서 첫 대문자 부분 앞까지를 모듈 경로로 읽는다.
- 남은 실패가 0이면 `exit_code` 0, `window_result.outcome` `passed`, `pool.outcome`
  `passed`. 하나라도 남으면 원래 exit.
- 결과의 `pool.baseline`: `key`(`<workspace>/<플랫폼 키>`), `commit`(기준 커밋),
  `raw_exit_code`, `all_failures`, `excluded`, `counted`, `skipped`(제외하지 않은 사유,
  예: exit 2·junit 없음·개수 불일치·ready 목록 없음, 제외했으면 null).
- `tools/sweep.py`는 이것을 영수증 최상위 `known_failures`
  `{excluded, nodeids, key, commit}`로 싣는다. `counts`·`failures`는 원문 출력 그대로
  둔다(모든 실패가 남는다). `is_green`은 exit 0이고 counts의 failed+error가
  `known_failures.excluded`와 같을 때 green이다(필드가 없으면 0, 종전 식과 같다).
  shard 합산(`assemble`)은 shard별 값을 더해 commit 영수증의 `known_failures`
  `{excluded, nodeids, keys}`로 싣는다.

**통과하기 시작한 테스트.** 같은 플랫폼의 sweep·shard 결과 junit에서 목록의 테스트가
통과로 나오면 `now_passing`에 commit·시각·worker를 적는다. 목록에서 빼지는 않는다.

**갱신.** 목록은 사람이 재요청할 때만 바뀐다. 재요청 중에는 직전 ready 목록을 계속
쓰고 그 플랫폼 worker도 계속 배정한다(사용자 결정 d-rerun). 새 결과가 ready가 되면
목록이 바뀌고 `now_passing`은 비워진다. 조회 응답의 `behind`가 기준 커밋과 그 브랜치의
현재 tip 차이(커밋 수, 기준 나이 초)를 낸다.

**저장.** `<pool 디렉터리>/baselines/<workspace>/<플랫폼 키>.json` 한 파일에 한 쌍
(이름이 `[A-Za-z0-9._-]{1,64}` 밖이면 해시). `ready`(쓰는 목록), `run`(열린 요청),
`history`(최근 10건)를 담는다.

**API.**

| 메서드·경로 | 응답 |
|---|---|
| `GET /api/pool/refs` | `{refs: [{where, top, workspace, ref, state, orphan_for?}], grace, remote}` — 측정 ref 목록(10.2). `state`는 `live`·`orphan`·`unreachable` |
| `POST /api/pool/refs/cleanup` | 사람만. 본문 `{apply, refs}`: orphan ref를 삭제한다(`apply`가 거짓이면 대상만 낸다) |
| `GET /api/pool/baselines` | `{baselines: [항목]}` |
| `POST /api/pool/baselines/<workspace>/<platform>/rerun` | `202 {baseline: 항목}`. 에이전트 세션 요청은 `403 agent_refused`, 문서가 없는 쌍은 `404 unknown_baseline`, 이미 요청·실행 중이면 `409 already_running`, 스케줄러가 없으면 `503 no_scheduler` |
| `DELETE /api/pool/baselines/<workspace>/<platform>` | `200 {deleted: true, workspace, platform}` — 기준 실행 문서 삭제(사람만). 에이전트 세션은 `403 agent_refused`, 문서가 없으면 `404 unknown_baseline`, 실행이 requested·running이면 `409 baseline_running` |

항목(`pool_baseline.view`): `workspace`, `platform`, `platform_info`, `state`
(`requested`|`running`|`ready`|`failed`, 쓰는 목록이 있으면 `ready`), `branch`, `commit`,
`tree`, `args`, `requested_at`, `finished_at`, `worker`, `reason`, `failures`
`[{nodeid, kind: failure|error}]`, `now_passing` `[{nodeid, commit, at, worker}]`, `behind`
`{tip, commits, seconds}`|null, `rerun` `{state, requested_at, by, reason}`|null(ready
목록을 쓰는 동안 열린 재요청), `history`.

## 11. worker 프로세스 (`claunch worker`, claunch-i5bqz.2)

구현은 `worker_process.py`(연결·budget·순번·상태 파일), `worker_lease.py`(lease
실행), `worker_transport.py`(LAN·relay), `worker_usage.py`(자기 부하),
`worker_status.py`(상태 파일), `test_exec.py`(borrow와 공유하는 실행부)다.

### 11.1 설정

`<런처 홈>/worker/config.json`(5.1)에 다음이 더해진다.

| 필드 | 뜻 |
|---|---|
| `name` | 등록 이름(2.2 `name`). 없으면 hostname |
| `daemons[<키>].url` | LAN 주소 (`claunch worker add-daemon <url>`) |
| `daemons[<키>].relay` | `{url, token, backend}`: relay 주소, relay의 backend 토큰, 데몬의 backend 이름 |
| `daemons[<키>].worker_id`·`enroll_secret`·`token`·`status` | 등록 상태(worker가 쓴다) |
| `workspaces[<이름>]` | `{path, clone_url?, remote?, setup?, python?}`: 워크스페이스 이름 → 로컬 clone |

- 파일에 토큰이 있으므로 POSIX에서 0600으로 쓴다. 설정 페이지와 `worker config
  --json`은 `token`·`enroll_secret`·relay `token`을 `"set"`으로 가린다.
- 쓰는 프로세스(CLI, 설정 페이지, `worker run`)는 모두 `worker_config.update`를
  지난다: `config.lock`의 프로세스 간 잠금(POSIX `flock`, Windows
  `msvcrt.locking`) 안에서 파일을 다시 읽고 바꾼 뒤 저장한다.
- `worker run`은 판정할 때마다 파일의 mtime·크기를 보고 바뀌었으면 다시 읽는다.
  정책 변경은 실행 중인 lease를 멈추지 않는다(새 lease만 거절).

### 11.2 연결과 순번

- 데몬마다 연결 태스크 하나가 등록(2.2) → 승인 대기(2.3, `interval`마다) →
  heartbeat(3)를 돈다. heartbeat는 lease 실행 중에도, budget이 찼거나 정책이
  거절하는 동안에도 계속된다.
- lease 루프 하나가 승인된 데몬에 차례로 묻는다(round robin, 결정 d1). 승인된
  데몬이 하나면 `wait` 25, 여럿이면 데몬마다 `worker_process.SHORT_WAIT`(2)초다.
  방금 물은 데몬은 차례의 맨 뒤로 간다.
- 묻기 전에 `worker_policy.evaluate(policy, reading, active_workers=<사용 중 폭의
  합>)`를 부른다. `reading.own_cpu_pct`·`own_mem_mb`는 실행 중 lease 프로세스
  트리의 사용량이다(`worker_usage`, 머신 전체 대비 %). 거절이면 lease를 묻지 않는다.
- lease의 폭은 `sweep`·`shard`가 `budget.sweep_width`, `targeted`가
  `budget.targeted_width`다. 남은 budget이 담을 수 있는 종류만 `kinds`로 보내고,
  담을 수 있는 것이 없으면 묻지 않는다.
- 데몬에 `DISCONNECT_AFTER`(60)초 동안 닿지 못하면 그 데몬의 lease 실행을 멈춘다
  (데몬은 `pool_lease_timeout` 뒤 이미 회수했다).
- `401`(토큰 불일치)이면 다시 등록하고, `403`(revoked)·`rejected`면 그 데몬을 멈춘다.
  승인됐는데 토큰을 잃었으면 다시 등록한다(2.3).

### 11.3 lease 실행

1. `fetching`: 워크스페이스 clone의 `remote`(기본 `origin`)에서 `ref`를, 없으면
   SHA를 fetch한다.
2. `checkout`: 워크스페이스의 체크아웃 슬롯(11.3b, `<런처 홈>/worker/slots/<워크스페이스>/<번호>/checkout`)을
   lease의 커밋에 맞추고 tree hash를 비교한다. 기준 실행(10.6의 `pool-baseline` job)은
   슬롯을 쓰지 않고 `<런처 홈>/worker/runs/<lease_id>/checkout`에 새 detached worktree를 만든다.
3. `setup`: 준비 프로토콜(11.3a)이 정한 단계를 차례로 실행한다. 슬롯의 스탬프가 그대로
   유지되면(11.3b) 단계를 실행하지 않는다. 진행 보고의
   `detail`이 `<i>/<n> <명령>`이고, 실행한 단계는 결과의 `setup`
   (`{source, origin, steps: [{command, exit, seconds} | {command, skipped: true}], skipped, reason, slot}`)에 남는다.
   `skipped`(bool)는 스탬프가 유지돼 단계를 모두 생략했는가, `reason`은 생략이면 `stamp holds`,
   아니면 실행한 이유(`no stamp`·`input files changed`·`plan changed`·`platform changed`·
   `environment directory missing`, 슬롯을 쓰지 않으면 `fresh checkout`), `slot`은 슬롯 번호(슬롯을 쓰지 않으면 null)다.
   생략한 lease의 `steps`는 빈 목록이다.
4. `testing`: `python -m pytest <args> [@argsfile] --basetemp=… --junit-xml=…`.
   `files`는 체크아웃 밖 `args.txt`에 한 줄씩 쓴다. 환경은 borrow의
   `suite_env`(격리된 런처 홈, window 클래스와 폭 = lease 폭)다. 명령 job(10.1b)은
   pytest 대신 그 명령을 같은 환경·체크아웃에서 실행한다: `{python}`은 워크스페이스의
   인터프리터로 바꾸고, 첫 단어가 이름뿐인 프로그램이면 PATH에서 찾는다(없으면 거절).
   junit은 없다(`junit_mode: none`). pytest job의 junit은 4 MiB를 넘으면 축약해
   보낸다(4.4의 `junit_mode`).
5. `reporting`: 결과(4.4). `outcome`은 exit 0 `passed`, 1 `failed`, 그 밖
   `error`, 시간 초과 `timeout`.
6. 작업 디렉터리, 그 lease의 pytest basetemp(`pool-<lease_id>w`)를 지운다(성공·실패·취소 모두).
   기준 실행의 체크아웃도 지운다. 슬롯은 남기고 잠금만 푼다(11.3b). 취소·시간 초과·프로세스 강제
   종료로 끝난 lease의 슬롯은 지운다.

반납(4.5)과 오류 결과의 구분:

| 상황 | 처리 |
|---|---|
| 워크스페이스가 이 worker에 없음, clone이 아님 | release |
| SHA를 fetch하지 못함 | release `commit not available: …` |
| tree hash 불일치 | release `tree mismatch: …` |
| 인자·`files`가 거절됨, setup 실패, 인터프리터 없음 | result `outcome: error` |
| 명령 job인데 worker의 `allow_commands`가 false, 명령 형식 오류, 프로그램이 PATH에 없음 | result `outcome: error` (fetch 전 또는 testing 전) |
| 준비 방법이 없음(11.3a의 셋 모두 해당 없음), `.claunch/pool.yaml` 형식 오류 | result `outcome: error` |
| heartbeat `cancel`·진행 보고 `cancel`/`410` | 프로세스 트리를 종료하고 결과를 보내지 않는다 |
| `worker run` 종료 | 실행 중 lease를 멈추고 release |
| 같은 데몬이 이 worker가 `RELEASE_COOLDOWN`(300 s) 안에 반납한 job을 다시 줌 | fetch 없이 바로 release `this worker released this job a moment ago …` |

쿨다운은 claunch-i5bqz.8 이전 데몬과의 호환용이다. 그 데몬은 반납된 job을 큐 맨 앞에
되돌리고 반납한 worker를 제외하지 않아, 그 job을 받을 수 있는 worker가 하나뿐이면 같은
worker가 곧바로 다시 받는다. worker는 `(데몬 키, job_id)`를 기억해 두고 쿨다운 동안에는
fetch·체크아웃 없이 반납만 한다. 반납 간격은 lease 루프의 대기(`IDLE_PAUSE` 2 s)다.
.8 이후 데몬은 반납한 worker를 `exclude_workers`로 빼므로(10.3) 이 경로가 실행되지 않는다.

프로세스 트리 종료는 `test_exec.kill_tree`다: POSIX는 세션 그룹 SIGKILL, Windows는
`taskkill /T /F /PID` 뒤 `proc.kill()`. borrow의 `_kill`은 바꾸지 않았다.

### 11.3a 준비 프로토콜 (claunch-i5bqz.32, 사용자 결정 setup-protocol)

체크아웃을 준비하는 명령은 다음 순서로 처음 해당하는 것 하나로 정한다
(`pool_setup.plan_for`):

1. `worker`: worker 워크스페이스 설정의 `setup`(명령 한 줄) — 그 머신에서 저장소의
   선언을 덮어쓰는 자리.
2. `file`: 요청 커밋 체크아웃의 `.claunch/pool.yaml`에 있는 `setup`.
3. `auto`: claunch의 lockfile 규칙 — `pyproject.toml`이면 `uv sync`(`test` extra가
   있으면 `--extra test`), `package-lock.json`이면 `npm ci`, `pnpm-lock.yaml`이면
   `pnpm install --frozen-lockfile`. npm·pnpm은 셸(`cmd /c`·`sh -c`)로 실행한다
   (Windows에서 둘은 `.cmd` 파일이다).

셋 다 없으면 lease를 거절한다(종전과 같다). 단계 하나가 0이 아닌 exit로 끝나면
남은 단계를 실행하지 않고 거절한다.

`.claunch/pool.yaml`의 형식:

```yaml
setup:
  timeout: 1800                         # 초, 단계마다 (기본 SETUP_TIMEOUT)
  steps:
    - default: npm ci                   # 모든 플랫폼
    - windows: cmake -B build -G Ninja  # 이 플랫폼의 명령, 없으면 default
      default: cmake -B build
    - default: cmake --build build -j
    - linux: ./linux-only.sh            # default가 없으면 다른 플랫폼에서 건너뜀
```

모든 단계는 같은 모양이다: `windows`·`linux`·`macos`(각각 선택)와, 단계가 명령을
적지 않은 플랫폼에 쓰는 `default`. 이 네 키 밖의 키는 거절한다. 각 명령은 그
플랫폼의 셸로 실행한다. 이 worker 플랫폼의 명령도 `default`도 없는 단계는 건너뛰고
`skipped`로 기록한다.
파일이 있지만 `setup`이 없으면 3으로 넘어간다. 형식이 틀린 파일은 거절이다.
`uv_system_certs`(5.1)는 준비 단계 전부의 환경에 적용된다.

같은 파일의 `test` 블록(claunch-nb3vu)은 `setup`과 같은 모양(`timeout`, `steps`, 단계마다
`windows`·`linux`·`macos`·`default`)이다. 마일스톤 스케줄러가 병합 후보를 시험할 명령이고
(`docs/milestone.md` 3절), 에픽의 `planner.candidate_test`가 비어 있을 때만 읽는다.
읽는 쪽은 `pool_setup.read_test`이며 형식 검사와 플랫폼 해석(`windows`·`linux`·`macos`,
없으면 `default`)은 `setup`과 같은 코드다. 단계를 차례로 실행하고 첫 실패에서 멈춘다.
이 플랫폼에서 돌 단계가 하나도 없으면(모든 단계가 건너뛰어짐) 시험이 없는 것으로 보고
병합을 거절한다. lease의 준비 프로토콜(`setup`)은 `test` 블록을 읽지 않는다.

```yaml
test:
  steps:
    - linux: bash Tests/build_and_run.sh
      windows: Tests\build_and_run.bat
```

**`worker` 단계 설정 — `worker workspace add --setup`.** 워커 머신에서 워크스페이스
이름마다 준비 명령을 정한다(`cli_worker._cmd_workspace_add`). 명령은 `shlex.split`으로
인자 목록이 되고 셸을 거치지 않은 채 바로 실행된다(`pool_setup.plan_for`의 `worker`
갈래). 그래서 Windows에서 `.cmd`인 `npm`·`pnpm`은 `cmd /c`로 감싸야 한다:

```
claunch worker workspace add claunch ~/src/claunch --setup "npm ci --ignore-scripts"
claunch worker workspace add claunch C:\src\claunch --setup "cmd /c npm ci --ignore-scripts"
```

- 우선순위는 이 설정 → 체크아웃의 `.claunch/pool.yaml` → lockfile 규칙이다. 덮어쓰기는
  그 워커의 그 워크스페이스에만 적용된다. 다른 워커나 다른 워크스페이스는 바뀌지
  않는다.
- `pool.yaml`의 단계와 npm·pnpm lockfile 규칙은 셸(`cmd /c`·`sh -c`)로 실행한다.
  `pyproject.toml`의 uv 규칙은 셸을 거치지 않고 인자 목록을 바로 실행한다(`pool_setup.auto`).
  설정도 셸을 거치지 않으므로 `&&`·리디렉션·환경 변수 확장이 동작하지 않는다.
- `--ignore-scripts`는 npm이 모든 패키지의 install 스크립트를 실행하지 않게 한다.
  빌드가 필요한 패키지가 install 스크립트에 기대는지 `package-lock.json`의
  `hasInstallScript`로 먼저 확인한다. 네이티브 모듈이 빌드된 바이너리를 동봉한다면
  npm이 `node-gyp rebuild`를 실행하며 Python·MSVC를 요구하는데, 이 옵션은 그 빌드를
  건너뛴다(gds6의 better-sqlite3 13.0.3, lease l-a0bf720e29).
- 같은 이름으로 `worker workspace add`를 다시 실행하면 항목 전체가 교체된다(병합이
  아니다). `--clone`·`--setup`·`--python`·`--remote`는 이전 항목에서 이어지지 않으므로
  필요한 것을 다시 준다. `--setup`을 지우려면 `--setup` 없이 다시 등록한다.
- 설정 파일은 결정마다 mtime과 size로 다시 읽고(`worker_process` 모듈 설명), 워크스페이스
  항목은 lease마다 설정에서 읽는다(`worker_process.py`의 lease 생성). 그래서 재시작 없이
  바뀐 값이 다음 lease부터 적용된다. 슬롯을 재사용하는 워커에서는 `--setup`을 바꾸면 스탬프의
  계획 비교(`plan changed`)가 어긋나 그 lease가 setup을 다시 실행한다(11.3b).

### 11.3b 체크아웃 슬롯 (claunch-i5bqz.41)

lease마다 worktree를 만들고 setup을 처음부터 실행하면 설치와 네이티브 빌드가 매번 반복된다
(gds6의 setup 실패까지 177초). 워커는 워크스페이스마다 슬롯을 두고 재사용한다(`worker_slots.py`).

- **위치와 수**: `<런처 홈>/worker/slots/<워크스페이스>/<번호>/{checkout,lock}`. 번호는 1부터이고
  lease는 비어 있는 가장 낮은 번호를 쓴다. 동시 lease 수만큼 늘고 줄이지 않는다(상한 64).
- **동시 사용 방지**: lease가 `lock` 파일을 배타 잠금으로 쥔다. 잠금 함수는 `tree_setup`의 것이다
  (POSIX `flock`, Windows `LockFileEx`)라 같은 프로세스의 두 lease와 다른 worker 프로세스를 모두 막는다.
  체크아웃의 git 디렉터리에 있는 `tree_setup.LOCK`을 쓰지 않는 이유는, 그 디렉터리가 worktree를
  만들기 전에는 없고 worktree를 지우면 함께 사라지기 때문이다. 잠긴 슬롯은 건너뛴다.
- **맞추기**: `git checkout --detach -f <sha>` 뒤 `git clean -fdx -e .venv -e node_modules`
  (`tree_setup.ENV_DIRS`; `-e` 패턴에 `/`가 없어 모든 깊이의 디렉터리가 남는다). 이어서 tree hash를
  lease의 값과 비교하는 것은 종전과 같다. 슬롯의 체크아웃이 이 워크스페이스 clone의 worktree가
  아니면(워크스페이스 경로가 바뀜) 지우고 다시 만든다.
- **스탬프**: git 디렉터리의 `claunch-setup-stamp.json`(`tree_setup`과 같은 이름·형식)에 입력 파일
  해시(`INPUT_FILES`), 플랫폼, 계획(출처와 단계 문구), 환경 디렉터리 존재, 그리고 워커가 더하는
  `env_paths`(setup 직후 있던 모든 `.venv`·`node_modules`, 깊이 무관)를 적는다. `tree_setup.stale`은
  최상위 환경 디렉터리만 보므로 하위 `node_modules`(npm 워크스페이스)가 사라져도 감지하지 못했다.
  워커는 `env_paths` 전체를 확인한다. 비교 순서와 `reason`: 스탬프 없음 `no stamp` → 플랫폼
  `platform changed` → 입력 파일 `input files changed` → 계획 `plan changed`(워커 설정의 `setup`을
  바꾸면 이쪽이다) → 환경 디렉터리 `environment directory missing`. 입력 파일은 setup을 실행하기
  *전*에 해시한다: `uv sync`가 커밋되지 않은 `uv.lock`을 쓰면 다음 lease의 `git clean`이 지우므로
  setup 뒤에 해시하면 매번 불일치한다. setup 시작 전에 스탬프를 지우고 모든 단계가 성공한 뒤에만 쓴다.
- **잔여 상태**: 환경 디렉터리는 `git clean`이 남기므로 이전 lease의 시험이 거기에 쓴 것이 다음 lease에
  보일 수 있다. 취소·시간 초과·프로세스 강제 종료로 끝난 lease의 슬롯은 환경 디렉터리까지 지운다.
  setup이 실패한 슬롯은 스탬프가 없으므로 다음 lease가 setup부터 한다. 한계: 정상 종료한 시험이 환경
  디렉터리 안 파일을 바꿔도 스탬프는 감지하지 못한다. 환경이 어긋난 worker는 멈춘 뒤
  `<런처 홈>/worker/slots`를 지우면 된다.
- **기준 실행**: `origin.by`가 `pool-baseline`인 job은 슬롯을 쓰지 않고 새 체크아웃에서 setup을 처음부터
  실행한다. 기준 실행의 실패 목록은 이후 그 플랫폼의 모든 판정에서 실패를 면제하는 데 쓰이므로, 재사용
  환경의 잔여 상태가 섞이면 틀린 목록이 오래 남는다. 기준 실행은 플랫폼 첫 등록과 수동 재실행 때만
  생겨 setup 시간이 드는 빈도가 낮다.
- **삭제 실패**: Windows에서는 끝난 프로세스가 `node_modules`의 `.node` 파일을 잡고 있어 삭제나
  `git checkout -f`가 접근 거부로 실패할 수 있다. lease를 오류로 끝내지 않고 슬롯 폴더에 `discarded`
  파일을 쓴 뒤 다음 번호의 슬롯으로 진행한다. 지울 수 없었던 슬롯은 건너뛰고, 다음 `claunch worker run`
  시작 때 다시 지운다.
- **정리**: `claunch worker workspace remove NAME`이 그 워크스페이스의 슬롯을 지운다(사용 중인 슬롯은
  남는다). `worker run` 시작 때 설정에 없는 워크스페이스의 슬롯과 `discarded` 슬롯을 지운다.

### 11.4 상태 파일

`worker run`은 heartbeat마다 `<런처 홈>/worker/status.json`에 `pid`, `written_at`,
`interval`, `decision`, `active_workers`, `budget`, `daemons`(키별 상태·오류),
`leases`(id·데몬·종류·phase·폭)를 쓴다. heartbeat의 `policy_state`·`leases`와 같은
값이다. 설정 페이지와 `claunch worker config`는 이 파일이 `interval`의 3배 안에
쓰였고 그 pid가 살아 있으면 그 판정을 표시하고, 아니면 「worker run이 실행 중이
아니다」를 표시하고 스스로 판정한다. 종료할 때 자기 파일을 지운다.
