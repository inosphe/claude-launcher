# br·embedded 보드에서 bd shared-server 로 옮기기

이 문서는 **옛 구조**(br/`beads_rust` 의 SQLite `.beads/beads.db`, 또는 bd 의
embedded Dolt)를 쓰던 보드와 세션을 **현재 구조**(bd + 이 머신의 shared Dolt
server)로 옮기는 절차다.

**아직 옮기지 않은 보드는 embedded 로 그대로 동작한다.** 이 문서는 옮긴 뒤의
구조를 정본으로 적지만, 옮기기 전 보드를 embedded 라는 이유로 고장으로 보지
않는다 — 모양은 1절의 표가 판정한다.

옮기는 주체는 사람 또는 운영자 세션이다. bd embedded 보드는
`claunch beads migrate` 가 옮기고(br 보드는 그 명령이 읽지 못한다 — 3절),
이 문서는 **무엇을 확인하고 무엇을 되돌리는지**를 정한다.

이관 실측 기록은 보드 코멘트 둘이다(claunch-d4z32.1):

- `28f26326-12ac-5ae2-a2f0-7f0a112f98b1` — br 경로의 첫 실측
- `dc4c61cc-507b-571c-b199-e26d5dacf3f5` — claunch 경로가 tombstone 을 나르지
  않는다는 것과, br 의 export 는 의존 대상이 tombstone 이 되면 그 의존을 잃는다는 것

이 문서의 br 경로는 그 실측을 그대로 옮긴 것이고, 재현에 쓰는 격리 플래그는
3절의 「측정 방법 상자」 안에만 있다.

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
   **`--skip-agents --skip-hooks` 를 함께 준다.** 이관은 보드를 만드는 일이지 에이전트
   환경을 세우는 일이 아니다. 실측(bd 1.3.4, 격리 저장소): 두 플래그가 없으면 `bd init`
   이 `.agents/` `.codex/` `.cursor/` `.claude/settings.json` `AGENTS.md` `CLAUDE.md` 를
   쓰고 `core.hooksPath` 를 `.beads/hooks` 로 바꾼다. `--skip-agents` 만으로는 hooksPath
   가 여전히 바뀌고, `--setup-exclude` 는 둘 다 막지 않는다.
   **커밋을 막는 것은 `--stealth` 하나다.** 실측(bd 1.3.4, 공유 서버, 격리 HOME):
   skip 플래그 조합 넷(없음 / `--skip-hooks` / `--skip-agents` / 둘 다)이 **모두 1커밋**을
   남기고, `--stealth` 만 **0커밋**이다. `config.yaml` 에 `no-git-ops: true` 를 미리
   심는 것은 막지 못한다. `--stealth` 는 `.beads/config.yaml` 에는 아무것도 쓰지 않는다
   (일반 init 과 바이트 동일).
   그 대가로 `--stealth` 는 `.git/info/exclude` 에 **저장소 전역 hide 셋**을 덧붙인다:
   `.beads/`, `.claude/settings.local.json`, `.dolt/`, `*.db`, `*.gate.lock*`(이 중
   셋 이상이 넓은 형태다). 그래서 이관기는 init 전에 그 파일의 **바이트를 스냅샷**하고
   (없었으면 「없음」으로) `finally` 에서 **정확히 복원**한다. 경로는
   `git rev-parse --git-path info/exclude` 로 얻는다 — 링크된 워크트리에서는 **공통
   디렉터리**의 파일이 답해진다(실측).
   `--stealth` 는 `bd init` 이 git `origin` 을 보고 남기는 두 흔적도 막는다(실측:
   `.beads/config.yaml` 의 `sync: remote: "git+<origin>"` 와 `bd dolt remote list` 의
   원격). 이것은 stealth 의 **부수 효과이지 계약이 아니므로**, 가드가
   `bd config get sync.remote` 와 `bd dolt remote list` 로 다시 확인한다. 원격 행은
   **이름이 아니라 URL 모양**(`://`, `git+`, `file:`, `aws:`, `gs:`, `s3:`)으로 판정하므로
   `backup` 처럼 다른 이름의 원격도 잡히고, bd 의 홍보 배너와
   「No remotes configured.」는 모양이 맞지 않아 자연히 빠진다. **bd 가 답하지 못하면
   (rc≠0) 통과가 아니라 실패다** — 방금 성공한 init 뒤에 답할 수 없는 질문은 「깨끗함」이
   아니다.
   복원 뒤에 **저장소 상태를 확인한다**: exclude 바이트가 스냅샷과 같고, HEAD 와
   `core.hooksPath` 가 그대로여야 한다. 그 위에 subject 가
   `bd init: initialize beads issue tracking` 인 커밋이 생겼으면 이관기가 크게 실패한다
   (자동으로 되돌리지 않는다). 실측: 실제 보드 셋(gds5 `3ad16be`, gds6 `23d6014d`,
   claunch `f139f7dc0`)이 그 커밋을 남겼다.
