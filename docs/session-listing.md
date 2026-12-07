# 세션 목록 읽기 — `GET /api/sessions`와 `claunch sessions`

claunch-pxir7.2가 정한 목록 조회의 필터 순서, 페이지, 부모 표시를 적는다.
정본은 `src/claude_launcher/daemon/session_listing.py`의 모듈 문서이고, 이 문서는
호출하는 쪽이 알아야 하는 규칙만 옮긴다.

## 쿼리 인자

| 인자 | 의미 |
|---|---|
| `state` | `all`, `current`(기본, 보관되지 않은 전부), `ended`(종료·비보관), `active`, `killed`, `paused`, `hold`, `delayed`, `failed`, `archived` |
| `project`, `kind` | 기존과 같다 |
| `mesh` | 그 메시의 구성원만 |
| `q` | 이름에 이 문자열이 든 세션만(대소문자 무시) |
| `parent` | 그 세션이 띄운 세션만 |
| `cwd` | 그 디렉터리에서 일하는 세션만(아래 「`?cwd=`의 한계」) |
| `limit` | 페이지 크기. 없으면 전부를 매니저 순서로 돌려준다. `0`이면 행 없이 `total`·`counts`만 |
| `cursor` | 앞 페이지의 `next_cursor`. `limit` 없이 주면 400 |
| `fields` | 이름 붙은 프리셋만(아래 「필드 프리셋」). 모르는 이름은 400 |

데몬 자체의 기본값은 「제한 없음」이다. 행 50개 제한은 `claunch sessions`의
기본값이다(`--limit`, `--all`, `--cursor`). 웹 레일(`view=rail`)의 live 폴은
제한을 두지 않는다. 종료된 행만 `state=ended` 페이지로 읽는다(아래 절).

## `view=rail`과 ended 페이지

`view=rail`의 기본 `state=current`는 종료된 행을 빼고 답한다(claunch-9d4ll).
레일은 그 행들을 `state=ended`로 따로 읽어 `limit`+`cursor` 페이지로 이어 붙인다.
이 제외는 `view=rail`에만 적용된다: `state`를 명시한 읽기(`all`,
`killed`·`paused`·`hold`·`delayed`·`failed`, `ended`)와 `view` 없는 목록은
종전과 같은 집합을 답한다. `counts`는 종전과 같이 상태 필터를 뺀 집합을 세므로
레일 기본 응답에도 `counts.killed` 등 종료 수가 남는다. `total`은 상태 필터를
적용한 집합의 크기라 레일 기본 응답에서는 실행 중 행 수다.

`view=rail&state=ended` 페이지의 저장된 답은 최대 30초까지 다시 쓴다
(`shared_reads.Window`, claunch-8atql). 다른 키의 상한은 4초다. 세대 번호가
올라가면 30초 안이라도 다시 만든다. 세대 번호는 쓰기 요청이 들어오거나 세션의
상태 구간이 바뀔 때 올라간다(데몬 안의 상태 변화 포함, claunch-2zzjl). 그래서
종료 행은 늦게 표시되지 않는다. 종료 행의 커밋 칩은 이 응답에 들어 있지 않고
`/rail-commits`가 따로 읽으므로, 이 30초 창의 영향을 받지 않는다.

실행 중인 행의 작업 위치 추정은 저장소 상태 서명(HEAD·packed-refs·worktrees·
refs 디렉터리의 수정 시각)을 쓴다. 저장소의 `git worktree list`·`for-each-ref`
결과는 서명이 같은 동안 다시 읽지 않고, 최대 60초까지 쓴다
(`work_checkout.CHECKOUTS_TTL`).

## 필드 프리셋

`fields=`는 행을 프리셋의 키로만 답한다. 행의 선택(필터·페이지)은 바꾸지 않는다.
키 목록의 정본은 `session_listing.FIELD_PRESETS`다(claunch-pxir7.4).

| 프리셋 | 읽는 쪽 |
|---|---|
| `worktree` | `claunch worktree`(`cli_worktree._sessions`) |
| `occupancy` | cflow 점유 판정(`cflow/checkout.py`의 `inspect`·`occupant`), `claunch workspace check`의 occupancy 축 |
| `timeline` | 읽는 쪽 없음. 타임라인 수집기(`timeline/collect.py`)가 쓰던 프리셋이고, 그 기능은 claunch-29dda에서 제거됐다. 프리셋 정리는 후속 이슈다 |
| `picker` | 스폰 위저드의 세션 목록. 부모 한 세션의 전체 정의는 `GET /api/sessions/{name}`으로 읽는다 |

`work_cwd`·`work_cwd_error`·`branch`는 `info()`에 없는 키라 라우트가 전체 행과 같은
방식으로 계산한다. 실행 중인 세션의 `work_cwd`는 전체 행과 같은 값이다. 종료된
세션은 목록이 보관한 값을 쓰고, 보관된 값이 없으면 브랜치 추론 없이 기록된 위치만
읽는다(아래 「`?cwd=`의 한계」와 같다). 점유 판정이 세는 다른 세션은 실행 중인
세션뿐이다. `inspect`가 자기 세션의 위치를 읽을 때는 종료 여부를 보지 않으므로,
종료된 세션의 이름으로 `inspect`를 부르면 이 차이가 답에 들어갈 수 있다.

