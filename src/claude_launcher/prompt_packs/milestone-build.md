---
title: milestone 워커의 빌드 — 고정 체크아웃의 증분 빌드
description: milestone-scope-v2 의 build 단계가 절로 인라인하는 문구. 워커의 고정 체크아웃은 앞 범위의 빌드 산출물을 남기므로 빌드는 증분 빌드이고, 실패하면 저장소가 정한 정리 빌드를 한 번 돌린다. 저장소별 단계(엔진 전용 정리 빌드, 생성 파일 갱신)는 워크스페이스의 같은 이름 팩이 같은 절 id 로 바꾼다.
---
## milestone 워커의 빌드

**읽는 자리**: `milestone-scope-v2` 의 `build` 단계가 아래 절을
`${pack:milestone-build#incremental-build}` 로 인라인한다(`docs/cflow-v2.md` 2.5.1).

**저장소별 판**: 워커 세션의 cwd 에 `.claunch/prompts/milestone-build.md` 가 있으면
이 파일 대신 그 파일을 읽는다(`layers.pack_dirs`). 그 파일은 이 파일 전체를 대신하므로
`incremental-build` 절을 같은 id 로 선언해야 한다. 절이 없으면 워크플로가 컴파일되지
않아 런이 시작되지 않는다. 런은 시작할 때의 문구를 쓴다.

### 고정 체크아웃의 빌드는 증분 빌드다 {#incremental-build}

작업 디렉터리는 이 워커의 고정 체크아웃이고, 앞 범위의 빌드 산출물(gitignore 대상)이
남아 있다. 그래서 빌드는 바뀐 파일만 다시 하는 증분 빌드다. 증분 빌드가 실패하면
저장소가 정한 정리 빌드를 한 번 돌린다. 그래도 실패하면 정리 빌드의 결과가 아니라
처음의 실패를 보고한다. 정리 빌드를 두 번 이상 돌리지 않는다.