4. **네 가지를 비교한다: issues / comments / edges / tombstones.** 이관기의 비교는
   필수 단계이고, 손으로 확인할 때도 같은 네 축을 전후로 센다. **edges 는
   `bd export --all` 의 각 행 `dependencies` 길이를 세어야 한다** — `bd list` 의
   `dependency_count` 는 blocks 만 세고, `bd dep list` 는 값은 같지만 큰 보드에서
   끝나지 않는다(3495 이슈에서 40개 청크가 300초를 넘겼다). 이유와 실측은 3절
   「비교는 필수 단계다」에 있다.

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
옮긴다 — 아래는 2026-11-20~21 에 격리 환경에서 끝까지 돌려 확정한 것이다.

### 먼저 알아야 하는 것: bd 는 br 의 `.beads` 를 거절한다

br 의 `.beads` 를 그대로 둔 채 bd 를 부르면 **열지 않는다**(실측):

```
Error: historical SQLite workspace detected; explicit migration is required
before this bd version can open or modify the workspace.
```

그래서 아래 절차는 `.beads` 를 **통째로 옮기는 것**에서 시작한다. 복사(`cp`)가
아니다 — Dolt 저널은 복사로 깨지고, 백업은 원본을 그대로 두어야 되돌릴 수 있다.

### 절차 (운영자용)

`<이름>` 은 등록된 워크스페이스 이름이다. **포트 플래그는 없다** — shared-server
는 언제나 3308 이고, bd 가 자기 pin 에서 그 값을 읽는다.

```bash
# 1) br 보드를 JSONL 로 내보낸다. br 에 export 명령은 없다(0.7.1 실측).
cd <br 보드가 있는 디렉터리>
br sync --flush-only --force          # -> .beads/issues.jsonl

# 2) .beads 를 통째로 옮긴다(복사가 아니다). 원본이 곧 백업이다.
mv .beads .beads.br-original

# 3) 새 .beads 에 jsonl 만 둔다.
mkdir .beads
chmod 700 .beads
cp .beads.br-original/issues.jsonl .beads/issues.jsonl

# 4) claunch 로 보드를 만든다. issues.jsonl 이 있으면 거기서 재건한다.
claunch beads init --workspace <이름> --shared-server
```

`claunch beads init` 이 하는 일은 `init_board` 하나다: `bd init --shared-server`,
`types.custom`·`status.custom` 선언(이미 선언된 값과의 **합집합**), `bd import`,
`dolt commit`, `policy.yaml`, `.gitignore`. `status.custom` 을 손으로 나열할 필요가
없다.

#### tombstone 은 기본으로 버려진다 — 보존은 선택 사항이다 (실측)

`init_board` 는 import 를 **한 번만** 부르고, `bd import` 는 `tombstone` 행을
건너뛴다. 실측:

| 축 | br 원본 | `claunch beads init` 후 |
|---|---|---|
| rows | 2 | **1** |
| tombstone 1건 | 있음 | **없음** |
| 그 tombstone 을 가리키던 edge | 있음 | **없음** (`Skipped dependency: ... target not found`) |

**이것은 결함이 아니라 받아들인 동작이다**(사용자 결정 th-820326 m-e7f2f85a).
`init_board` 는 버린 개수를 보고한다 — `compare.dropped`(tombstone 행 수)와
`compare.dropped_edges`(한쪽 끝이 tombstone 인 edge 수) — 그리고 **그것으로
실패하지 않는다.** 그래서 이 보존 단계는 **선택 사항**이다: tombstone 을 꼭
남겨야 하는 보드만 아래를 덧붙인다.

```bash
# tombstone 행만 status="closed" 로 바꾼 임시 jsonl 을 만든다 (jq 등으로).
bd --db <root>/.beads/beads.db import --allow-stale -i .beads/issues.closed.jsonl
bd --db <root>/.beads/beads.db update <id> --status tombstone
```

이 단계를 하면 `dropped_edges` 로 보고되던 edge 도 되살아난다(대상 행이 다시
있으므로 두 번째 import 가 edge 를 받는다). `status.custom` 에 `tombstone` 이
선언돼 있어야 한다 — claunch 가 이미 넣는다. 선언 없이 부르면 `invalid status`
로 exit 1 이다.

### 비교는 필수 단계다

이관이 끝났다고 말하려면 **네 축을 전후로 세어야** 한다. 세지 않은 이관은
「명령이 0으로 끝났다」일 뿐이다.

| 축 | 어떻게 세나 |
|---|---|
| issues | `bd list --all --json` 의 길이 (또는 `bd export --all` 의 행 수) |
| comments | `bd export --all` 의 각 행 `comments` 길이의 합 |
| **edges** | **`bd export --all` 의 각 행 `dependencies` 길이의 합** (아래 참조) |
| tombstones | `bd list --all --status tombstone --json` 의 길이 |

**issues 를 `bd list --json` 으로 세지 않는다.** 기본 목록은 **closed 를 뺀다** —
그대로 세면 전후 비교가 서로 다른 모집단을 재게 된다.

**edges 는 `bd export --all` 의 `dependencies` 로 센다.** 세 방법이 서로 다른 것을
센다(실측, 이슈 4건에 parent-child·related·blocks 각 1건):

| 방법 | 값 | 무엇을 세나 |
|---|---|---|
| `export` 의 `dependencies` 배열 합 | 3 | 모든 타입 |
| `bd dep list` 합 | 3 | 모든 타입 |
| `bd list` 의 `dependency_count` 합 | **1** | **blocks 만** |

