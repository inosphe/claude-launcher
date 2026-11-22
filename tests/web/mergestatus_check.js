/* The PR page's 「머지 상태」 tab (merge-status.js, claunch-izik1): the model it
   builds from /api/merge-status, the words it shows for a phase and a
   preview, the request it sends (through the page's api(), never its own
   fetch), and the tab bar pr-page.js draws around it. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const staticDir = path.join(__dirname, '../../src/claude_launcher/web/static');
const msSrc = fs.readFileSync(path.join(staticDir, 'merge-status.js'), 'utf8');
const prSrc = fs.readFileSync(path.join(staticDir, 'pr-page.js'), 'utf8');

// -- wired into the app ----------------------------------------------------
const html = fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8');
const msAt = html.indexOf('static/merge-status.js');
const prAt = html.indexOf('static/pr-page.js');
const appAt = html.indexOf('static/app.js');
assert.ok(msAt > 0, 'merge-status.js is loaded');
assert.ok(msAt < appAt && prAt < appAt, 'both load before app.js, which hands them api()');
const app = fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8');
assert.ok(app.includes('globalThis.MergeStatus.create({ api })'), 'app.js hands the request layer over');

// -- a tiny DOM: enough for render() to build a tree we can read back ------
function makeDocument() {
  function node(tag) {
    return {
      tag, className: '', children: [], dataset: {}, listeners: {}, href: '', type: '',
      _text: '',
      set textContent(v) { this._text = String(v); this.children = []; },
      get textContent() { return this._text + this.children.map((c) => c.textContent).join(''); },
      appendChild(c) { this.children.push(c); return c; },
      addEventListener(ev, fn) { this.listeners[ev] = fn; },
      get classList() { const self = this; return { add(c) { self.className += ` ${c}`; } }; },
    };
  }
  const view = node('div');
  return { view, document: { getElementById: (id) => (id === 'pr-view' ? view : null), createElement: node } };
}

function find(root, pred, out = []) {
  if (pred(root)) out.push(root);
  for (const c of root.children || []) find(c, pred, out);
  return out;
}

function boot(answer) {
  const { view, document } = makeDocument();
  const direct = [];
  const calls = [];
  const store = {};
  const ctx = vm.createContext({
    Date, JSON, console: { warn() {}, log() {}, error() {} },
    setInterval: () => 0, clearInterval: () => {},
    document,
    localStorage: { getItem: (k) => store[k] || null, setItem: (k, v) => { store[k] = v; } },
    fetch: (u) => { direct.push(String(u)); return Promise.reject(new Error('raw fetch')); },
  });
  ctx.globalThis = ctx;
  vm.runInContext(msSrc, ctx);
  vm.runInContext(prSrc, ctx);
  const api = (p, opts) => {
    calls.push(String(p));
    const body = answer(String(p));
    return Promise.resolve({ ok: true, status: 200, json: async () => body });
  };
  ctx.MergeStatus.create({ api });
  ctx.PrPage.create({ api });
  return { ctx, view, calls, direct, store };
}

const tick = () => new Promise((resolve) => setTimeout(resolve, 10));

const PAYLOAD = {
  sessions: [
    {
      session: 's29', roles: ['leader'], state: 'live', project: 'claunch',
      repo: '/r/.git',
      runs: [{
        scope: 's29@main', workflow: 'improv-leader-v2', status: 'running', round: 7,
        phase: 'repairing', current: ['handle-regression'], windows: [],
        landing: [
          { issue: 'done-1', status: 'landed', branch: 'b0', tip: 'f'.repeat(40) },
          { issue: 'fix-1', status: 'requested', branch: 's1-fix', tip: 'a'.repeat(40), since: 2,
            requested_by: 's1', preview: { sha: 'c'.repeat(40), on_tip: true, fresh: true } },
          { issue: 'old-1', status: 'deferred', branch: 's2-old', tip: 'b'.repeat(40), since: 1,
            preview: { sha: 'd'.repeat(40), on_tip: true, fresh: false } },
          { issue: 'new-1', status: 'requested', branch: 's3-new', tip: 'e'.repeat(40), since: 1,
            preview: null },
        ],
      }],
    },
    { session: 'm1', roles: ['worker', 'merger'], state: 'held', project: 'claunch', repo: '/r/.git',
      runs: [] },
  ],
  repos: [{
    common: '/r/.git', sessions: ['s29', 'm1'], master: '9'.repeat(40), previews: 3,
    sweep: {
      counts: { passed: 10, failed: 1, queued: 2 },
      active: [{ id: 'j2', sha: '2'.repeat(40), issue: 'x', status: 'queued', created: 5 }],
      active_total: 2,
      failed: [
        { id: 'j1', sha: '1'.repeat(40), issue: 'bad-1', status: 'failed', created: 4,
          fix: { id: 'bad-1.1', title: '스윕 실패 수정: j1 tests/test_x.py', status: 'in_progress', assignee: 's29-fix' } },
        { id: 'j0', sha: '0'.repeat(40), issue: 'bad-0', status: 'failed', created: 3, fix: null },
        { id: 'jq', sha: '3'.repeat(40), issue: 'bad-q', status: 'stuck', created: 2, fix: null, fix_unknown: true },
      ],
    },
  }],
};

(async () => {
  // -- the model ------------------------------------------------------------
  {
    const { ctx } = boot(() => PAYLOAD);
    const M = ctx.MergeStatus;
    const model = JSON.parse(JSON.stringify(M.buildModel(PAYLOAD)));
    assert.strictEqual(model.paused, undefined, 'a failed sweep pauses no merge, so nothing is counted as paused');
    const run = model.sessions[0].runs[0];
    assert.strictEqual(run.phaseLabel, '회귀 수정 위임', 'handle-regression reads as the repair hand-off');
    assert.strictEqual(M.phaseLabel('paused'), 'paused', 'the removed pause phase has no label any more');
    // open requests first by status order, then oldest first; settled ones only counted
    assert.deepStrictEqual(run.open.map((r) => r.issue), ['new-1', 'fix-1', 'old-1']);
    assert.strictEqual(run.settled, 1);
    assert.strictEqual(model.repos[0].paused, undefined);
    assert.strictEqual(model.repos[0].activeTotal, 2);
    // an empty or broken answer is an empty model, not a throw
    assert.deepStrictEqual(JSON.parse(JSON.stringify(M.buildModel(null))), { sessions: [], repos: [] });
    assert.deepStrictEqual(JSON.parse(JSON.stringify(M.buildModel({ sessions: [{ runs: [{}] }] }))).sessions[0].runs[0].open, []);

    // -- the preview words: green only when it merged this tip onto this master
    assert.strictEqual(M.previewText(null).kind, 'none');
    assert.strictEqual(M.previewText({ sha: 'c'.repeat(40), on_tip: true, fresh: true }).kind, 'ok');
    assert.strictEqual(M.previewText({ sha: 'c'.repeat(40), on_tip: true, fresh: false }).kind, 'stale');
    assert.strictEqual(M.previewText({ sha: 'c'.repeat(40), on_tip: false, fresh: true }).kind, 'stale');
    assert.strictEqual(M.phaseLabel('standby'), '관제 대기');
    assert.strictEqual(M.phaseLabel('mystery'), 'mystery', 'an unknown phase is shown as it came');
  }

  // -- the tab bar, the request, the drawing --------------------------------
  {
    const { ctx, view, calls, direct, store } = boot((p) => (p === '/api/merge-status' ? PAYLOAD : { prs: [], projects: [] }));
    const P = ctx.PrPage;
    P.render();
    const tabs = find(view, (n) => /\bpr-tab\b/.test(n.className));
    assert.deepStrictEqual(tabs.map((t) => t.dataset.tab), ['prs', 'merge'], 'two tabs');
    assert.ok(/active/.test(tabs[0].className), 'the list is the first tab');

    tabs[1].listeners.click();
    await tick();
    assert.strictEqual(P.state().tab, 'merge');
    assert.strictEqual(store['claunch.pr.tab'], 'merge', 'the tab is remembered per viewer');
    assert.ok(calls.includes('/api/merge-status'), 'the tab reads its endpoint through api()');
    assert.deepStrictEqual(direct, [], 'no request bypasses api()');

    const text = view.textContent;
    assert.ok(!text.includes('일시정지') && !text.includes('pause'), 'no pause is drawn');
    assert.ok(text.includes('최근 스윕 실패') && text.includes('11111111'), 'the failed job is listed');
    assert.ok(text.includes('스윕 실패는 머지를 멈추지 않습니다'), 'the failed list says merging goes on');
    // each failed job carries its P1 fix issue (claunch-xavjh.8)
    const fixLinks = find(view, (n) => n.tag === 'a' && n.href === '#/beads/bad-1.1');
    assert.strictEqual(fixLinks.length, 1, 'the filed fix issue links to the board');
    assert.ok(text.includes('in_progress') && text.includes('s29-fix'), 'the fix issue status and assignee');
    assert.strictEqual(find(view, (n) => /\bms-fix-missing\b/.test(n.className)).length, 1,
      'a failed job without a fix issue says 수정 이슈 미생성 (once: the unreadable board is not "missing")');
    assert.ok(text.includes('수정 이슈 미생성'));
    assert.ok(text.includes('수정 이슈 확인 불가'), 'an unreadable board is told apart from a missing issue');
    assert.ok(text.includes('회귀 수정 위임'), 'the leader phase badge');
    assert.ok(text.includes('handle-regression'), 'the active node is named');
    assert.ok(text.includes('프리뷰 통과 cccccccc'), 'a fresh preview');
    assert.ok(text.includes('이전 master 기준'), 'a stale preview');
    assert.ok(text.includes('프리뷰 없음'), 'a request without a preview');
    assert.ok(text.includes('정리된 요청 1건'), 'settled rows counted, not listed');
    const link = find(view, (n) => n.tag === 'a' && n.href === '#/s/s29');
    assert.strictEqual(link.length, 1, 'the leader links to its session');

    // back to the list: the PR endpoint again
    find(view, (n) => n.dataset && n.dataset.tab === 'prs')[0].listeners.click();
    await tick();
    assert.strictEqual(P.state().tab, 'prs');
    assert.strictEqual(calls[calls.length - 1], '/api/prs');
  }

  // -- a failing answer is drawn, not thrown --------------------------------
  {
    const { ctx, view } = boot(() => PAYLOAD);
    ctx.MergeStatus.create({
      api: () => Promise.resolve({ ok: false, status: 500, json: async () => ({ error: '큐를 열 수 없음' }) }),
    });
    ctx.PrPage.setTab('merge');
    await tick();
    assert.ok(view.textContent.includes('큐를 열 수 없음'), 'the daemon error is shown');
    assert.strictEqual(ctx.MergeStatus.state().error, '큐를 열 수 없음');
  }

  console.log('mergestatus_check: ok');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
