/* A spawn request whose create failed is not final (claunch-kt9tq), and the
   way to retry it is not one card the person can lose.

   Pins: Approve that comes back `failed` turns the request's own gate card
   into a failed card answering Retry / Manual / Reject (no Approve, no
   +5 min); Retry posts `retry` and, failing again, the same card shows the
   new error and the try count; Hide puts the card away and the panel's
   Waiting on you row still answers Retry; a page opened on a request that
   had already failed puts up no card but lists it in the panel with Retry,
   Manual and Show card, and Show card brings the card up; Manual posts
   `manual` and opens the New session form seeded with the request; a failed
   resume answers Retry / New session / Reject. */
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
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

async function openPage(browser, state) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 1200 } });
  page.on('pageerror', e => state.errors.push(e.message));
  await page.route('http://gate.test/**', async route => {
    const url = new URL(route.request().url());
    if (url.pathname.startsWith('/api/')) {
      if (url.pathname === '/api/spawn-requests') return route.fulfill({ json: { requests: state.rows } });
      if (url.pathname === '/api/sessions') return route.fulfill({ json: { sessions: SESSIONS } });
      const m = url.pathname.match(/^\/api\/spawn-requests\/(\w+)\/(\w+)$/);
      if (m && route.request().method() === 'POST') {
        state.posts.push([m[1], m[2]]);
        const rec = state.rows.find(r => r.id === m[1]) || spawnRec();
        let next;
        if (m[2] === 'approve' || m[2] === 'retry') {
          state.failures += 1;
          next = { ...rec, status: 'failed', error: `no session named 's7073' (#${state.failures})`,
            failures: Array.from({ length: state.failures - 1 }, () => ({ error: 'x' })) };
        } else if (m[2] === 'manual') {
          next = { ...rec, status: 'pending', hold: 'manual', setup: 'custom', created_as: 'root' };
        } else if (m[2] === 'spawn') {
          next = { ...rec, status: 'spawned' };
        } else if (m[2] === 'reject') {
          next = { ...rec, status: 'rejected' };
        }
        if (next) {
          state.rows = state.rows.map(r => (r.id === rec.id ? next : r));
          return route.fulfill({ json: { ok: next.status !== 'failed', request: next } });
        }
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
  return page;
}

const cardButtons = card => card.locator('.gate-actions > button')
  .evaluateAll(nodes => nodes.map(n => n.textContent.trim()));
// The panel's row for a request, built the way the panel builds it.
const panelRow = (page, id) => page.evaluate((rid) => {
  const rec = (gatePending.spawn || []).find(r => String(r.id) === rid);
  if (!rec) return null;
  const row = noticePanelGateRow('spawn', rec);
  return { text: row.textContent,
    buttons: [...row.querySelectorAll('.gate-actions > button')].map(b => b.textContent.trim()) };
}, id);
const panelPress = (page, id, label) => page.evaluate(([rid, name]) => {
  const rec = gatePending.spawn.find(r => String(r.id) === rid);
  const row = noticePanelGateRow('spawn', rec);
  document.body.appendChild(row);
  [...row.querySelectorAll('.gate-actions > button')].find(b => b.textContent.trim() === name).click();
}, [id, label]);

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true,
    ...(process.env.PLAYWRIGHT_CHROMIUM_CHANNEL ? { channel: process.env.PLAYWRIGHT_CHROMIUM_CHANNEL } : {}) }));
  try {
    const state = { rows: [spawnRec()], posts: [], failures: 0, errors: [] };
    const page = await openPage(browser, state);
    await page.evaluate(() => gateFirstLoadPrime('spawn', []));
    await page.evaluate(() => refreshSpawnGate());

    const card = page.locator('.notice.spawn-gate', { hasText: 'no running session does it' });
    await card.waitFor();
    await card.locator('.gate-actions > button', { hasText: 'Approve' }).click();
    await page.waitForFunction(() => /session create failed/.test(document.querySelector('#notices').textContent));
    assert.match(await card.innerText(), /no session named 's7073' \(#1\)/);
    assert.deepEqual(await cardButtons(card), ['Retry', 'Manual', 'Reject'],
      'a failed card answers Retry / Manual / Reject (no Approve, no +5 min)');
    // Since claunch-0uwor the card's Hide is MOVED out of `.gate-aside` into
    // the fixed controls row at the top of the card (`.notice-controls`), so
    // it is counted where it now stands. Counting inside `.gate-aside` was a
    // container pin: it went red when the press moved, not when the card lost
    // it (same treatment as gateaside_browser.cjs and spawngate_browser.cjs).
    assert.equal(await card.locator('.notice-controls .gate-hide', { hasText: 'Hide' }).count(), 1,
      'and keeps Hide, so putting it away is a gate hide the panel can undo');
    // The waits stay where they were — the row took Hide and left the rest of
    // the aside group behind. A card that lost both this would still pass the
    // count above if the row were the only place anything lived.
    assert.deepEqual(await card.locator('.gate-actions > .gate-aside button')
      .evaluateAll(nodes => nodes.map(n => n.textContent.trim())), ['1h', '6h', '24h'],
    'the reminder waits stay in the answer row\'s aside group');
    assert.equal(await page.evaluate(() => gatePendingCount()), 1, 'the bell still counts it');

    // Retry fails again: still one card, now with the second error.
    await card.locator('button', { hasText: 'Retry' }).click();
    await page.waitForFunction(() => /#2/.test(document.querySelector('#notices').textContent));
    assert.deepEqual(state.posts.at(-1), ['aaa111', 'retry']);
    assert.equal(await page.locator('.notice.spawn-gate').count(), 1);
    assert.match(await card.innerText(), /2 tries/);

    // Hide: the card goes, the panel row still answers Retry. Hide now stands
    // in the card's fixed controls row (claunch-0uwor), the same move the
    // count above follows.
    await card.locator('.notice-controls .gate-hide', { hasText: 'Hide' }).evaluate(b => b.click());
    await card.waitFor({ state: 'detached' });
    await page.evaluate(() => refreshSpawnGate());
    assert.equal(await page.locator('.notice.spawn-gate').count(), 0, 'a hidden card stays away');
    const hiddenRow = await panelRow(page, 'aaa111');
    assert.ok(hiddenRow, 'the failed request is still on Waiting on you');
    assert.deepEqual(hiddenRow.buttons.slice(0, 3), ['Retry', 'Manual', 'Reject']);
    assert.ok(hiddenRow.buttons.includes('Show card'));
    await panelPress(page, 'aaa111', 'Retry');
    await page.waitForFunction((n) => (gatePending.spawn || []).some(r => (r.failures || []).length === n), 2);
    assert.deepEqual(state.posts.at(-1), ['aaa111', 'retry'], 'Retry from the panel row posts retry');
    await page.close();

    // A page opened on a request that had already failed: no card goes up
    // (it was waiting before the page opened), the panel lists it with
    // Retry / Manual / Show card, and Show card puts the card up.
    const reload = await openPage(browser, state);
    await reload.evaluate(() => refreshSpawnGate());
    await reload.waitForFunction(() => (gatePending.spawn || []).length === 1);
    assert.equal(await reload.locator('.notice.spawn-gate').count(), 0, 'no card burst on load');
    const quietRow = await panelRow(reload, 'aaa111');
    assert.match(quietRow.text, /session create failed/);
    assert.deepEqual(quietRow.buttons.slice(0, 3), ['Retry', 'Manual', 'Reject']);
    assert.ok(quietRow.buttons.includes('Show card'));
    await panelPress(reload, 'aaa111', 'Show card');
    const shown = reload.locator('.notice.spawn-gate', { hasText: 'session create failed' });
    await shown.waitFor();

    // Manual reopens it held and opens the New session form with its task.
    await shown.locator('button', { hasText: 'Manual' }).click();
    await reload.waitForFunction(() => typeof sessionModal === 'object' && sessionModal
      && sessionModal.spawnRequest === 'aaa111');
    assert.deepEqual(state.posts.at(-1), ['aaa111', 'manual']);
    assert.deepEqual(await reload.evaluate(() => [sessionFormView().mode, $('new-session').task.value]),
      ['new', SPEC.task]);
    await reload.keyboard.press('Escape');

    // A failed resume answers Retry / New session / Reject.
    state.rows = [resumeRec()];
    await reload.evaluate(() => { gateFirstLoadQuiet.clear(); });
    await reload.evaluate(() => refreshSpawnGate());
    const resumeCard = reload.locator('.notice.spawn-gate', { hasText: 'session resume failed' });
    await resumeCard.waitFor();
    assert.deepEqual((await cardButtons(resumeCard)).slice(0, 3), ['Retry', 'New session', 'Reject']);
    await resumeCard.locator('button', { hasText: 'Reject' }).click();
    await resumeCard.waitFor({ state: 'detached' });
    assert.deepEqual(state.posts.at(-1), ['bbb222', 'reject']);
    assert.equal(await panelRow(reload, 'bbb222'), null, 'a rejected request leaves Waiting on you');

    assert.deepEqual(state.errors, []);
    console.log('spawnfailed_browser: ok (failed card, retry, hide + panel retry, reload + show card, manual, failed resume)');
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exit(1); });