즉 `dependency_count` 는 parent-child·related 를 빼고 센다. 종류가 섞인 보드에서
이 값과 export 가 크게 갈리는 것은 이 성질로 설명되고, 어느 쪽이 옳은지는
무엇을 세려는지에 달렸다 — **이관 판정은 모든 타입의 의존을 세어야 하므로
export 의 `dependencies` 다.**

**`bd dep list` 를 쓰지 않는다 — 큰 보드에서 끝나지 않는다.** 위 표는 두 방법의
값이 같다는 것만 말하고, 비용은 말하지 않는다. 실측(2026-11-21, `claunch` 보드
3495 이슈, 의존 있는 행 999):

| ids 수 | `bd dep list` 1회 |
|---|---|
| 1 | 2.2초 |
| 20 | 20.7초 |
| 40 (이관기의 청크) | 69.3초 (유휴) / **300초 초과** (데몬 조회 부하 중) |

같은 보드의 `bd export --all` 전체가 **12.0초**다. 이관기가 보드를 두 번(계획·재구성
후) 재므로 40개 청크로는 176회 호출이 필요했다. 그래서 이관 경로에서 `dep list`
호출을 없앴다 — 계획과 재구성 후 비교 양쪽 모두 export 행에서 센다.

두 방법의 값이 같음은 이 보드에서 표본으로 확인했다: 의존 있는 행 25개의 id 에 대해
`dep list` 가 30건, 같은 행들의 export `dependencies` 가 30건, **원소 단위로 동일**.

**tombstone 이 한쪽 끝인 의존은 양쪽에서 세지 않는다.** `bd import` 가 그 의존을
건너뛰므로(양 끝 어느 쪽이든), 세면 정상 동작하는 보드가 실패한다.
`rebuild_axes` 가 재구성 쪽에 적용하는 것과 같은 규칙이다.

br 쪽에서 하나 더: **br 의 export 는 의존 대상이 tombstone 이 되면 그 의존을
잃는다**(실측: 대상 open 일 때 1, tombstone 이 되면 **0**). 그러므로 br 원본을
export 로 세면 과소 계수한다. 이 둘은 별개의 사실이고, 어느 쪽도 다른 쪽의
설명이 아니다.

### 이 경로가 남기던 것 — `beads.db` 디렉터리

`--db` 를 주면 bd 가 그 경로를 **디렉터리로** 만든다. shared-server 보드는 실제
DB 를 shared root 에 두므로 이 디렉터리는 **비어 있다.** 실측: `claunch beads
init` 이 끝난 뒤 `.beads/beads.db` 가 0개 항목의 디렉터리로 남아 있었다.
(embedded 보드에서는 이 경로가 아예 생기지 않는다 — 실측: `bd init` 후
`beads.db` 가 없고 데이터는 `embeddeddolt/` 에 있다.)

이제 두 경로가 모두 그것을 지운다: 이관기(`claunch beads migrate`)와
`claunch beads init`(claunch-d4z32.2). 지우는 호출은
`beads_board_migrate.discard_empty_db_dir` 하나이고 **`rmdir`** 이다 — 내용이
있으면 커널이 거절하므로 실제 보드를 잃을 수 없다.

이 정리가 필요한 이유는 아래 판정이 아니라 **디렉터리를 남겨 두면 헷갈린다**는
것과, `--server --server-port N` 보드의 표식(`dolt-server.port` 가 있는
`beads.db` 디렉터리)과 모양이 겹친다는 것이다.

`BoardRef.exists()` 는 이 빈 디렉터리를 **없는 보드로** 센다(docstring: 「The empty
husk still reads as absent」). 그래서 남아 있어도 「보드는 있는데 읽을 수 없다」가
되지 않고, 오히려 그 보드를 만들려는 재시도가 「이미 있음」으로 거절되지 않는다.

> **측정 방법 상자 — 운영자는 이 플래그를 쓰지 않는다**
>
> 아래는 위 절차를 **3308 을 건드리지 않고** 재현할 때만 쓴다. 이 플래그를 운영
> 절차에 복사하면 보드가 자기 로컬 서버를 갖게 되어 shared-server 가 아니게 된다.
>
> - 임시 포트를 잡고 `--server-port N` **과** `BEADS_DOLT_PORT=N` 을 **둘 다** 준다.
>   하나만 주면 bd 가 「Shared Dolt server ... is unreachable; auto-start started a
>   repo-local server」로 거절한다(실측).
> - **bd 는 `$HOME` 이 아니라 passwd 의 홈에서 `~/.beads` 를 찾는다.** `HOME` 만
>   돌려도 bd 는 실제 홈을 본다. 그리고 `--db` 경로에서 **상위로 걸어 올라가며**
>   `.beads` 를 찾으므로, 작업 디렉터리가 실제 홈 아래에 있으면 실제 홈의 보드를
>   잡는다(`This workspace is already initialized`). 격리 측정은 **실제 홈 밖의
>   경로**에서 하고, 공유 루트는 `BEADS_DOLT_DATA_DIR` 로 따로 지정한다.
> - `BEADS_DIR` 은 쓰지 않는다 — shared-server 모드에서 workspace 발견이 깨진다.

