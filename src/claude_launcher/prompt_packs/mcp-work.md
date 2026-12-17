---
title: MCP — work board와 interest pin
description: work_pin·work_unpin·work_pins 도구를 쓰는 지침. 세션이 어떤 beads 일감에 관심을 걸어야 하는지, pin이 사용자의 작업 대시보드(#/work)에 어떻게 나타나는지 설명한다.
---
## Work board와 interest pin (`work_*` 도구)

사용자의 작업 대시보드 `#/work`는 열린 최상위 beads 일감(에픽)을 행으로 두고
각 행의 진행 요소를 event로 모아 보여 준다. `work_*` 도구로 부를 때 먼저 이 팩을
읽는다: `rebrief(pack="mcp-work")` 또는 `prompt_pack(id="mcp-work")`으로 불러오고,
대화 압축 뒤 이 지침이 현재 문맥에 없으면 다시 읽는다.

### 언제 pin하는가

세션의 `sdef.issue`는 이 세션이 맡은 일감 하나를 가리킨다. 하는 일이 다른 일감의
진행에도 속할 때 — 기여하는 에픽, 관련 후속 일감, 지켜보는 일감 — 그 일감에
interest를 건다. 지금 하는 일이 어느 일감에도 속하지 않으면 걸지 않는다.

- `work_pin(issue="claunch-xxxx", note="한 줄 이유")`로 건다. 같은 일감에 다시
  부르면 이유(`note`)만 바뀐다.
- `work_unpin(issue="claunch-xxxx")`로 해제한다. 일이 끝나 그 일감과의 관계가
  사라지면 해제한다.
- `work_pins()`는 이 세션이 건 pin 목록을 돌려준다. `all: true`로 전체 세션의
  pin을 읽을 수 있다.
- 셸에서는 같은 일을 `claunch work pin <issue> --note "..."`, `claunch work unpin
  <issue>`, `claunch work pins`로 한다.

### pin이 하는 것과 하지 않는 것

pin은 약한 관계다. `assignee`를 바꾸지 않고, 일감에 parent-child 같은 의존
관계를 추가하지 않는다. 대시보드에서 그 일감의 행을 앞에 두고 `pinned`로
표시하며, pin 자체를 그 행의 event로 보여 준다. 한 세션은 최대 50개까지 걸 수
있다.

pin은 사용자가 무엇을 보고 있는지 알려 주는 표시다. 일감의 담당을 옮기거나
상태를 바꿀 목적으로 pin을 쓰지 않는다 — 그 일은 `claunch beads update`와
보드의 규칙이 맡는다.
