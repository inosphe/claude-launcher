# 보드 복원 절차서

이 문서는 shared-server 보드를 `refs/dolt/data` 백업에서 되살리는 절차다.
근거는 claunch-v9bpb 의 격리 실측이고, 그중 복원 경로를 정한 것은 코멘트 8·9,
단계표는 코멘트 10·11 이다.

**실행은 사람이 한다.** 이 저장소의 코드는 복원을 수행하지 않는다 — 대시보드에도
CLI 에도 복원 버튼이나 명령이 없다(사용자 결정 A, Thread #15 `m-4a87d96d`).
이 문서는 그 사람이 따라 하는 순서다.

## 0. 이 절차가 존재하는 이유

bd 의 백업 경로 둘로는 보드를 되살릴 수 없다. 격리 환경에서 잰 결과다.

| 경로 | 결과 | 판정 |
|---|---|---|
| (라) `bd backup init` → `sync` → `restore --force` | sync 는 성공하나 restore 뒤 bd 가 DB 를 못 연다 | 복원 경로 아님 |
| (라) 같은 오류 계열 | `failed to open database: schema skew check: probing schema_migrations existence: Error 1105 (HY000): no root value found in session` | bd 쪽 결함 |
| (나) dolt CLI 로 `refs/dolt/data` clone | 427 청크, `issues` 행과 `schema_migrations` 를 정상으로 읽음 | **데이터와 dolt 는 정상** |
| (가) 그 clone 을 `<shared>/dolt/<db>` 에 직접 배치 | bd 가 보드를 정상으로 열고 네 축이 before 와 일치 | **이 절차의 경로** |

핵심은 bd 의 post-clone store init 을 타지 않는 것이다. dolt CLI 가 만든
디렉터리를 서버 데이터 자리에 그대로 놓으면 bd 는 그것을 열기만 한다.

시험 `tests/test_beads_dolt_backup_restore.py` 가 이 값을 고정한다. xfail 둘은
「bd 만으로는 복원이 안 된다」는 기록이라 그대로 둔다 — 초록으로 바꾸려고 지우지
않는다.

## 1. 단계표

단계마다 셋을 적는다: 실패하면 멈출 자리, 되돌림 방법, 누가 하는지.

| # | 단계 | 서버 정지 | 누가 | 실패하면 멈출 자리 | 되돌림 |
|---|---|---|---|---|---|
| 1 | 서버 정지 확인 (자동 정지 없음) | 필요 | **사람** | 서버가 떠 있으면 아무것도 하지 않는다 | 중단 해제 |
| 1a | 원격 등록 뒤 `sync.remote` 키 제거 | 불필요 | 사람 | 키가 남아 있으면 멈춘다 | 원격은 유지되고 키만 사라진다 |
| 2a | 임시 위치로 `dolt clone` → 네 축 읽기 | 불필요 | 사람 | 네 축이 비면 **여기서 멈춘다** — 백업이 무효다 | 임시 디렉터리 삭제 |
| 2 | 기존 `<shared>/dolt/<db>` 를 옆 이름으로 `mv` | 필요 | 사람 | `mv` 가 실패하면 2a 로 돌아간다 | 옆 이름을 되돌린다 |
| 3 | git 원격에서 `dolt clone` 으로 그 자리에 배치 | 필요 | 사람 | clone 이 실패하면 보관본을 되돌린다 | 보관본 복원 |
| 4 | bd 로 보드 열기 | 불필요 | 사람 | **bd 가 열지 못하면 여기서 멈춘다** — 3 이 잘못됐다 | 2 로 |
| 5 | 네 축 대조 | 불필요 | 사람 | 축이 원본 기록과 다르면 멈추고 보고한다 (자동 재시도 없음) | 보관본 복원, 그 뒤 보고 |

보관본(`<옆 이름>`) 삭제는 **사람 몫**이다. 이 절차는 지우지 않는다.

## 2. 1단계 — 서버 정지 확인

데몬과 Dolt 서버를 내리는 일은 세션 전체에 영향을 준다. 그래서 자동 정지는 두지
않는다(claunch-v9bpb 코멘트 11). 이 절차는 **서버가 이미 멈춰 있는지만 확인**하고,
떠 있으면 아무것도 하지 않고 사람에게 안내한다.

```sh
# 서버가 떠 있는지 확인한다. 무언가 응답하면 복원을 시작하지 않는다.
lsof -nP -iTCP:<BEADS_DOLT_PORT> -sTCP:LISTEN
```

출력이 있으면 정지가 필요하다는 뜻이다. 정지 명령은 이 문서가 적지 않는다 —
`claunch daemon restart` 와 `claunch daemon stop` 은 사용자만 실행한다.

## 3. 1a — 원격 등록 뒤 `sync.remote` 키 제거

`bd dolt remote add` 는 `.beads/config.yaml` 에 `sync.remote` 키를 **함께** 쓴다.
사용자가 네 보드에서 이 키를 제거한 이력이 있으므로, 원격 등록 뒤 키만 지우고
Dolt 원격은 남긴다.

측정된 동작이다(격리 홈 + `--shared-server` 보드).

```
bd --db <board>/.beads/beads.db dolt remote add origin <url> --allow-git-origin
→ Added remote "origin" → <url>
   config.yaml 76: sync:
   config.yaml 77:     remote: <url>          ← 새로 생김
```

`--allow-git-origin` 여부, URL 이 git origin 과 같은지 여부와 무관하게 생긴다.
claunch 코드가 아니라 bd 자체 동작이다.

```
bd --db <board>/.beads/beads.db config unset sync.remote
→ Unset sync.remote (in config.yaml)
```

지운 뒤에도 `dolt remote list` 에 `origin` 이 남는다. **원격은 유지한 채 키만**
지울 수 있다.

## 4. 2a — 임시 위치로 clone 해서 네 축을 읽는다

지우기나 옮기기 **전에** 백업이 실제로 읽히는지 본다. 아무도 읽어 본 적 없는
백업은 아직 백업이 아니다.

임시 위치는 저장소 밖, 세션별 스크래치 아래로 잡는다(`$CLAUNCH_SCRATCH`, 없으면
`mktemp -d`). Dolt 는 clone 대상이 미리 있으면 거절하므로 존재하지 않는 경로를 준다.

```sh
DOLT_CLONE="${CLAUNCH_SCRATCH:-$(mktemp -d)}/restore-probe"
dolt clone file://<repo>.git "$DOLT_CLONE"
cd "$DOLT_CLONE" && dolt sql -q "SELECT COUNT(*) AS n FROM issues"
```

`issues` 건수가 0 이거나 명령이 실패하면 **여기서 멈춘다.** 그 백업으로는 복원하지
않는다. 백업 저장소 자체를 먼저 고친다.

네 축은 이렇게 센다(시험의 `_axes` 와 같은 정의).

- **이슈**: export 한 행 수
- **코멘트**: 행마다의 코멘트 수 합
- **엣지**: tombstone 이 아닌 행에서, 양 끝이 tombstone 이 아닌 의존 수 합
- **tombstone**: `status` 가 `tombstone` 인 행 수

2a 에서 읽은 값을 적어 둔다. 5단계가 이 값과 대조한다.

## 5. 2단계 — 기존 데이터 디렉터리를 옆으로 옮긴다

삭제가 아니라 `mv` 다. `cp` 는 Dolt 를 깨고, `rm` 은 되돌림이 없다.

```sh
SHARED=<런처 홈>/.beads/shared-server/dolt
mv "$SHARED/<db>" "$SHARED/<db>.before-restore-$(date -u +%Y%m%dT%H%M%SZ)"
```

옆 이름은 지운 것이 아니므로 그대로 남는다. 이 보관본을 지우는 것은 사람이
따로 결정한다.

## 6. 3단계 — git 원격에서 그 자리로 clone 한다

```sh
dolt clone file://<repo>.git "$SHARED/<db>"
```

`file://` 뒤의 경로는 `refs/dolt/data` 를 담은 git 저장소다. 네트워크 원격이면
`file://` 대신 그 URL 을 쓴다.

이 블록의 자리표시자 둘은 앞 단계에서 정한 값으로 바꾼다. 같은 셸 세션이면
2단계의 `SHARED` 가 이미 서 있고, `<db>` 는 2단계에서 옆으로 옮긴 그 이름이다.

- `<repo>.git` → 백업을 받은 git 저장소의 경로 또는 URL
- `<db>` → 보드의 데이터베이스 이름 (옮기기 전 `$SHARED` 아래에 있던 그 이름)

## 7. 4단계 — bd 로 연다

clone 이 제자리에 있으면 bd 는 post-clone store init 을 타지 않고 그것을 연다.
이것이 (가) 측정의 내용이다.

```sh
bd --db <board>/.beads/beads.db export --all > /dev/null
```

bd 가 열지 못하면 **멈춘다.** 3단계가 잘못된 것이다. 2단계 보관본을 되돌리고
원인을 조사한다 — 4단계에서 다른 명령을 시도하며 넘어가지 않는다.

## 8. 5단계 — 네 축을 대조한다

2a 에서 적은 값과 지금 값을 비교한다.

```sh
bd --db <board>/.beads/beads.db export --all
```

네 축이 모두 같아야 복원이 끝난다. 하나라도 다르면 멈추고 보고한다. 자동
재시도는 없다 — 같은 입력으로 다시 돌려도 같은 결과이고, 다른 입력이 필요하다는
것은 사람이 판단할 일이다.

## 9. 이 절차가 하지 않는 것

- 서버나 데몬을 내리지 않는다. 1단계는 확인만 한다.
- 보관본을 지우지 않는다.
- 보드를 remote 로 push 하지 않는다. 이 문서는 되살리는 쪽만 다룬다.
- 코드가 dolt CLI 나 SQL 로 복원을 수행하지 않는다. 이 문서의 명령은 사람이
  친다.
- 실보드에 시험하지 않는다.

## 10. 시험이 이 문서를 어떻게 고정하는가

`tests/test_beads_dolt_backup_restore.py` 의 (나)·(가) 시험이 이 절차의 2a·3·4
단계를 실제 bd·dolt 로 돌린다. 절차서의 명령과 시험의 명령이 어긋나면 시험이
빨강이 된다.

절차서 자체의 문면은 `tests/test_beads_restore_runbook.py` 가 읽는다 — 단계
여섯과 각 단계의 셋(멈출 자리·되돌림·누가)이 문서에 있는지, 이 문서가 복원
버튼이나 명령을 만들지 않는다고 적고 있는지 본다.