### 이 경로의 한계

- **`migrate` 에 편입되지 않았다.** br 은 손으로 해야 한다. 자동화하려면 이관기에
  「br 보드 읽기」갈래를 더해야 하고, 그것은 별도 작업이다.
- **`init_board` 는 tombstone 을 나르지 않는다**(위 실측). 받아들인 동작이고,
  버린 개수를 `compare.dropped` / `compare.dropped_edges` 로 보고한다
  (claunch-d4z32.2). 보존이 필요하면 위의 선택 단계를 덧붙인다.
- br 의 `delete` 는 의존 링크도 함께 지운다. 원본 jsonl 을 보고 판단한다.
- br 이 만드는 `.beads/beads.base.jsonl`(3-way merge 기준)은 이관에 쓰지 않는다.

### 게이트 락 — `bd init --shared-server` 이 거절되는 이유

`bd init --shared-server` 는 쓰기 전에 공유 루트의 락 파일에 **배타 flock** 을
잡는다. 그리고 **고정 5.1초**만 기다린 뒤 포기한다 — 환경변수로 늘릴 수 없다.

```
~/.beads/shared-server/dolt.gate.lock
```

경쟁자는 둘이다.

| 누가 | 어떻게 | 얼마나 |
|---|---|---|
| `bd serve` | 프로세스 수명 내내 SHARED flock 을 쥔다 | 상주 |
| 모든 `bd` 질의 | shared-server 보드를 열 때마다 SHARED flock 을 잠깐 쥔다 | 실측 약 0.07초 |

**상주 serve 하나로 init 이 거부된다.** worker-bdserve 의 격리 표(2026-11-20):
`bd serve` 하나가 떠 있는 동안 새 보드의 `bd init --shared-server` 가 **3회 모두
거부**됐다. 질의만 폴링하는 경우는 통과했다(짧은 READ 는 bd 의 5.1초 안에 들어간다).
이것이 이 이슈의 출발점이다.

거절 문면은 bd 자신의 것이다:

```
bd init refuses to run over live bd activity on this workspace:
workspacegate: ~/.beads/shared-server/dolt.gate.lock (exclusive mode) held by another process
```

**출처**: 2026-11-20, gds6 이관 시도(`claunch beads migrate gds6 --execute`)가
init 단계에서 거부되며 남긴 출력에서 그대로 옮겼다. 보드의 이슈
`claunch-d4z32` 코멘트에 실행 기록과 함께 남아 있다. 다른 bd 버전에서는 문면이
달라질 수 있으므로, 코드는 이 문면을 **정확히 일치**시키지 않고
`workspacegate:` / `held by another process` / `Could not acquire lock` 조각으로
판별한다(`beads_gate.REFUSAL_MARKERS`).

**누가 쥐고 있는지 찾는 법** — 읽기 전용이다:

```
grep dolt.gate.lock /proc/locks        # 6번째 필드 = 장치(16진 2개) : inode(10진)
tr '\0' ' ' < /proc/<pid>/cmdline       # 5번째 필드(pid)의 정체
```

**6번째 필드의 진법이 갈린다.** 장치 major/minor 는 16진, inode 는 **10진**이다.
실측(2026-11-21):

```
st_ino = 7021863            (16진으로 쓰면 6b2527)
커널이 찍는 값 : 08:30:7021863
```

inode 까지 16진으로 만들면 같은 파일을 가리키면서도 아무것도 찾지 못하고,
「홀더 없음」이라는 틀린 답이 나온다. 이 문서의 첫 판과 코드의 첫 판이 함께 그
실수를 했다 — 픽스처도 코드와 같은 형식으로 손수 만들었기 때문에 시험은 초록이었다.

`proxy.lock` 은 **다른 락**이다. 이 게이트와 무관하다.

#### starvation — 상주 serve 를 세워도 끝나지 않는다

`flock` 은 writer 우선권이 없다. READ 홀더가 끊김 없이 겹치면 EX 는 영영 못 들어간다.
격리 실측(홀더 유지 0.07초, 쓰레기 락 파일):

| 동시 READ 홀더 K | init 통과 | 비고 |
|---|---|---|
| 0, 1, 5, 10, 15 | 3/3 | K=15 까지는 항상 들어간다 |
| 20 | **0/3** | 세 번 반복 모두 0/3 |

대기 시간을 5초에서 **20초로 늘려도 결과는 0/3 그대로**였다. 큐가 아니라
라이브락이므로 타임아웃을 늘리는 것은 대책이 아니다. 반대로 READ 유지 시간이
길어지면(0.2초) K=20 에서 1/3 로 조금 나아진다 — 축은 총량이 아니라 겹침이다.

이 수치는 **flock 으로 잰 것이고 bd 로 잰 것이 아니다**(bd 를 격리에서 돌리려면
3308 을 잡아야 한다). 실제 게이트에서 관측된 최대 동시 READ 홀더는 20초/0.05초
표본에서 **1** 이었다. 그 시점에 공유 게이트를 쓰는 보드는 **gds5 와 gds6 둘**이었고
(둘 다 `dolt_mode: server`), 60초 관측에서 홀더가 두 보드 사이를 번갈아 나타났다.
`claunch` 보드는 그때 아직 `embedded` 라 게이트를 건드리지 않았다.

