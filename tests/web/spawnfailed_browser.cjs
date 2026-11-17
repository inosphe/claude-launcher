/* A spawn request whose create failed is not final (claunch-kt9tq).

   Pins: Approve that comes back `failed` puts up a "session create failed"
   card carrying Retry and Manual; Retry posts `retry` and, when it fails
   again, the same card (one per request) shows the new error; Manual posts
   `manual` and opens the New session form seeded with the request; a failed
   resume offers Retry and New session; a failure the poll sees after its
   first answer (the deadline's create) gets the same card, and one that was
   there before the page opened does not. */
const { chromium } = require('playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '../../src/claude_launcher/web/static');

const soon = () => new Date(Date.now() + 272000).toISOString();
const SPEC = { profile: 'p', project: 'alpha', cwd: '/repo/alpha', task: 'Fix the login bug',
  workflow: '', worktree: '' };
const spawnRec = () => ({ id: 'aaa111', kind: 'spawn', scope: 'root', session: 'op1', status: 'pending',
  reason: 'no running session does it', deadline: soon(), extensions: 0, spec: SPEC,
  basis: {}, requested_at: new Date().toISOString() });
const resumeRec = () => ({ id: 'bbb222', kind: 'resume', session: 'op1', status: 'failed', target: 'old1',
  reason: 'it did this work', deadline: soon(), extensions: 0, fallback: SPEC, error: 'gone',
  basis: {}, requested_at: new Date().toISOString() });
const SESSIONS = [{ name: 'op1', status: 'idle', harness: 'claude', profile: 'p', cwd: '/repo/alpha' }];

(async () => {
  const browser = await chromium.launch({ headless: true,
    ...(process.env.PLAYWRIGHT_CHROMIUM_CHANNEL ? { channel: process.env.PLAYWRIGHT_CHROMIUM_CHANNEL } : {}) });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 1200 } });
    const errors = [];
    const posts = [];
    let rows = [spawnRec()];
    let failures = 0;
    page.on('pageerror', e => errors.push(e.message));
    await page.route('http://gate.test/**', async route => {
      const url = new URL(route.request().url());
      if (url.pathname.startsWith('/api/')) {
        if (url.pathname === '/api/spawn-requests') return route.fulfill({ json: { requests: rows } });
        if (url.pathname === '/api/sessions') return route.fulfill({ json: { sessions: SESSIONS } });
        const m = url.pathname.match(/^\/api\/spawn-requests\/(\w+)\/(\w+)$/);
        if (m && route.request().method() === 'POST') {
          posts.push([m[1], m[2]]);
          const rec = rows.find(r => r.id === m[1]) || spawnRec();
          if (m[2] === 'approve' || m[2] === 'retry') {
            failures += 1;
            const failed = { ...rec, status: 'failed', error: `no session named 's7073' (#${failures})`,
              failures: Array.from({ length: failures - 1 }, () => ({ error: 'x' })) };
            rows = rows.map(r => (r.id === rec.id ? failed : r));
            return route.fulfill({ json: { ok: false, request: failed } });
          }
          if (m[2] === 'manual') {
            const held = { ...rec, status: 'pending', hold: 'manual', setup: 'custom', created_as: 'root' };
            rows = rows.map(r => (r.id === rec.id ? held : r));
            return route.fulfill({ json: { ok: true, request: held } });
          }
          if (m[2] === 'spawn') return route.fulfill({ json: { ok: true, request: { ...rec, status: 'spawned' } } });
        }
        return route.fulfill({ json: {} });
      }
      const name = url.pathname === '/' ? 'index.html' : url.pathname.replace('/static/', '');
      let content = fs.readFileSync(path.join(root, name));
      if (name === 'app.js') content = content.toString().replace(/^boot\(\);$/m, '');
      await route.fulfill({ body: content, contentType: name.endsWith('.js') ? 'text/javascript'
        : name.endsWith('.css') ? 'text/css' : 'text/html' });
    });
    await page.goto('http://gate.test/');
    await page.evaluate(() => { window.batchable = () => false; });
    // One card at a time, readable whole (see spawngate_browser.cjs).
    await page.addStyleTag({
      content: '#notices > .notice { height:auto !important; overflow:visible !important; '
        + 'pointer-events:auto !important; display:block !important; }'
        + '#notices > .notice > * { visibility:visible !important; }',
    });
    await page.evaluate(() => gateFirstLoadPrime('spawn', []));
    await page.evaluate(() => refreshSpawnGate());

    const gateCard = page.locator('.notice.spawn-gate', { hasText: 'no running session does it' });
    await gateCard.waitFor();
    await gateCard.locator('.gate-actions > button', { hasText: 'Approve' }).click();
    const failedCard = page.locator('.notice', { hasText: 'session create failed' });
    await failedCard.waitFor();
    assert.match(await failedCard.innerText(), /no session named 's7073' \(#1\)/);
    const buttons = card => card.locator('.gate-actions > button')
      .evaluateAll(nodes => nodes.map(n => n.textContent.trim()));
    assert.deepEqual(await buttons(failedCard), ['Retry', 'Manual']);

    // Retry fails again: still one card, now with the second error.
    await failedCard.locator('button', { hasText: 'Retry' }).click();
    await page.waitForFunction(() => /#2/.test(document.querySelector('#notices').textContent));
    assert.deepEqual(posts.at(-1), ['aaa111', 'retry']);
    assert.equal(await page.locator('.notice', { hasText: 'session create failed' }).count(), 1);
    assert.match(await failedCard.innerText(), /\(#2\)/);

    // Manual reopens it held and opens the New session form with its task.
    await failedCard.locator('button', { hasText: 'Manual' }).click();
    await page.waitForFunction(() => typeof sessionModal === 'object' && sessionModal
      && sessionModal.spawnRequest === 'aaa111');
    assert.deepEqual(posts.at(-1), ['aaa111', 'manual']);
    assert.equal(await page.locator('.notice', { hasText: 'session create failed' }).count(), 0,
      'the failure card goes once the request is reopened');
    assert.deepEqual(await page.evaluate(() => [sessionFormView().mode, $('new-session').task.value]),
      ['new', SPEC.task]);
    await page.keyboard.press('Escape');

    // A failed resume that arrives by the poll (nobody pressed here).
    rows = [resumeRec()];
    await page.evaluate(() => refreshSpawnGate());
    const resumeCard = page.locator('.notice', { hasText: 'resume of old1 failed' });
    await resumeCard.waitFor();
    assert.deepEqual(await buttons(resumeCard), ['Retry', 'New session']);
    await resumeCard.locator('button', { hasText: 'New session' }).click();
    await page.waitForFunction(() => !/resume of old1 failed/.test(document.querySelector('#notices').textContent));
    assert.deepEqual(posts.at(-1), ['bbb222', 'spawn']);
    // The same failure on the next poll is not news again.
    await page.evaluate(() => refreshSpawnGate());
    assert.equal(await resumeCard.count(), 0);

    assert.deepEqual(errors, []);
    console.log('spawnfailed_browser: ok (failure card, retry, manual, failed resume)');
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exit(1); });
