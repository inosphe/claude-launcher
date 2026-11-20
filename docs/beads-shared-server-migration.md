# br·embedded 보드에서 bd shared-server 로 옮기기

이 문서는 **옛 구조**(br/`beads_rust` 의 SQLite `.beads/beads.db`, 또는 bd 의
embedded Dolt)를 쓰던 보드와 세션을 **현재 구조**(bd + 이 머신의 shared Dolt
server)로 옮기는 절차다.

옮기는 주체는 사람 또는 운영자 세션이고, 실행은 `claunch beads migrate` 가 한다.
이 문서는 **무엇을 확인하고 무엇을 되돌리는지**를 정한다.

이관 실측 기록은 보드 코멘트 `28f26326-12ac-5ae2-a2f0-7f0a112f98b1`
(claunch-d4z32.1)에 있고, 이 문서의 br 경로는 그 실측을 그대로 옮긴 것이다.

---

## 1. 내 보드가 어느 구조인지 판정한다

보드는 네 가지 중 하나다. 판정은 **두 파일을 함께** 읽어야 한다 — 하나씩 보면
`--server --server-port N` 보드와 `--shared-server` 보드를 구별하지 못한다.

| 구조 | `metadata.json` 의 `dolt_mode` | `config.yaml` 의 `dolt.shared-server` | 데이터가 있는 곳 |
|---|---|---|---|
| **br** (옛) | (파일 없음) | (파일 없음) | `.beads/beads.db` **SQLite 파일** |
| **bd embedded** | `"embedded"` 또는 없음 | 없음/false | `.beads/embeddeddolt/` 디렉터리 |
| **bd shared-server** | `"server"` | `true` | 이 머신의 shared root (`dolt_database` 이름의 DB) |
| **mismatch** | 둘 중 하나만 server | | 판정 불가 — 먼저 정리해야 한다 |

판정 코드는 `beads_service.board_board_mode()` 이고, 세 상수
`BOARD_EMBEDDED` / `BOARD_SERVER` / `BOARD_MODE_MISMATCH` 을 낸다.

사람이 쓰는 명령:

```
claunch beads where                     # 이 워크스페이스 보드의 database: 줄
claunch beads migrate <board> --dry-run # 무엇이 옮겨질지 (쓰기 없음)
```

`--dry-run` 은 보드가 **embedded 가 아니면 거절한다.** 이미 server 인 보드는
「할 일 없음」이 아니라 **잘못 누른 것**이고, mismatch 보드는 두 파일이 서로
다른 답을 하는 상태라 이관기가 덮으면 그 불일치가 보이지 않게 된다.

### mismatch 를 먼저 정리한다

mismatch 에는 실측된 세 가지 경로가 있다:

- `bd init --server --server-port N` — metadata 만 쓴다
- `bd config set dolt.shared-server true` — yaml 만 쓴다
- 반쯤 끝난 이관

어느 쪽이 참인지 확인한 뒤 한쪽으로 맞춘다. **이관은 그 다음이다.**

---

## 2. bd embedded → shared-server

이미 `claunch beads migrate` 가 처리하는 경로다.

```
claunch beads migrate <board> --dry-run     # 계획을 읽는다
claunch beads migrate <board> --execute     # 실행한다
```

### 무엇을 하는가

1. `bd export --all` 로 보드를 읽는다 (`--all` 이다 — 기본값은 infrastructure
   beads 와 memories 를 빼고, 그것을 조용히 버리는 것이 이 모듈이 막으려는 실패다).
2. 보드 디렉터리를 **백업으로 옮긴다**(`mv`. `cp` 가 아니다 — Dolt 는 복사로
   손상된다). 기본 위치는 `<board>/.beads.migrate-<UTC>/`.
3. 새 `.beads/` 에 `bd init --shared-server` 로 보드를 만들고 export 로 채운다.
4. **네 가지를 비교한다: issues / comments / edges / tombstones.**

### tombstone 은 두 번째 단계가 필요하다

`bd import` 는 **`tombstone` 상태 행을 건너뛴다**(bd 1.3.4 실측: 2행 파일에서
「Imported 1 issues」, tombstone 1건 누락). 그러므로 이관기는:

1. 첫 import 에서 tombstone 을 뺀 나머지를 넣고,
2. tombstone 행만 `status: "closed"` 로 바꾼 임시 jsonl 을 import 한 뒤,
3. `bd update <id> --status tombstone` 으로 하나씩 되돌린다.

3단계가 되려면 `status.custom` 에 `tombstone` 이 선언돼 있어야 한다. 선언 없이는
`invalid status` 로 exit 1 이다.

**이 단계가 없으면 tombstone 이 조용히 사라진다** — 이 저장소의 `claunch` 보드에서
8건이 그렇게 사라진 기록이 있다(claunch-a75yp).

### 실패하면 전부 되돌린다

