/* The 권한 section, the 권한 sub-tab and the #/permissions page
   (permissions-page.js, claunch-bxqxw), on the real page with the API
   answered here.

   What it holds:
   - the section lists what waits on a person in two groups with their own
     titles -- (1) worktree permission requests, (2) this session's run
     gates -- and an empty group says 없음;
   - a tree row offers take-over and co-writer to a session without a role,
     and a co-writer row offers revoke; the press goes through the confirm
     modal and posts POST /api/trees/action with the path, action, session;
   - a request's approve posts the chosen action, and an answer that says
     the session was not told is shown as 통지 안 됨(세션 종료), never as
     told;
   - the run gates come from the run polls' records and are answered by
     app.js's own runGateButtons (the same path as the notice panel);
   - the Details sub-tab bar has the 권한 tab;
   - the page draws the two groups and the tree records. */
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '../../src/claude_launcher/web/static');

const TREE = '/repo/.claude/worktrees/side';
const REQUEST = { id: 'tr-1', session: 's1', tree: TREE, owner: 'old1', owner_state: 'exited',
  session_state: 'live', reason: 'not-owner', label: 'branch-reuse',
  actions: ['take-over', 'co-writer'], status: 'pending', at: new Date().toISOString() };
const PERMS = {
  session: 's1', access: { access: 'rw', reason: 'default rule' }, cwd: TREE, cwd_tree: TREE,
  cwd_linked: true,
  trees: [{ path: TREE, owner: 'old1', owner_state: 'exited', role: 'none', here: true,
    co_writers: [{ session: 'w2', state: 'live' }] }],
  requests: [REQUEST],
};
const GATE = { id: 'q1', session: 's1', kind: 'choose', label: 'next step',
  prompt: 'which step next?', workflow: 'improv-worker-v2', version: 2,
  presses: [{ label: 'approve', path: '/api/cflow/answers/q1', cls: 'approve', body: {} }] };