**재측정했다**(claunch-gjn9e, 2026-11-21). 네 보드가 모두 server 모드가 되고
daemon 이 7wrri 코드로 도는 상태에서, 게이트를 0.05초 간격으로 600초 샘플링했다
(표본 9,375, 실효 주기 0.064초). 보유자를 cmdline 으로 `bd serve` 와 질의로 갈랐다:

| 무엇 | peak | 평균 | 분포 |
|---|---|---|---|
| 총 보유자 | 14 | 2.346 | — |
| **`bd serve` 보유자** | 3 | **2.000** | `{2: 9374, 3: 1}` |
| **질의 보유자** | 12 | **0.346** | 0이 69.4% |

두 가지가 읽힌다.

1. **starvation 축은 아직 임계 미만이다.** 질의 보유자 peak 12, 평균 0.35,
   69% 표본이 0 이다. 위의 라이브락 임계(K≥20) 아래다. 2026-11-20 15:44Z 에
   관측된 「약 20 동시 dep list」는 지금 이 보드들에서 재현되지 않는다 — 그것이
   없었다는 뜻이 아니라, 지금 이 측정에서 재현되지 않는다는 뜻이다.
   fan-out 을 줄이는 일(claunch-pnu1o)은 그 관측과 embedded 시절의 60초 지연
   때문에 여전히 유효하다.

2. **그런데도 EX 는 들어가지 못한다 — 원인이 질의가 아니라 serve 다.**
   serve 보유자가 `{2: 9374, 3: 1}` 로 **거의 항상 2개**다. 질의가 0인 표본이
   69.4% 있고 질의 없는 최장 연속이 **8.90초**였는데도, 그 구간에도 serve 가
   락을 쥐고 있었다. 행동으로도 확인했다: `flock -x -w 5.1` 5회 연속 **5/5 거부**.

그러므로 지금 이 기계에서 shared-server init 을 막는 것은 **resident serve** 이고,
7wrri 의 pause 가 그것을 없앤다. drain 은 그 위에 얹히는 두 번째 방어이며,
이 측정에서는 아직 필요해진 적이 없다.

#### claunch 가 하는 일

1. **init 을 감싼다.** shared-server init 은 전부 `beads_gate.run_init` 을 지난다
   (`create_board`, `run()` 재건, 이관 실행기).
2. **pause.** 데몬이 소유한 (= 스스로 띄웠거나 레코드를 채택한) `bd serve` 를
   세운다. `beads.bd_serve.<board>` 설정은 **남기고**, 주소 레코드는 지운다 —
   레코드는 죽은 pid 를 가리키게 되기 때문이다.
3. **drain.** 데몬 자신의 shared-server 보드 호출(폴링·엣지 스캔)을 창이 열린
   동안 문 앞에서 세우고, 진행 중인 것들이 끝나기를 기다린다. starvation 의
   원인 중 claunch 가 없앨 수 있는 유일한 몫이다.
4. **bounded retry.** 6회 / 180초 상한. 같은 홀더 집합이 3회 연속 거절하면
   상주 홀더로 판단해 일찍 멈춘다.
5. **resume.** `finally` 에서 무조건. 성공·거절·예외 셋 다. `pause_all()` 도
   `try` 안에 있다 — pause 도중 실패해도 이미 내려간 serve 를 다시 올린다.
6. **창에 TTL(300초).** pause 와 resume 은 서로 다른 요청이다. 그 사이에 CLI 가
   죽으면(SIGKILL, 셸 종료) 창을 닫을 것이 없으므로, TTL 이 지나면 스스로 열리고
   로그 한 줄을 남긴다. 그렇지 않으면 모든 shared-server 보드 읽기가 데몬 재기동까지
   멈춘다.
7. **남의 것은 죽이지 않는다.** 다른 세션의 `bd list` 는 우리 것이 아니다.
   거절 문면이 본 홀더(pid + cmd)를 이름으로 적는다.

CLI(이관 실행기, `claunch beads init`)는 데몬 API 로 pause/resume 을 부른다
(`POST /api/beads/gate/pause`, `/api/beads/gate/resume`). 데몬이 없으면 아무것도
세우지 못하고, 그 사실이 출력에 남는다.

수동 대체 경로: 그 보드의 serve 를 세우고, init 을 돌린 뒤, 다시 올린다. CLI 에
`claunch beads serve` 라는 하위 명령은 없다 — Settings 페이지의 Restart 버튼이
부르는 데몬 라우트가 정본이다:

```
POST /api/beads/serve/<board>/restart        # 그 보드의 serve 만 재기동
claunch beads migrate <board> --execute
```

**보드별 on/off 스위치는 없어졌다** (claunch-k4trz). 보드를 serve 하는지는
보드 자신의 저장 모드가 정한다(`beads_service.board_board_mode` 가 `server` 인
보드만). 그래서 위 절차에 `{"enabled": false}` 단계가 없다 — 정지/재개가
필요하면 gate pause/resume 을 쓰고, 기동만 다시 하려면 restart 를 쓴다.