어느 단계든 실패하면 보드를 백업에서 되돌리고(`mv`), 새로 만든 것을 지운다.
부분 이관 상태로 남기지 않는다.

### 되돌림

이관기가 출력하는 rollback 줄이 정본이다. 요약하면:

```
bd 를 이 보드에 대고 멈춘다 → 백업 디렉터리를 .beads 위로 mv 한다
```

백업 위치는 `--backup-dir` 로 바꿀 수 있다.

---

## 3. br → shared-server

**`claunch beads migrate` 는 br 보드를 읽지 않는다.** br 의 보드는 SQLite 이고
이관기의 `export_rows` 는 `bd export` 를 부르기 때문이다. 그러므로 br 은 손으로
옮긴다 — 아래 경로는 2026-11-20 에 격리 환경에서 끝까지 돌려 확정한 것이다.

### 격리 조건 (실행 전에 반드시)

- 실제 홈을 쓰지 않는다: `HOME` 을 임시 디렉터리로 돌린다.
- `BEADS_DIR` 을 쓰지 않는다 — shared-server 모드에서 workspace 발견을 깨뜨린다.
- 실제 shared server(3308)를 건드리지 않는다: 임시 포트를 잡고
  `--server-port N` **과** `BEADS_DOLT_PORT=N` 을 **둘 다** 준다.
  하나만 주면 bd 가 「Shared Dolt server ... is unreachable; auto-start started a
  repo-local server」로 거절한다(실측).
- 작업은 `git init` 한 빈 디렉터리 안에서 한다.

### 절차

```bash
# 0) 변수
BR=~/.local/bin/br
BD=~/.local/bin/bd
PORT=<비어 있는 포트>        # 3308 이 아니다

# 1) br 보드를 JSONL 로 내보낸다. br 에 export 명령은 없다(0.7.1 실측).
cd <br 보드가 있는 디렉터리>
$BR sync --flush-only --force      # -> .beads/issues.jsonl

# 2) 새 보드 디렉터리를 만들고 JSONL 만 복사한다.
#    br 의 .beads/beads.db(SQLite)는 가져오지 않는다 — bd 가 읽지 못한다.
mkdir -p <새 보드>/.beads
cp .beads/issues.jsonl <새 보드>/.beads/issues.jsonl

# 3) shared-server 보드를 만든다 (임시 포트)
cd <새 보드>
export BEADS_DOLT_PORT=$PORT
$BD --db <새 보드>/.beads/beads.db init --non-interactive \
    --shared-server --prefix <접두> --server-port $PORT

# 4) 커스텀 status 를 선언한다 (tombstone 복원에 필요)
$BD --db <새 보드>/.beads/beads.db config set status.custom "in_review,tombstone"

# 5) import
$BD --db <새 보드>/.beads/beads.db import --allow-stale -i .beads/issues.jsonl

# 6) tombstone 이 있었다면 두 번째 단계
#    (tombstone 행만 status="closed" 로 바꾼 jsonl 을 만들어 import 한 뒤)
$BD --db <새 보드>/.beads/beads.db import --allow-stale -i .beads/issues.closed.jsonl
$BD --db <새 보드>/.beads/beads.db update <id> --status tombstone
```

### 왜 이 순서인가 (실측 근거)

- **br 의 `issues.jsonl` 하나로 충분하다.** 이슈·코멘트·의존이 모두 그 한 파일
  안에 중첩돼 있다(`"comments": [...]`, `"dependencies": [...]`). 별도의 코멘트나
  의존 export 명령이 필요 없다.
- **`--shared-server` 이지 `--server` 가 아니다.** `--server --server-port N` 은
  보드 자신의 data root 에 DB 를 만들고 그 포트에 per-board 서버를 띄운다. 그러면
  이후 shared-server 로 읽을 때 행이 남아 있지 않아 「unreachable」이 된다.
- **모드 파일은 bd 가 직접 쓴다.** `bd init --shared-server` 가 `metadata.json` 의
  `dolt_mode: "server"` 와 `config.yaml` 의 `dolt.shared-server: true` 를 **둘 다**
  쓴다(실측). claunch 쪽에서 쓸 필요가 없다. `dolt_database` 에는 보드 이름이 박힌다.
- **`--db` 는 pin 이다.** 없으면 bd 가 상위 디렉터리를 걸어 올라가 다른 보드를
  잡는다(실측: 이미 보드가 있는 저장소의 하위 디렉터리에서 「This workspace is
  already initialized」).

### 이 경로가 남기는 것 — `beads.db` 빈 디렉터리

`--db` 를 주면 bd 가 그 경로를 **디렉터리로** 만든다. shared-server 보드는 실제
DB 를 shared root 에 두므로 이 디렉터리는 **비어 있다.** 읽기(`list`/`export`/
`show`)는 그것을 다시 만들지 않으므로, 만든 직후 한 번 지우면 된다 —
`beads_board_migrate.import_into_server` 가 성공·실패 양쪽에서 하는 일과 같다.