const OTHER_GATE = { ...GATE, id: 'q2', session: 's9', label: 'other run' };

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true,
    ...(process.env.PLAYWRIGHT_CHROMIUM_CHANNEL ? { channel: process.env.PLAYWRIGHT_CHROMIUM_CHANNEL } : {}) }));
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 1000 } });
    const errors = [];
    const posts = [];
    let perms = PERMS;
    let approveReply = { ok: true, request: { ...REQUEST, status: 'approved', told: false,
      told_why: 'the session has exited or is gone; nobody was told' } };
    page.on('pageerror', e => errors.push(e.message));
    await page.route('http://perm.test/**', async route => {
      const req = route.request();
      const url = new URL(req.url());
      if (url.pathname.startsWith('/api/')) {
        if (req.method() === 'POST') {
          if (/^\/api\/tree/.test(url.pathname)) {
            posts.push({ path: url.pathname, body: JSON.parse(req.postData() || '{}') });
          }
          if (url.pathname.startsWith('/api/tree-requests/')) return route.fulfill({ json: approveReply });
          return route.fulfill({ json: { ok: true } });
        }
        if (url.pathname === '/api/sessions/s1/permissions') return route.fulfill({ json: perms });
        if (url.pathname === '/api/permissions') {
          return route.fulfill({ json: { trees: perms.trees, requests: perms.requests } });
        }
        return route.fulfill({ json: {} });
      }
      const name = url.pathname === '/' ? 'index.html' : url.pathname.replace('/static/', '');
      let content = fs.readFileSync(path.join(root, name));
      if (name === 'app.js') content = content.toString().replace(/^boot\(\);$/m, '');
      await route.fulfill({ body: content, contentType: name.endsWith('.js') ? 'text/javascript'
        : name.endsWith('.css') ? 'text/css' : 'text/html' });
    });
    await page.goto('http://perm.test/');
    await page.evaluate(() => { window.batchable = () => false; });

    // Draws the section into a host after its first read has landed (the
    // section draws the held answer; the first call starts the read).
    const drawSection = async () => page.evaluate(async () => {
      // Reads one by one, so the route above answers each path (the batch
      // transport is the daemon's and is not answered here).
      window.batchable = () => false;
      // A click makes the next reads urgent (control socket), also the
      // daemon's; the reads here are plain HTTP.
      actedUntil = 0;
      let host = document.getElementById('perm-host');
      if (!host) {
        host = document.createElement('div');
        host.id = 'perm-host';
        document.body.prepend(host);
      }
      PermissionsPage.cache.delete('s1');
      PermissionsPage.section({ name: 's1' });
      for (let i = 0; i < 50 && !(PermissionsPage.cache.get('s1') || {}).doc; i++) {
        await new Promise(r => setTimeout(r, 20));
      }
      host.replaceChildren(PermissionsPage.section({ name: 's1' }));
    });
    const texts = (sel) => page.locator(sel).evaluateAll(ns => ns.map(n => n.textContent.trim()));

    // ---- the two groups, apart
    await page.evaluate(({ a, b }) => { runGateLast.pending = [a, b]; }, { a: GATE, b: OTHER_GATE });
    await drawSection();
    const heads = await texts('#perm-host .perm-group-title');
    assert.deepEqual(heads, ['워크트리 · 1', '① 워크트리 권한 요청 · 1', '② 이 세션 런의 사람 대기 게이트 · 1'],
      'the section shows trees, then the two waiting groups under their own titles');
    assert.equal(await page.locator('#perm-host .perm-group-requests .perm-req').count(), 1,
      'the request is in group 1');
    assert.equal(await page.locator('#perm-host .perm-group-requests .perm-gate').count(), 0,
      'no gate is in group 1');
    assert.deepEqual(await texts('#perm-host .perm-group-gates .perm-gate-title'),
      ['s1: ' + await page.evaluate((g) => runGateTitle(g), GATE)],
      "group 2 holds this session's gate only");
    assert.deepEqual(await texts('#perm-host .perm-group-gates .perm-gate button'), ['approve'],
      "the gate's press is runGateButtons' own");

    // ---- a tree row: owner gone, take-over and grant offered, revoke on the co-writer
    const owner = await texts('#perm-host .perm-tree-owner');
    assert.ok(owner[0].includes('old1 (종료됨)'), `the exited owner is said: ${owner[0]}`);
    assert.equal(await page.locator('#perm-host .perm-take').count(), 1, 'take-over is offered');
    assert.equal(await page.locator('#perm-host .perm-grant').count(), 1, 'co-writer is offered');
    assert.equal(await page.locator('#perm-host .perm-revoke').count(), 1, 'revoke is on the co-writer');
    await page.locator('#perm-host .perm-take').click();
    await page.locator('#modal-actions button', { hasText: '바꾸기' }).click();
    await page.waitForFunction(() => document.getElementById('modal-overlay').classList.contains('hidden'));
    for (let i = 0; i < 50 && !posts.length; i++) await page.waitForTimeout(20);
    assert.deepEqual(posts.shift(), { path: '/api/trees/action',
      body: { path: TREE, action: 'take-over', session: 's1' } }, 'take-over posts the tree action');

    // ---- approving a request whose session is not told
    await drawSection();
    await page.locator('#perm-host .perm-req button', { hasText: '소유자로 넘기기' }).click();
    for (let i = 0; i < 50 && !posts.length; i++) await page.waitForTimeout(20);
    assert.deepEqual(posts.shift(), { path: '/api/tree-requests/tr-1/approve',
      body: { action: 'take-over' } }, 'approve posts the chosen action');
    await page.waitForFunction(() => document.body.innerText.includes('통지 안 됨(세션 종료)'));

    // ---- empty groups say 없음
    perms = { ...PERMS, requests: [] };
    await page.evaluate(() => { runGateLast.pending = []; });
    await drawSection();
    assert.deepEqual(await texts('#perm-host .perm-group-requests .perm-empty'), ['없음']);
    assert.deepEqual(await texts('#perm-host .perm-group-gates .perm-empty'), ['없음']);
    perms = PERMS;

    // ---- the Details sub-tab
    const tabs = await page.evaluate(() => [...sessDetailTabs('s1').children].map(t => t.textContent));
    assert.ok(tabs.includes('권한'), `the Details bar has the 권한 tab: ${tabs}`);

    // ---- the page
    await page.evaluate(({ a }) => { runGateLast.pending = [a]; showView('permissions'); PermissionsPage.open(); },
      { a: OTHER_GATE });
    await page.waitForSelector('#permissions-view .perm-page');
    assert.deepEqual(await texts('#permissions-view .perm-group-title'),
      ['① 워크트리 권한 요청 · 1', '② 런의 사람 대기 게이트 · 1', '워크트리 소유 기록 · 1'],
      'the page shows the two groups apart, then the tree records');
    assert.equal(await page.locator('#permissions-view .perm-take').count(), 0,
      'the page sends take-over to the session panel (no target session here)');
    await page.evaluate(() => PermissionsPage.stop());

    assert.deepEqual(errors, [], 'no page errors');
    console.log('permissions_browser: ok');
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