예전 판은 `PUT /api/beads/serve/<board> {"enabled": true|false}` 를 썼고
`false` 가 `.claunch.yaml` 의 `beads.bd_serve.<board>` 값까지 지웠다. 그 키는
이제 **serve 가 실제로 듣는 주소**를 적는 자리이고(데몬이 기동 때 쓴다),
스위치가 아니다. 부팅 시 `bootstrap` 이 server 모드가 아닌 보드의 항목을
정리하고, server 모드 보드의 항목은 새 주소로 이관한다.

### `inbox` — 저장소 밖, 로컬 전용 보드

`claunch-default` 가 하던 "저장소에 속하지 않는 보드" 자리는 이제
`inbox`(`beads_db.INBOX_BOARD`)가 맡는다. 자리는
`<런처 홈>/boards/inbox/.beads` 이고, 체크아웃 밖이라 어떤 `bd` 도 위로
걷다가 찾지 않으며 git 에도 들어가지 않는다. 만들 때부터
`--shared-server` 다 — 머신 전역 스위치가 꺼져 있어도 그렇다.

**어떤 relay 의 `allow_boards`/`allow_writes` 에도 들어갈 수 없다.**
`store.set_allow_boards` 가 그 이름을 **거절**하고, 읽는 쪽
(`allowed_boards`/`allow_writes`)도 걸러 낸다 — 손으로 고친 설정 파일도
막힌다. 설정 화면은 그 상자를 비활성으로 그린다.

`claunch-default` 의 relay allow 항목은 한 번 `claunch` 로 옮겨진다
(`store.migrate_inbox_allow`, 이름은 `beads_db.RETIRED_DEFAULT_BOARD`) — 오늘 새어 나가던 보드가 `claunch` 이고,
그 보드의 이슈가 거기 남기 때문이다. 옮길 수 없는 relay(환경 변수로만 선언된
행)가 있으면 그 실행은 「이미 함」 표시를 남기지 않는다 — 표시를 남기면 그
skip 이 영구 구멍이 된다.

`claunch-default` 는 은퇴했다(claunch-58gv7). 데몬은 더 이상 그 핀을 만들지
않는다(`ensure_default` 삭제). 보드 목록에도 그 행이 없다. 어느 워크스페이스·저장소에도
속하지 않는 디렉터리는 보드가 없다. `inbox` 는 위치로 해석되는 기본값이 아니고, 이름으로
쓰는 보드다. 남은 핀은 은퇴 뒤 첫 기동에서 한 번 지운다(`beads_db.retire_default_pin`,
사용자 승인 th-a81164 m-1bb849ea). 지우는 키는 `beads.boards.claunch-default` 와
`beads.bd_serve.claunch-default` 이다. 핀이 등록 워크스페이스 보드와 같은 DB 를
가리킬 때만 지운다. 다른 경로를 가리키면 보존하고 경고 로그를 남긴다. 설정 API 로는
뗄 수 없다 — 행이 없는 이름은 404 다.

## 4. 옛 규칙 문면 대조표

세션·운영자가 옛 문면을 그대로 믿으면 위 절차를 건너뛴다. 아래가 그 대조다.

| 옛 문면 | 현재 사실 |
|---|---|
| 「보드는 SQLite 파일 `.beads/beads.db`」 | 지금 보드의 저장소는 데이터베이스다 — shared-server 보드면 shared root 안 `dolt_database` 이름의 DB, embedded 보드면 `.beads/embeddeddolt/`. br 보드만 `.beads/beads.db` 가 SQLite 파일이었다 |
| 「보드는 `.beads/embeddeddolt/` 디렉터리다」 | embedded 보드에만 참이다. shared-server 보드에는 `embeddeddolt` 가 **없다**(실측) |
| `br sync --flush-only` 로 DB 를 내보낸다 | 보드 바이너리는 `bd` 다. 내보내기는 `bd export -o .beads/issues.jsonl` |
| 「보드 명령은 `br`」 / `beads_rust` | `bd` (Dolt). `br` 은 retire 중인 옛 구현이다(claunch-nw6b1) |
| 「이 워크스페이스는 자기 보드 파일을 갖는다」 | 보드의 실체는 `.beads/` 안의 SQLite 파일이 아니다. embedded 보드는 데이터가 `.beads/embeddeddolt/` 에 있고, shared-server 보드는 이 머신의 서버 안에 있다 |

### 정본 위치

문면이 남아 있던 자리와 처리:

- `src/claude_launcher/prompt_packs/beads.md` — 세션에게 배포되는 정본. 고쳤다.
- `README.md` 「Each workspace's issue board」 절 — 보드를 SQLite 파일로 단정하던
  문장. 고쳤다.
- `src/claude_launcher/install.py` 의 board-denial 주석 — 「the issue board is the
  SQLite database」. 고쳤다.
- `src/claude_launcher/mesh_install.py` 의 「Never write to `.beads/issues.jsonl`」
  절 — 같은 단정. 고쳤다.
- 이 문서 자신의 대조표 마지막 행 — 「`.beads/` 에는 그 보드의 설정·모드·export 만
  있다」. embedded 보드에 거짓이라 고쳤다.