`BoardRef.exists()` 가 이 디렉터리를 「보드 있음」으로 세므로, 실패한 init 이
남긴 빈 디렉터리를 두면 「보드는 있는데 읽을 수 없다」 상태가 된다.

### 확정된 비교 결과 (격리 실측)

첫 보드 (이슈 2, 코멘트 1, tombstone 1):

| 축 | 원본 | 이관 후 |
|---|---|---|
| issues | 2 | 2 |
| comments | 1 | 1 |
| tombstones | 1 | 1 (두 번째 단계 후) |
| ids | brt-ski, brt-tiq | 같음 |
| status | open, tombstone | open, tombstone |

둘째 보드 (의존 1건 포함 — edges 축 확인용):

| 축 | 원본 | 이관 후 |
|---|---|---|
| issues | 2 | 2 |
| comments | 0 | 0 |
| edges | 1 | 1 |
| tombstones | 0 | 0 |

### 이 경로의 한계

- **`migrate` 에 편입되지 않았다.** br 은 손으로 해야 한다. 자동화하려면 이관기에
  「br 보드 읽기」갈래를 더해야 하고, 그것은 별도 작업이다.
- **br 의 `delete` 는 의존 링크도 함께 지운다.** 그래서 tombstone 만 있고 그
  이슈에 걸린 의존이 없을 수 있다 — 원본 jsonl 을 보고 판단한다.
- br 이 만드는 `.beads/beads.base.jsonl`(3-way merge 기준)은 이관에 쓰지 않는다.

---

## 4. 옛 규칙 문면 대조표

세션·운영자가 옛 문면을 그대로 믿으면 위 절차를 건너뛴다. 아래가 그 대조다.

| 옛 문면 | 현재 사실 |
|---|---|
| 「보드는 SQLite 파일 `.beads/beads.db`」 | shared-server 보드에서 `beads.db` 는 **빈 디렉터리**이고, 실제 DB 는 shared root 안 `dolt_database` 이름의 데이터베이스다. embedded 보드에서만 `.beads/embeddeddolt/` 가 데이터다 |
| 「보드는 `.beads/embeddeddolt/` 디렉터리다」 | embedded 보드에만 참이다. shared-server 보드에는 `embeddeddolt` 가 **없다**(실측) |
| `br sync --flush-only` 로 DB 를 내보낸다 | 보드 바이너리는 `bd` 다. 내보내기는 `bd export -o .beads/issues.jsonl` |
| 「보드 명령은 `br`」 / `beads_rust` | `bd` (Dolt). `br` 은 retire 중인 옛 구현이다(claunch-nw6b1) |
| 「이 워크스페이스는 자기 보드 파일을 갖는다」 | 보드의 실체는 shared server 안의 데이터베이스이고, `.beads/` 에는 그 보드의 설정·모드·export 만 있다 |

### 정본 위치

문면이 남아 있던 자리와 처리:

- `src/claude_launcher/prompt_packs/beads.md` — 세션에게 배포되는 정본. 고쳤다.
- `README.md` 「Each workspace's issue board」 절 — 보드를 SQLite 파일로 단정하던
  문장. 고쳤다.
- `src/claude_launcher/install.py` 의 board-denial 주석 — 「the issue board is the
  SQLite database」. 고쳤다.

**고치지 않은 것과 이유**: `tests/` 안의 `br sync --flush-only` 언급은 대부분
「그 명령이 이 파일을 덮어쓴다」는 **역사적 사실**을 재는 시험이고, 그 문면을 지우면
시험이 재는 대상이 사라진다. 그 자리들은 옛 문법을 인용할 뿐 세션에게 규칙으로
배포되지 않는다.

---

## 5. 운영 주의

- **감독자(`claunch beads service`)**: 이 머신의 shared server 를 지키는 프로세스다.
  한 머신에 하나만 돈다(flock). `claunch beads service` 는 스스로 detach 해서 뜨고
  로그 경로를 한 줄 출력한 뒤 반환한다. 디버깅은 `--foreground`.
- **3308 을 직접 잡지 않는다.** shared server 는 감독자가 띄운다. 손으로 옮길 때는
  임시 포트를 쓴다(3절).
- **`BEADS_DIR` 을 쓰지 않는다** — shared-server 모드에서 workspace 발견이 깨진다.
- **이관 중에는 그 보드를 쓰는 세션을 멈춘다.** 보드 디렉터리를 `mv` 하는 순간
  그 경로를 읽던 세션은 「no beads database found」를 본다.
- **백업은 지우지 않는다.** 비교가 끝나고 운영자가 확인할 때까지 남긴다.
- **데몬 재기동·정지는 사용자의 명령이다.** 에이전트 세션은 실행하지 않는다.
