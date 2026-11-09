# 결정 타임라인 데모 (claunch-al7b9)

claunch 데몬 API에만 의존하는 별도 프로세스다. 모든 세션의 결정과 보고를 하나의 XY 캔버스에 그린다.
claunch 본체로 통합하는 일은 `claunch-al7b9.3`이다.

## 실행

```
PY=~/.local/share/claunch-nogil/tools/claude-launcher/bin/python   # aiohttp, claude_launcher 포함
cd demos/timeline
$PY run.py --port 8391 --relay relay-ysh --relay-name claunch-timeline-dev   # 사용자 결정(2026-11-10): relay.inosphe.work
```

- `run.py`는 `*.py`가 바뀌면 서버를 재시작한다. `static/*`가 바뀌면 페이지가 해시를 보고 스스로 새로고침한다.
- 로컬 주소: `http://127.0.0.1:8391/`. relay 주소: `https://<relay host>/t/claunch-timeline-dev/`.
- 비밀번호는 `TIMELINE_PASSWORD` 환경 변수이고, 기본값은 `1234`다(사용자 결정 D3).
- 원장과 쿠키 비밀 값은 `$CLAUNCH_SCRATCH/timeline-demo/`에 둔다.

## 구조 (CQRS)

| 부분 | 파일 | 역할 |
|---|---|---|
| 데몬 접근 | `daemon_client.py` | `~/.claude-launcher/daemon/{daemon.json,token}`을 읽는 loopback 클라이언트. 토큰은 서버 프로세스 밖으로 내보내지 않는다 |
| Query 쓰기 | `collect.py` | 데몬 API를 폴링해 사건 원장에 정규화해 쓴다. 출처와 사건 키의 표는 모듈 docstring에 있다 |
| 읽기 모델 | `ledger.py` | SQLite `events` / `sessions` / `issues` / `refs` / `commands` |
| 투영 | `projection.py` | 레인 트리(L1 parent-child), 밴드(L2 카테고리), 오버레이(project·mesh), 분화·합류 연결선 |
| Command | `commands.py` | 허용 목록 `gate.answer`, `qa.answer`, `ask.answer`, `thread.reply`, `session.input`. 원장에서 대상이 열린 결정인지와 선택지를 검사한 뒤 데몬 경로를 서버가 직접 만든다 |
| 서버 | `server.py` | 비밀번호 쿠키 인증, relay 백엔드 등록(`RelayUplink` 재사용), 상대 경로 정적 서빙 |
| 화면 | `static/` | 빌드 단계 없는 JS와 SVG |

## 확정된 규칙

- **D1 메인 타임라인**
  - 결정의 x 위치는 발생 시각이다. 앞 점과 14px보다 가까우면 오른쪽으로 민다(선형 탐사).
  - 기호: ◇ 대기, ● 사용자가 처리, ○ 사용자 아닌 주체가 닫음.
  - 11건 이상 몰린 구간은 묶음 하나로 그린다. 구간 시작 전부터 대기 중인 결정은 왼쪽의 별도 블록에 모은다.
  - 커서는 가장 오래된 대기 결정에 둔다.
- **D2 토픽 축**: 레인은 beads 이슈다. 이슈가 없는 세션은 세션 레인이 된다. 밴드는 카테고리이고, RAG 유사도는 아직 구현하지 않았다. project는 배경 띠, mesh는 경계선으로 그린다.
- **결정 등급**: 0 긴급·마감 임박(`fatal`·`urgent`·`expiring`), 1 기본(`blocking`), 2 미뤄도 됨(`deferrable`). 메인 줄 표시 한도는 등급 다음 오래된 순으로 채운다.
  - thread 보고(사용자 지정 2026-11-10): thread에서 사용자 글 사이의 에이전트 글 중 마지막 하나가 2등급 결정이다. 사용자가 그 뒤에 thread에 쓰면 닫히고, thread가 닫히면 다른 주체가 닫은 것으로 본다. 「읽음 처리」(`thread.ack`)는 데몬에 보내지 않고 이 원장에만 기록한다.
  - ←/→는 모든 대기 결정을, Shift+←/→는 0·1등급만 순회한다.
- **D3 범위**: kill·spawn·restart·plan·wrapup은 표시만 하고 대시보드로 링크한다(`claunch-al7b9.2`).

## 미룬 일

| 이슈 | 내용 |
|---|---|
| `claunch-al7b9.1` | 폴링을 이벤트 구독으로 바꾸기 |
| `claunch-al7b9.2` | 되돌리기 어려운 승인을 타임라인에서 처리하기 |
| `claunch-al7b9.3` | 본체 통합 |
| `claunch-al7b9.4` | 범위가 제한된 토큰 |
