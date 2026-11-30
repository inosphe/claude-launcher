# app.js에서 모듈 떼어 내기

`web/static/app.js`는 classic script 하나에 최상위 함수 약 2,700개가 전역으로 있는
파일이다. 이 문서는 그 함수를 node가 `require`할 수 있는 파일로 옮기는 절차를 정한다.
도구는 `tools/split_app.cjs`, 불변식 시험은 `tests/test_split_app.py`다.
첫 조각은 `cflow2-graph-layout.js`(cflow v2 차트의 그래프 배치 계산)다.

## 모듈의 형태

- `web/static/<이름>.js`, classic script다. ES module, 번들러, `package.json`은 쓰지 않는다.
- 최상위에는 `function` 선언과 `const` 선언, 마지막 줄의 export만 둔다. 브라우저에서
  최상위 이름은 지금처럼 전역이므로 app.js와 페이지 파일의 호출 자리는 바뀌지 않는다.
- 마지막 줄은 `if (typeof module !== "undefined" && module.exports) module.exports = { ... };`
  이고, 목록은 그 파일의 최상위 함수 이름과 같다. 도구가 다시 쓴다.
- 첫 주석에 `Moved out of app.js by tools/split_app.cjs`가 있다. 시험은 이 표시로 모듈을 찾는다.
- 모듈은 app.js나 다른 페이지 스크립트의 최상위 이름을 읽지 않는다. 그래서 node에서
  `require`만으로 함수가 돈다.
- `index.html`은 모듈을 app.js보다, 그리고 그 이름을 쓰는 다른 스크립트보다 먼저 싣는다.
  지금은 본문 스크립트 블록의 맨 앞(`quietdom.js` 앞)이다.

## 다음 조각을 떼어 내는 절차

1. 후보를 고른다. 순수 함수 묶음이어야 한다. DOM, `localStorage`, 타이머, `api`, app.js의
   `let`/`var` 상태를 읽는 함수는 고르지 않는다. 묶음이 읽는 app.js 이름은 같이 옮긴다.
2. 옮긴다: `node tools/split_app.cjs move --to <이름>.js NAME ...`
   함수와 단일 `const`만 옮기고, 바로 위 주석 블록과 같은 줄 끝 주석이 함께 간다.
   `let`, `var`, class, 한 문장에 이름이 여럿인 선언은 거절한다(exit 3).
   이미 옮긴 이름은 건너뛰므로 다시 실행해도 결과가 같다.
3. 새 파일이면 `index.html`에 `<script src="static/<이름>.js"></script>`를 넣는다.
4. 검사한다: `node tools/split_app.cjs check --against <base>`
   `--against`는 app.js와 모듈들의 최상위 이름 다중집합이 base와 같은지, 옮긴 선언의
   텍스트가 base의 app.js 텍스트와 바이트 단위로 같은지를 본다. 시험이 도는 검사는
   `--against` 없는 쪽이다.
5. 영향받는 시험을 찾는다: `grep -lw <옮긴 이름> tests/web/* tests/*.py`.
   app.js 텍스트에서 함수를 잘라 쓰는 `_check.js`는 원본을 app.js와 모듈 텍스트를 이어
   붙인 문자열로 바꾼다(첫 조각의 `cflow2graph_check.js`, `cflow2view_check.js`).
   python 시험이 app.js에서 찾는 문자열이 옮긴 범위에 있는지도 확인한다.
6. 모듈 시험을 `tests/web/<이름>_check.js`로 쓰고 `tests/test_web_topology.py`의 `CHECKS`에
   등록한다. 모듈을 `require`하고, 내보낸 함수마다 입력과 출력을 직접 확인한다.
   B가 A의 출력을 받으면 A의 실제 출력을 B에 넣는 시험을 따로 둔다. UI를 거치지 않는다.

## 아직 떼어 내지 않는 것

- app.js의 변경 가능한 전역(`let`/`var`, 예: `state`, `currentName`, 캐시 맵)을 읽거나 쓰는
  함수. 모듈로 옮기면 그 상태도 옮겨야 하는데, app.js의 다른 함수가 같은 변수에 대입하면
  classic script 사이에서 대입 자리가 둘로 나뉜다. 상태의 소유자를 먼저 정해야 한다.
- DOM을 만지는 함수(`$`, `el`, `document`). node 시험에 stub DOM이 필요해지고, 지금의
  `_check.js`가 그 일을 이미 app.js 텍스트를 잘라서 한다.
- 부트 순서에 묶인 최상위 실행문(`if (...) addEventListener`, `boot()` 호출).
- 시험 참조가 많은 공용 헬퍼(`esc`, `fmtAge` 등). 옮기는 것은 가능하지만 수십 개의
  `_check.js`를 한 번에 고쳐야 하므로 별도 회차로 둔다.

## 남은 위험

- 모듈의 `const` 값이 `Set`·배열이면 내용은 여전히 바뀔 수 있다. 검사는 대입만 막는다.
- 자기 완결 검사는 정적 분석이다. `globalThis[name]`이나 `eval`로 읽는 이름은 보지 못한다.
- 파서는 node에 들어 있는 acorn(`--expose-internals`)이다. node가 그 경로를 바꾸면 도구가
  실패하고 시험이 빨갛게 된다.
