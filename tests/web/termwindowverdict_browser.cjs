/* A person's skip / reject on the header bar's window strip (claunch-az237.8),
   with the real app, DOM, CSS and HTTP. Every API is a fixture: the session
   holds one grant and waits on another; a borrowed grant is shown too. What it
   measures: the buttons are visible and clickable beside the row (not inside
   its button), Skip asks for a confirmation with a reason and posts exactly
   one verdict, Cancel posts nothing, the judged row then says how it counts
   with its buttons off, and the buttons of a borrowed row and of a run that
   does not read a verdict are off. Every row carries a Defer button
   (claunch-tp3ih.1): a deferrable run's asks before it posts, and the others
   are off with the reason on the button itself. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require('./harness_timeout.cjs');
const root = path.join(__dirname, '../../src/claude_launcher/web/static');

const now = () => new Date().toISOString();
const view = {
  session: 'demo',
  holding: [
    { grant_id: 'g-held', cls: 'targeted', session: 'demo', label: 'pytest tests/test_a.py',
      workers: 2, acquired_at: now(), elapsed_seconds: 1, estimate: null, result: null,
      verdict: null, verdict_aware: true, defer_aware: true, borrowed: false },
    { grant_id: 'g-plain', cls: 'targeted', session: 'demo', label: 'browser_job.py',
      workers: 1, acquired_at: now(), elapsed_seconds: 1, estimate: null, result: null,
      verdict: null, verdict_aware: false, borrowed: false },
    { grant_id: 'g-lent', cls: 'targeted', session: 'demo', label: 'pytest tests/test_b.py',
      workers: 1, acquired_at: now(), elapsed_seconds: 1, estimate: null, result: null,
      verdict: null, verdict_aware: true, borrowed: true },
  ],
  waiting: [
    { grant_id: 'q-wait', cls: 'sweep', label: 'sweep.py run', priority: 0, position: 1,
      ahead: 0, enqueued_at: now(), waited_seconds: 1, reason: 'a targeted run holds it',
      estimate: null, verdict: null, verdict_aware: true },
  ],
  last: null,
  window: { holders: [], queued: 1, sweep_queued: true, caps: { sweep: 1 } },
};
const posts = [];
const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://fixture');
  if (url.pathname.startsWith('/api/')) {
    res.setHeader('Content-Type', 'application/json');
    if (url.pathname === '/api/batch') { res.statusCode = 404; return res.end('{}'); }
    if (req.method === 'POST' && url.pathname === '/api/window/verdict') {
      let body = '';
      for await (const part of req) body += part;
      const sent = JSON.parse(body);
      posts.push(sent);
      const held = view.holding.find(h => h.grant_id === sent.grant_id);
      held.verdict = { verdict: sent.verdict, by: 'user (web)', at: now(), reason: sent.reason };
      return res.end(JSON.stringify({ state: 'held', grant_id: sent.grant_id, verdict: held.verdict }));
    }
    let data = {};
    if (url.pathname === '/api/daemon') data = { version: 'fixture', boot_id: 'verdict' };
    if (url.pathname === '/api/sessions') data = { sessions: [] };
    if (url.pathname === '/api/observer') data = { sessions: [], enabled: false };
    if (url.pathname === '/api/sessions/demo/window') data = view;
    return res.end(JSON.stringify(data));
  }
  const file = path.join(root, url.pathname === '/' ? 'index.html' : url.pathname.replace(/^\/static\//, ''));
  try {
    res.setHeader('Content-Type', file.endsWith('.js') ? 'application/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html');
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(HARNESS_TIMEOUT);
    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    await page.waitForFunction(() => booted);
    // The attached-session surface without a real PTY socket.
    await page.evaluate(async () => {
      currentPage = 'terminal';
      currentName = 'demo';
      document.getElementById('home-view').classList.add('hidden');
      document.getElementById('term-header').classList.remove('hidden');
      await refreshTermWindow();
    });
    const strip = page.locator('#term-window');
    await strip.locator('.tw-line').nth(3).waitFor();
    const lines = strip.locator('.tw-line');
    assert.equal(await lines.count(), 4, 'one line per held or waiting run');

    const heldSkip = lines.nth(0).locator('.tw-skip');
    const plainSkip = lines.nth(1).locator('.tw-skip');
    const lentSkip = lines.nth(2).locator('.tw-skip');
    const waitSkip = lines.nth(3).locator('.tw-skip');
    assert.ok(await heldSkip.isVisible() && await heldSkip.isEnabled(), 'skip is on for a held run');
    assert.ok(await waitSkip.isEnabled(), 'skip is on for a waiting run');
    assert.ok(await lentSkip.isDisabled(), 'skip is off for a borrowed run');
    assert.match(await lentSkip.getAttribute('title'), /borrowed/);
    assert.ok(await plainSkip.isDisabled(), 'skip is off for a run that does not read a verdict');
    assert.ok(await lines.nth(1).locator('.tw-reject').isDisabled());
    assert.match(await plainSkip.getAttribute('title'), /does not read a verdict/);
    assert.equal(await lines.nth(0).locator('.tw-row .tw-skip').count(), 0,
      'the buttons are not inside the row button');
    const box = await heldSkip.boundingBox();
    const top = await page.evaluate(({ x, y }) => {
      const el = document.elementFromPoint(x, y);
      return el && el.classList.contains('tw-skip');
    }, { x: box.x + box.width / 2, y: box.y + box.height / 2 });
    assert.ok(top, 'nothing covers the skip button');

    // Every row carries Defer; a row that cannot be deferred says why instead
    // of hiding the button (claunch-tp3ih.1, user decision d3).
    for (const n of [0, 1, 2, 3]) {
      assert.equal(await lines.nth(n).locator('.tw-defer').count(), 1,
        `row ${n} shows Defer, off or on`);
    }
    assert.match(await lines.nth(1).locator('.tw-defer').getAttribute('title'),
      /does not read a verdict/, 'a run that reads no verdict says so on Defer');
    assert.match(await lines.nth(2).locator('.tw-defer').getAttribute('title'),
      /borrowed/, 'a borrowed run says so on Defer');
    assert.match(await lines.nth(3).locator('.tw-defer').getAttribute('title'),
      /did not ask for it/, 'a request that never offered defer says so');
    for (const n of [1, 2, 3]) {
      assert.ok(await lines.nth(n).locator('.tw-defer').isDisabled(), `row ${n} defer is off`);
    }
    const heldDefer = lines.nth(0).locator('.tw-defer');
    assert.ok(await heldDefer.isVisible() && await heldDefer.isEnabled());
    let deferDialog = page.waitForEvent('dialog');
    let deferClick = heldDefer.click();
    const deferAsked = await deferDialog;
    assert.match(deferAsked.message(), /counts as DEFERRED/);
    await deferAsked.dismiss();
    await deferClick;
    assert.deepEqual(posts, [], 'a dismissed defer posts nothing');

    // Cancel on the confirmation: nothing is sent.
    let dialog = page.waitForEvent('dialog');
    let click = heldSkip.click();
    let asked = await dialog;
    assert.equal(asked.type(), 'prompt');
    assert.match(asked.message(), /counts as PASSED/);
    await asked.dismiss();
    await click;
    assert.deepEqual(posts, [], 'a dismissed confirmation posts nothing');

    // Accept with a reason: one verdict, then the strip re-reads.
    dialog = page.waitForEvent('dialog');
    click = heldSkip.click();
    asked = await dialog;
    const sent = page.waitForResponse(r => r.url().endsWith('/api/window/verdict'));
    await asked.accept('flaky harness');
    await click;
    await sent;
    assert.deepEqual(posts, [{ grant_id: 'g-held', verdict: 'skip', reason: 'flaky harness' }]);
    await page.waitForFunction(() =>
      document.getElementById('term-window').textContent.includes('counted as passed'));
    assert.match(await lines.nth(0).textContent(), /ending: skip by user \(web\) — counted as passed: flaky harness/);
    assert.ok(await lines.nth(0).locator('.tw-skip').isDisabled(), 'a judged run cannot be judged again');
    assert.ok(await lines.nth(0).locator('.tw-reject').isDisabled());
    assert.ok(await lines.nth(0).locator('.tw-defer').isDisabled());
    assert.match(await lines.nth(0).locator('.tw-defer').getAttribute('title'), /already judged/);
    assert.deepEqual(errors, []);
    console.log('termwindowverdict_browser: buttons, borrowed-off, dismiss, POST, judged row passed');
  } finally { await browser.close(); await new Promise(resolve => server.close(resolve)); }
})().catch(e => { console.error(e); process.exit(1); });
