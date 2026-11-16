# 실데이터 적용 표준 절차 — `claunch data-apply`

claunch-owigz. 원칙은 gds6-dw04 P-7(실데이터는 읽기 전용이 기본이고, 쓰기는 사본
측정·백업·단계별 대조·불일치 시 정지로 하며 사용자 승인 1회를 받는다)이고, 원형은
gds6-szil.24.14.4(2026-11-15 원장 적용)에서 손으로 짠 절차다.

엔진은 `src/claude_launcher/apply_run.py`, 명령은 `src/claude_launcher/cli_data_apply.py`다.
`claunch apply`는 플러그인 프로필 수렴 명령이 이미 쓰고 있어서 이름이 `data-apply`다.

## 적용 정의 파일

```yaml
apply: 1
title: 규칙 원장 적용            # 카드와 결과 코멘트의 제목
db: data/workspaces/x/issue.db   # 대상 sqlite. 상대 경로는 정의 파일 기준
issue: gds6-szil.24.14.4         # 결과 코멘트를 남길 이슈(선택, run --issue 로 덮음)
compare: counts                  # counts(기본) | content | checks
steps:
  - id: tables
    title: 원장 표 3개 만들기
    sql: |
      CREATE TABLE rule_ledger(...);
    checks:
      ledger_rows: SELECT count(*) FROM rule_ledger
  - id: sync
    title: 원장 동기화
    run: ["node", "sync.mjs", "--db", "{db}"]   # 문자열이면 shlex 로 나눈다
    timeout: 600                                 # 초, 기본 600
    checks:
      written: SELECT count(*) FROM rule_ledger_events
```

- 단계는 `sql`(sqlite `executescript`)과 `run`(명령) 가운데 하나다. `run`의 `{db}`는
  대상 경로로 바뀌고, 같은 값이 환경변수 `APPLY_DB`로도 들어간다. 측정 때는 사본
  경로가, 실제 실행 때는 대상 경로가 들어간다. 명령의 작업 디렉터리는 정의 파일이
  있는 디렉터리다.
- 단계마다 대조하는 값:
  - `checks`: 이름별 SELECT 결과(모든 행). 모든 모드에서 대조한다.
  - `counts`: 모든 표의 행 수를 함께 대조한다.
  - `content`: 행 수와 표마다의 내용 해시(모든 행을 정렬해 sha256)를 함께 대조한다.
    시각이나 무작위 id를 쓰는 단계는 이 모드에서 사본과 같은 값이 나오지 않는다.
  - `checks`: `checks`만 대조한다. 이 모드에서는 단계마다 `checks`가 있어야 한다.

## 절차

1. **사본 측정** — `claunch data-apply measure apply.yaml`
   대상을 읽기 전용으로 열어 sqlite backup API로 사본을 뜨고(`$CLAUNCH_SCRATCH` 아래),
   사본에서 단계를 차례로 돌려 단계별 기대값과 쓰는 줄 수를 기록한다
   (`apply.measure.json`, 정의 파일 옆). 측정 전후 대상 파일의 sha256이 다르면
   측정은 실패한다 — 단계가 `{db}` 대신 실제 경로에 썼거나 다른 프로세스가 쓰고
   있다는 뜻이다.
   쓰는 줄 수는 단계 전후 사본에서 「뒤에만 있는 행 + 앞에만 있는 행」이다.
   행은 다중집합으로 비교한다 — 표마다 같은 행끼리 묶어 전후 개수 차이의 절댓값을
   더한다. 그래서 기본 키가 없는 표에 기존 행과 똑같은 행을 넣어도 1줄로 센다
   (집합 차이 `EXCEPT`는 이 경우를 0줄로 셌다, claunch-muovd). 수정된 행은 이전·이후
   두 줄로 센다. 계수에 쓰는 내부 열 이름은 표의 열 이름(대소문자 무시)과 겹치지
   않게 고른다 — 표에 `apply_run_sign` 열이 있어도 그 값을 더하지 않는다(claunch-wvu7a).