점유 판정과 워크트리 정리는 `fields=`만 쓰지 않고 `state`를 명시하며, `?cwd=`로는
좁히지 않는다. `state`를 비우면 기본값(`current`)에 기대는 것이 되므로, 목록의 기본값이
다시 움직여도 읽는 쪽의 뜻이 따라 움직이지 않게 이름을 적는다(claunch-0ephi.9).

명시하는 값은 그 판정이 읽어야 하는 집합이 정한다. 좁힌 집합이 그 판정의 답을 바꿀 수
있으면 좁히지 않는다.

- 점유 판정(`cflow/checkout.py`의 `inspect`·`occupant`, `claunch workspace check`의
  occupancy 축)은 `state=current`를 읽는다. 보관된 기록은 `work_cwd`도 살아 있는
  프로세스도 갖지 않아 점유자가 될 수 없고, 보관되지 않은 종료 기록은 자기 자리를
  그대로 가져 점유자로 남는다 — `state=active`였다면 그 종료 기록이 빠진다.
- 워크트리 정리(`cli_worktree`)는 `state=all`을 읽는다. 보관된 기록의 체크아웃도 디스크에
  남아 있을 수 있다.

## 계산 순서

1. `state`·`project`·`kind`·`mesh`·`q`로 집합 S를 만든다.
2. S를 기준으로 부모 표시를 정한다. 부모가 S에 없으면 `parent_not_listed`(부모
   이름)와 `parent_state`(`removed`, `archived`, `exited`, `other-project`,
   `filtered`)를 싣는다.
3. `cwd`·`parent`로 S를 C로 좁힌다. 이 두 필터는 부모 표시를 바꾸지 않는다.
4. `limit`이 있으면 C를 정렬해 커서 뒤에서 자른다. 정렬 키는 실행 중 먼저,
   `last_output_at`(없으면 `created_at`) 내림차순, 이름 오름차순이다.
5. 부모가 S에 있지만 이 응답에 없으면 `parent_off_page: true`를 싣는다. 다른
   페이지에 있거나 다른 디렉터리에 있는 경우다. `?parent=P`로 읽은 P의 자식에는
   싣지 않는다.

## `total`과 `counts`의 기준

- `total`: C의 크기. 상태 필터가 포함된다.
- `counts`: 상태 필터를 뺀 나머지 필터를 모두 적용한 집합의 분류별 수와
  `current`(보관 제외 합). 그래서 `state=current`로 읽은 응답의
  `counts.archived`는 그 읽기가 빼 놓은 보관 세션 수이고,
  `total + counts.archived`는 상태 필터 없이 읽은 크기와 같다.

두 값은 기준이 다르다. 하나를 다른 하나로 계산하지 않는다.

## `?project=`와 `?cwd=`의 역할

- `?project=`는 범위(S)를 정한다. 다른 프로젝트의 부모는 범위 밖이므로
  `parent_state: other-project`가 붙는다.
- `?project=`는 **반복할 수 있다**(`?view=rail&project=claunch&project=default`).
  그러면 범위는 그 프로젝트들의 합집합이고, 응답은 한 번의 조립으로 나온다
  (claunch-k5m1o). 값 안의 쉼표는 구분자가 아니라 프로젝트 이름의 일부다.
  소비자(gds6 세션 패널)는 한 화면을 두 프로젝트에서 그릴 때 두 번이 아니라
  한 번 부른다.
- `?cwd=`는 범위를 정한 뒤 표시를 좁힌다. 다른 디렉터리의 부모는 범위 안에 있으므로
  `parent_not_listed`는 비고 `parent_off_page: true`가 붙는다.

## `?cwd=`의 한계

`?cwd=`는 표시용 필터다. **워크트리를 지워도 되는지 판단하는 근거로 쓰지 않는다.**

- 실행 중인 세션은 `work_checkout.of`로 실제 작업 위치를 읽는다.
- 종료된 세션은 목록이 보관한 `work_cwd`를 쓰고, 없으면 기록된 위치만 읽는다(git
  호출 없음). 브랜치 추론으로만 찾아지는 이동은 빠질 수 있다. 측정 시점의 실측에서
  이렇게 빠진 행은 7건이었다(이슈 claunch-pxir7.2 BASELINE 코멘트).
- 보관된 세션은 `cwd`만 본다.

## 페이지의 한계

페이지는 최근 활동 순으로 자르므로, 넘기는 동안 출력한 세션은 앞 페이지로 옮겨가
두 번 보이거나 한 번도 보이지 않을 수 있다. 전부를 한 번에 봐야 하면 `limit` 없이
읽거나 `claunch sessions --all`을 쓴다.

## `claunch sessions`의 표시

| 표시 | 뜻 |
|---|---|
| `(orphan of X)` | 부모 기록이 없다(`orphan_of` 또는 `removed`) |
| `(orphan of X: archived)` 등 | 부모가 상태·프로젝트 범위 밖에 있다 |
| `(parent X filtered out)` | `--mesh`·`--search`만이 부모를 뺐다 |
| `(parent X not in this listing)` | 부모가 범위 안에 있으나 이 페이지에 없다 |

꼬리 줄은 이 페이지가 아니라 범위 전체를 센다: 잠든 세션 수, 재기동 대기 수,
「N archived session(s) not shown」, 다음 페이지 명령.
