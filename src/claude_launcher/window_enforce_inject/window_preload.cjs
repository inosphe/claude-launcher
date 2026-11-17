'use strict';
// claunch: a test runner started in a managed session without a machine test
// window grant ends here, before it loads a test (claude_launcher/window_enforce.py).
//
// The daemon puts this file in every managed session's NODE_OPTIONS
// (`--require`), so it runs at the start of every node process the session
// starts. It does nothing unless all of these hold:
//   - CLAUNCH_SESSION is set and CLAUNCH_WINDOW_GRANT_ID is not;
//   - the process is not a node:test per-file child (NODE_TEST_CONTEXT): its
//     parent was checked already;
//   - the process starts a test runner: node --test (also through tsx), or the
//     CLI of playwright test, vitest, jest or mocha.
// 2026-11-17: a repository script ran node:test and Playwright suites in five
// workspaces at once outside the window, swapped the machine and froze the
// daemon. Any failure inside this file lets the process run.
(function () {
  let message = null;
  try {
    const env = process.env;
    if (!env.CLAUNCH_SESSION || env.CLAUNCH_WINDOW_GRANT_ID) return;
    if (env.NODE_TEST_CONTEXT) return;
    const runner = which(process.execArgv || [], process.argv || []);
    if (!runner) return;
    message =
      '\nclaunch: ' + runner + ' 실행을 거절했다 — 이 세션(' + env.CLAUNCH_SESSION + ')에 ' +
      '머신 시험 창(test window) 부여가 없다.\n' +
      '  다음 형태로 다시 실행한다: claunch window run --workers N -- <명령>\n' +
      '  부여된 폭은 $CLAUNCH_WINDOW_ADVISORY_N 이다. 러너의 병렬 옵션' +
      '(node --test-concurrency, --maxWorkers 등)에 그 값을 넘긴다.\n' +
      '  저장소의 시험 도구가 이 메시지를 냈다면 그 도구가 창을 잡지 않는 것이다 — ' +
      '도구 전체를 claunch window run 으로 감싼다.\n';
    record(env, runner);
  } catch (_) {
    return;
  }
  if (message) {
    try { process.stderr.write(message); } catch (_) { /* nothing to report to */ }
    process.exit(4);
  }

  function which(execArgv, argv) {
    if (execArgv.some((a) => a === '--test' || a.startsWith('--test='))) return 'node --test';
    const script = String(argv[1] || '').replace(/\\/g, '/');
    const sub = String(argv[2] || '');
    if (/(^|\/)playwright(-core)?\/cli\.js$|\/\.bin\/playwright$/.test(script) && sub === 'test') {
      return 'playwright test';
    }
    if (/\/vitest\/vitest\.mjs$|\/\.bin\/vitest$/.test(script)) {
      if (!/^(-v|--version|-h|--help|init|list)$/.test(sub)) return 'vitest';
    }
    if (/\/jest(-cli)?\/bin\/jest\.js$|\/\.bin\/jest$/.test(script)) {
      if (!/^(--version|--help|-h)$/.test(sub)) return 'jest';
    }
    if (/\/mocha\/bin\/(_?mocha)(\.js)?$|\/\.bin\/mocha$/.test(script)) {
      if (!/^(--version|--help|-h|-V)$/.test(sub)) return 'mocha';
    }
    return null;
  }

  function record(env, runner) {
    try {
      if (!env.CLAUNCH_SCRATCH) return;
      const path = require('path');
      const fs = require('fs');
      const file = path.join(path.dirname(env.CLAUNCH_SCRATCH), 'window-enforce-blocks.jsonl');
      fs.appendFileSync(file, JSON.stringify({
        at: new Date().toISOString(), runner, pid: process.pid, cwd: process.cwd(),
        argv: (process.argv || []).slice(0, 12),
      }) + '\n');
    } catch (_) { /* the block stands without its record */ }
  }
})();