2. **카드 1장** — `claunch data-apply propose apply.yaml`
   이 세션 CLI 패널에 셸 제안 하나를 올린다. 제안 문구가 카드다: 대상, 쓰는 줄 수,
   백업 경로. 카드의 명령에는 `--backup <백업 경로>`와 `--measurement-sha256 <측정
   파일 해시>`가 들어간다 — 사용자가 수락한 것이 곧 run이 대조하는 값이다. 수락하면 적용(제안된 `claunch data-apply run ...`이 사용자 셸에서
   실행된다), 거절하면 보류다. 제안 기록은 `apply.proposal.json`. 백업 경로 기본값은
   `<db>.pre-apply-<UTC>.bak`(대상 옆)이고 `--backup`으로 바꾼다.
3. **실제 실행** — 카드 수락이 친다. 순서:
   1. 카드가 `accepted` 상태인지, 수락된 명령이 제안 기록과 같은지 데몬에 확인한다.
      수락된 명령의 `--backup`이 제안 기록의 백업 경로와, `--measurement-sha256`이
      제안 기록과 지금 측정 파일의 sha256과 같은지 본다. 이어서 run이 받은 인자
      (정의 파일, `--measurement`, `--measurement-sha256`, `--backup`, `--proposal`)가
      수락된 카드 문구를 `shlex.split`한 값과 같은지 본다 — 제안 기록과 run 인자를
      함께 고쳐도 수락된 문구와는 맞지 않는다(claunch-wvu7a). 하나라도 다르면 쓰지
      않고 멈춘다 — 수락 뒤에 제안 기록이나 측정 파일이 바뀐 것이다.
      확인을 통과하면 대상을 검사하기 **전에** 카드를 소진한다: 제안 기록 옆에
      `<제안 기록>.used` 표지를 배타 생성(`O_EXCL`)하고 제안 기록에 `used_at`을
      적는다. 카드 1장은 run 시도 1회다 — 아래 2·3에서 거절돼 아무것도 쓰지
      않았어도 그 카드는 다시 쓸 수 없고, 다시 measure·propose 한다(drift 뒤에는
      어차피 재측정이 필요하다, claunch-muovd 사용자 결정). 표지를 배타 생성하므로
      두 셸이 같은 카드를 동시에 시작해도 하나만 지나간다.
   2. 대상 `PRAGMA integrity_check`가 ok인지 본다.
   3. 대상의 지금 상태(모든 표의 행 수와 내용 해시)가 측정 시점과 같은지 본다.
      다르면 아무것도 쓰지 않고 멈춘다 — 다시 측정한다.
   4. sqlite backup API로 백업을 뜨고 백업의 integrity_check가 ok인지 본다.
   5. 단계마다 실행하고 관측값을 사본의 기대값과 대조한다. 다르거나 단계가 실패하면
      멈추고 백업을 대상으로 되돌린다(backup API). 복원 뒤 integrity_check와 측정 전
      상태 일치 여부를 기록한다.
   6. 모든 단계가 PASS면 적용 뒤 integrity_check를 보고, ok가 아니면 역시 복원한다.
   7. 결과(`apply.result.json`)를 이슈 코멘트로 남긴다. 첫 줄은
      `APPLY RESULT: PASS` 또는 `APPLY RESULT: STOPPED (복원함)`이고 단계별
      PASS/FAIL/ERROR, 차이 값, 복원 여부가 들어간다.

## 실행자

실행자 표기는 승인한 사람이다. 카드로 실행하면 데몬이 기록한 수락자
(`decided_by`)와 카드 id·수락 시각이 실행자다(`user (카드 sh-… 수락 …)`). 사람이
자기 터미널에서 직접 돌릴 때는 `--approved-by <이름>`을 준다. 관리 세션 안
(`CLAUNCH_SESSION`이 있는 셸)에서는 `--approved-by`를 받지 않는다 — 에이전트가
자기 쓰기를 스스로 승인하지 않는다.

## 종료 코드

`0` 완료(run은 모든 단계 PASS), `1` 거절이거나 run이 멈추고 복원함, `2` 데몬에
물을 수 없음.