- 정본 워크플로 넷(`workflows/improv-pm.yaml`, `improv-leader.yaml`,
  `improv-worker.yaml`, `v2/improv-common.yaml`)의 beads(br) 규칙 절 — 「보드는 이
  머신의 shared Dolt server 안 데이터베이스이고」. 고쳤다. 프로젝트 레이어는
  `tools/sync_project_layer.py` 로 다시 만들었다(`--check` 통과).
- `AGENTS.md`·`CLAUDE.md` 의 「일감의 정본은 beads다」 절 — 「`.beads/embeddeddolt/`
  디렉터리다, SQLite 파일이 아니다」 와 「보드의 실체는 `.beads/beads.db`」. 둘 다
  고쳤다. 지금은 `AGENTS.md` 가 정본이고 `CLAUDE.md` 는
  `tools/sync_claude_md.py` 가 `AGENTS.md` 에서 생성하는 사본이다 — 문장은
  `AGENTS.md` 에서 고치고 `uv run --no-sync python tools/sync_claude_md.py` 로
  다시 만들며, `--check`(테스트가 매번 실행한다)가 두 파일의 드리프트를 잡는다.

이 절차를 이관기 코드 주석(`beads_board_migrate`)에는 적용하지 않았다 — 그 주석은
이관 대상이 embedded 라는 전제 위의 것이고, 그 전제는 지금도 맞다.

**한 번 더 걸린 함정**: 1차 수정에서 `.beads/` 를 「설정·모드·export 만 있는
곳」으로 적었다. 그것은 embedded 보드에 거짓이다 — 그 보드의 데이터는
`.beads/embeddeddolt/` 에 있다. 이 저장소·gds6·shelter-zero 가 지금 embedded 이므로,
문면을 고칠 때는 **두 갈래를 함께** 적는다(embedded 는 `.beads/embeddeddolt/`,
shared-server 는 이 머신의 서버). 한 갈래만 적으면 나머지 갈래의 보드가 고장으로
보인다.

**고치지 않은 것과 이유**: `tests/` 안의 `br sync --flush-only` 언급은 대부분
「그 명령이 이 파일을 덮어쓴다」는 **역사적 사실**을 재는 시험이고, 그 문면을 지우면
시험이 재는 대상이 사라진다. 그 자리들은 옛 문법을 인용할 뿐 세션에게 규칙으로
배포되지 않는다.

---

## 5. 세션 규칙과 운영 주의

### 세션이 지키는 것 — 보드 쓰기는 `claunch beads` 로만

claude 세션 안에서 보드를 읽고 쓰는 길은 **`claunch beads` 하나**다. 이것은
편의가 아니라 규칙이다: claunch 가 이 워크스페이스의 보드를 찾아 `--db` 를 붙이고
`--actor $CLAUNCH_SESSION` 을 달아, 감사 기록이 세션을 가리키게 한다.

- **`bd` 를 직접 부르지 않는다.** 예외는 하나뿐이다 — **claunch 세션 밖**(데몬이
  없는 사람의 셸)에서, 이 문서의 이관 절차를 수행할 때. 이 문서에 `bd` 가 보이는
  것은 그 경우이고, 세션 안에서 그대로 따라 치면 안 된다.
- **`.beads/issues.jsonl` 을 직접 고치지 않는다.** 보드의 실체는 데이터베이스이고
  jsonl 은 `bd export` 가 낸 산출물이다. 손으로 쓴 줄은 다음
  export 에서 경고 없이 사라진다. 내보내기는 `bd export -o .beads/issues.jsonl`,
  되돌리기는 `bd import -i <파일>` 이고 둘 다 사람의 판단이 있을 때만이다.
- **조회는 `--json` 으로** 받는다: `claunch beads show <id> --json` 등.

이 절의 `bd` 명령은 위 이관 절차(3절)의 것이다. 세션 작업 중 보드 조작에는 쓰지
않는다.

### 운영 주의

- **감독자(`claunch beads service`)**: 이 머신의 shared server 를 지키는 프로세스다.
  한 머신에 하나만 돈다(flock). `claunch beads service` 는 스스로 detach 해서 뜨고
  로그 경로를 한 줄 출력한 뒤 반환한다. 디버깅은 `--foreground`.
- **3308 을 직접 잡지 않는다.** shared server 는 감독자가 띄운다.
- **`BEADS_DIR` 을 쓰지 않는다** — shared-server 모드에서 workspace 발견이 깨진다.
- **이관 중에는 그 보드를 쓰는 세션을 멈춘다.** 보드 디렉터리를 `mv` 하는 순간
  그 경로를 읽던 세션은 「no beads database found」를 본다.
- **백업은 지우지 않는다.** 비교가 끝나고 운영자가 확인할 때까지 남긴다.
- **데몬 재기동·정지는 사용자의 명령이다.** 에이전트 세션은 실행하지 않는다.

---

## 6. 원격으로 선언한 보드의 로컬 사본을 호스트로 옮긴다 (dump)

클라이언트 데몬에서 보드를 원격으로 선언하면(`beads.remote.<board>`, Settings ▸
Beads), 그 데몬은 이후 그 보드의 호출을 전부 relay 를 거쳐 호스트로 보낸다.
선언 전에 이 머신에서 관리하던 이슈는 로컬 데이터베이스에 남고, 자동으로
옮겨지지 않는다. Workspaces 페이지의 Beads boards 카드에서 원격 선언된 보드
행의 「Dump local → <host>」로 옮긴다(claunch-6hhbz.3).

