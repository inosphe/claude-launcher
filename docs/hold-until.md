# HOLD-UNTIL: 착지 순서 보류 (claunch-wq4z6)

선행 이슈가 착지해야 풀리는 보류는 산문 `HOLD:` 대신 마커로 쓴다.

```
HOLD-UNTIL: <선행 이슈> merged @ <tip> — <이유>
```

`<tip>`은 보류된 브랜치의 tip이다. 마커는 코멘트 첫머리에서만 읽는다.
`HOLD-UNTIL:`은 `HOLD:`로 시작하지 않으므로 `startswith("HOLD:")`로 읽는 코드는
그대로 동작하고, 두 마커를 같이 다뤄야 하는 자리는 `src/claude_launcher/hold_until.py`를 부른다.

## 해제

- 해제 줄은 기존 `CLEARED: hold @ <tip> — <해소된 것>`이고, 같은 tip이어야 하며 마커보다 뒤여야 한다.
- 쓸 수 있는 주체는 마커를 쓴 세션과, `HOLD-UNTIL`에 한해 데몬(`author` 필드 `claunch-daemon`)이다.
  본문 꼬리의 `(daemon)` 글자는 근거가 아니다.
- 일반 `HOLD:`는 데몬이 해제하지 않는다.

## 데몬 시계

`daemon/hold_until_clock.py`가 60초마다(`daemon.hold_until_interval`, 끄기: `daemon.hold_until_clock: false`)
데몬이 보는 모든 보드를 읽는다.

| 상태 | 동작 |
|---|---|
| 선행 이슈가 `merged <hash>`로 닫힘 | `CLEARED: hold @ <tip> — <선행> merged <hash> (daemon)`를 한 번 쓰고 알림 |
| 선행 이슈가 병합 없이 닫힘 | `PREREQ CLOSED UNMERGED @ <tip>` 코멘트와 알림만. 해제하지 않음 |
| 선행 이슈가 열려 있음 | 쓰지 않음. 웹 목록에 「대기」로 표시 |

알림 대상은 마커를 쓴 세션(살아 있을 때), 아니면 상위 세션, 아니면 사용자 스레드의 알림 카드다.
담당자 세션을 깨우거나 새 회차를 시작하지 않는다.
알린 해제는 `<데몬 디렉터리>/hold-until-notified.jsonl`에 기록한다. 재시작 뒤에도 알림은 두 번 가지 않고,
코멘트는 쓰였는데 알림이 빠진 해제는 알림만 다시 보낸다.
재시작 직후 코멘트 읽기는 한 번에 40건, 동시 4건으로 제한되고 이벤트 루프를 막지 않는다.
읽은 이슈의 비교 키(`updated_at`, 코멘트 수)와 찾은 보류는 `<데몬 디렉터리>/hold-until-scan.json`에 주기당 최대 한 번,
임시 파일을 교체하는 방식으로 저장하고 기동 시 읽는다. 재시작 뒤에는 키가 저장값과 다른 이슈만 다시 읽는다.
파일이 없거나 깨졌거나 `version`이 다르면 처음부터 읽는다. 해제는 저장값으로 판정하지 않고 매 주기 이슈 목록과
쓰기 직전의 코멘트 재조회로 판정한다. 알림이 아직 나가지 않은 데몬 표식이 있는 이슈는 파일에 싣지 않아 재시작 뒤 다시 읽는다.

## 게이트

`gates/settle_ready.py`는 해제되지 않은 `HOLD-UNTIL`을 `HOLD:`와 같은 제동으로 읽는다.
워크플로 착지 확인 4(`improv-worker`, `improv-worker-v2`)도 같다.

## 웹

Beads 화면의 「보류된 착지」 탭(`#/beads/held`, `GET /api/beads/held-landings`)이 해제되지 않은 보류를 보여 준다.
상태는 대기, 해제 가능, 미병합, 선행 이슈 없음, 일반 `HOLD:`, 알림 미전송이다.

## 한계

- 코멘트 `author`는 `--actor`로 지정할 수 있다. 그 필드를 위조한 줄은 데몬의 해제로 읽힌다.
- 알림 전송이 실패한 채 데몬이 기록 전에 죽으면 알림 한 건이 사라진다. 코멘트는 남는다.
- 선행 이슈가 다른 보드에 있는 경우는 다루지 않는다.
