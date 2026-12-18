---
title: MCP — 원격 터미널 (terminal_* 도구)
description: 데몬에 등록된 원격 PC에서 사용자 승인을 받아 단발 명령을 실행하는 지침. 요청, 승인 대기, 실행, 긴 명령의 출력 이어 읽기, 풀 대여 중인 PC에서의 주의 사항을 설명한다.
---
## 원격 터미널 (`terminal_*` 도구)

데몬에 등록된 원격 PC(Windows, Linux·WSL, macOS)에서 명령을 실행한다. 프로토콜의
정본은 `docs/remote-terminal.md`다.

### 권한
- `terminal_list`로 터미널 이름, OS, online 여부를 본다.
- `terminal_request terminal=<이름> reason=<무엇을 왜 실행하는가>`로 사용자에게
  묻는다. 사용자는 대시보드의 Terminals 페이지(`#/terminals`), 알림 카드, 세션 패널의
  터미널 줄 가운데 한 곳에서 1시간 / 세션 종료까지 / 무기한 가운데 하나로 승인하거나
  거절한다.
- 답은 이 터미널에 `[claunch terminal]` 블록으로 온다. 기다리는 동안 다시 요청하거나
  폴링하지 않는다(같은 요청이 돌아온다). 거절이면 같은 일로 다시 묻지 않는다.
- 승인은 사용자가 대시보드에서만 한다. 데몬은 웹 로그인 쿠키가 없는 승인·거절·회수
  요청을 403 `dashboard_only`로 거절하므로, 셸의 `claunch terminal grant` 등은 아무
  요청도 보내지 않는다. 세션은 승인을 시도하지 않고 사용자에게 대시보드에서
  눌러 달라고 알린다.
- grant는 세션 이름에 묶인다. 「세션 종료까지」 grant는 세션이 끝날 때 함께 끝나고,
  「무기한」 grant는 남는다.

### 실행
- `terminal_exec terminal=<이름> command=<명령>`은 명령 하나를 실행한다. stdin이
  비어 있으므로 비밀번호 입력, 편집기, 페이저는 쓸 수 없다(`git --no-pager`,
  `-y` 같은 비대화형 옵션을 쓴다).
- 기본 셸은 Windows가 PowerShell, 그 밖은 bash다. `shell`로 `cmd`·`sh` 등을 고른다.
  명령 문법은 고른 셸의 것이다(PowerShell에서 환경 변수는 `$env:NAME = "v"`).
- 기본 cwd는 원격 사용자의 홈이다. 저장소에서 실행하려면 `cwd`를 준다.
- `wait`초(기본 30, 최대 120) 안에 끝나면 종료 코드와 출력이 온다. 끝나지 않으면
  `job_id`와 그때까지의 출력이 온다. `terminal_output job_id=<id> offset=<next_offset>
  wait=60`으로 이어 읽고, 필요 없으면 `terminal_cancel`로 중단한다.
- `timeout`(기본 600초)을 넘으면 원격 PC가 프로세스 트리를 종료한다.

### 출력
- 출력은 원격 PC와 데몬에서 두 번 비밀값을 가린다(`Authorization` 값, `Bearer`
  토큰, URL의 사용자 정보, GitHub 토큰 형식, 이름이 token·secret·password인 값).
  모든 비밀값을 잡지는 못하므로 토큰을 일부러 출력하는 명령은 실행하지 않는다.
- 명령·세션·종료 코드·시각과 출력 앞부분은 데몬의 감사 기록에 남는다.

### 풀 대여 중인 PC
- 응답의 `pool_lease_active: true`(화면 표시 「pool lease in progress」)는 그 PC의
  풀 워커가 테스트 대여를 실행 중이라는 뜻이다. 명령이 측정 중인 테스트와 CPU·디스크를 나눠 쓰므로 무거운 명령은
  피한다.
- `in_lease_slot: true`는 cwd가 풀 워커의 슬롯 디렉터리 안이라는 뜻이다. 실행은
  되지만 그 디렉터리에는 쓰지 않는다.