### 순서

1. **미리보기** — 두 보드를 읽기만 한다(`POST /api/beads/dump/<board>/preview`).
   로컬 이슈마다 아래 넷 중 하나로 분류한다.
2. **충돌 비교** — 「다름」 이슈마다 비교 필드의 client 값과 server 값을 나란히 보여 준다.
3. **선택** — 이슈마다 use client / use server 를 고르거나 「모두 use client」·
   「모두 use server」를 누른다.
4. **실행** — 확인 대화상자 뒤 `POST /api/beads/dump/<board>/apply`.
5. **결과 요약** — 쓴 것·변경 없음·건너뜀·실패 건수와 실패 목록.

### 분류

비교 필드는 `title`, `description`, `status`, `priority`, `issue_type`, `assignee`,
`labels`(집합), `notes` 다. 문자열 끝 공백, 키가 없는 것과 빈 값은 같은 내용으로 본다.

| 분류 | 조건 | 쓰기 |
|---|---|---|
| 서버에 없음 | 같은 id 가 서버에 없다 | 같은 id 로 create. status 도 create 에 함께 싣는다(closed 포함) |
| 같음 | 비교 필드가 모두 같다 | 필드는 쓰지 않는다 |
| 다름 | 비교 필드가 하나라도 다르다 | use client 면 다른 필드를 update, use server 면 필드를 쓰지 않는다 |
| 제외 | prefix 가 서버 보드와 다르다, 또는 tombstone | 쓰지 않는다 |

- 같은 이슈 판정: id 가 같고 두 보드의 prefix 가 같을 때만 같은 이슈다. prefix
  매핑 표는 없다. 서버 보드가 비어 있어 prefix 를 알 수 없으면 제외하지 않고,
  bd serve 가 다른 prefix 의 id 를 거절하면(400 `force_id_prefix`) 그 이슈의 실패로 보고한다.
- 코멘트와 의존 엣지는 분류에 쓰지 않는다. 모든 분류와 두 선택 모두에서
  **합친다** — 서버에 없는 것만 더하고 아무것도 지우지 않는다.
  - 엣지는 `(issue_id, depends_on_id, type)` 으로 비교한다. 상대 이슈가 서버에도
    없고 이번 dump 에도 없으면 건너뛰고 사유를 남긴다.
  - 코멘트는 relay 가 작성자를 클라이언트 머신 이름으로 덮어쓰므로(`_with_actor`),
    본문 앞에 `[dumped from client: <author> @ <created_at>]` 머리말을 붙인다.
    중복 판정은 머리말을 뗀 본문으로 한다. 같은 dump 를 다시 돌려도 코멘트는 늘지 않는다.
- dump 뒤 로컬 보드는 그대로 둔다. 로컬 사본은 읽기만 한다(`Board.br_local`).

### 서버에서 작업 중인 이슈 (보호 행)

서버 사본이 `in_progress` 이고 assignee 가 있는 「다름」 이슈는 보호 행이다.
bd serve 는 다른 actor 의 assignee 이전을 `already_claimed` 409 로 거절하고, 이를
넘기는 `force` 는 그 세션의 claim 을 끊는다(실측, bd 1.3.4). 그래서:

- 보호 행에는 「서버에서 <assignee> 가 작업 중」 경고가 붙는다.
- 「모두 use client」는 보호 행을 건너뛴다.
- 사용자가 그 행에서 use client 를 직접 고를 때만 적용되고, 그때만 `force` 를 싣는다.
  데몬도 `force` 목록에 없는 보호 행의 use client 를 건너뛴다.

### 쓰기 경로와 게이트

쓰기는 `Board.br` → `RemoteBackend` → 호스트의 `/peer/beads/<board>` 하나뿐이다.
호출 정책(delete·sweep 거절), 호스트 relay 줄의 `allow_writes`, actor 덮어쓰기가
그대로 적용된다. 미리보기와 실행 사이에 서버 이슈가 바뀌었으면(revision 변화) 그
이슈는 쓰지 않고 「미리보기 이후 서버에서 바뀜」으로 건너뛴다.

서버 코멘트 읽기는 호스트가 자기 CLI 로 답한다 — relay 동작 `comments.list`
(`beads_relay.CLI_OPERATIONS`)가 `bd comments <id> --json` 을 실행한다. 읽기
게이트(`allow_boards`)를 쓰고, 로컬 전용 보드(`inbox`)는 거절된다. 이 동작이 없는
옛 호스트에서는 서버에 이미 있는 이슈의 코멘트를 보내지 않고, 미리보기가 그 사실을 표시한다.

### 부분 실패

이슈 하나가 작업 단위다. 순서는 필드(create/update, 부모 먼저) → 엣지 → 코멘트다.
한 단계가 실패하면 그 이슈의 남은 단계만 멈추고 다음 이슈로 넘어간다. 되돌리기는
하지 않는다(delete 는 호출 정책 밖이다). 결과의 이슈별 행에 완료한 단계, 실패한
단계, 오류 사유가 남는다. 다시 미리보기를 하면 현재 상태로 다시 분류하므로 남은
것만 다시 시도된다.
