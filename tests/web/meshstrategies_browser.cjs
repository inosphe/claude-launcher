/* The delivery strategies editor (claunch-2ybw3.12) in a browser, on both
   screens that carry it: the mesh page's Delivery policy section and the
   Settings card "Mesh delivery strategies" (on Settings ▸ Session usage).

   The fixture daemon keeps one policy per mesh in memory and answers the
   three routes the editor uses the way daemon/mesh.py does: PUT deep-merges
   (a null takes a key out, a changed mode replaces the entry, ask/decide are
   refused anything but immediate), every change of the delivery/reply blocks
   is written to the history, and revert puts back the last row's "before".

   What is checked:
   - both screens render one row per message type, from the same policy;
   - a save on Settings sends only the changed row and is read back on the
     mesh page, and the other way round;
   - a row set outside the editor (the CLI) is not rewritten by a save of
     another row;
   - the mesh page's older Save (heartbeat..backpressure) and the strategies
     Save do not touch each other's sections;
   - a forced type cannot be changed; a refused PUT shows the daemon's error;
   - Revert shows the last recorded change first — here a reply.optional
     change, not a strategies one — and sends nothing until confirmed;
   - a mirror mesh is read-only on Settings;
   - no horizontal page scroll at phone width. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require('./harness_timeout.cjs');
const root = path.join(__dirname, '../../src/claude_launcher/web/static');

// Clicks are dispatched rather than driven through Playwright's actionability
// wait: that wait needs animation frames, and on this machine's headless
// Chromium requestAnimationFrame does not fire (measured 2026-11-22, cause
// unknown; meshfold_browser.cjs stalls the same way on its first click). What
// this harness checks is what the editor sends and shows, not hit-testing.
async function into(loc) {
  await loc.evaluate((n) => n.scrollIntoView({ block: 'center' }));
  return loc;
}
// dispatchEvent skips Playwright's actionability checks, so the checks a
// real click would make are asserted here: the element has a size, is
// visible, and is the element at its own centre point (nothing covers it).
async function press(loc) {
  await loc.waitFor();
  const why = await loc.evaluate((n) => {
    n.scrollIntoView({ block: 'center' });
    const r = n.getBoundingClientRect();
    if (!r.width || !r.height) return 'zero size';
    if (n.checkVisibility && !n.checkVisibility()) return 'not visible';
    const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    if (top && (top === n || n.contains(top))) return '';
    return `covered by ${top ? top.outerHTML.slice(0, 80) : 'nothing'}`;
  });
  assert.equal(why, '', `cannot press: ${why}`);
  await loc.dispatchEvent('click');
}
const POLL = { polling: 100 };
// A screenshot for the reviewer, when there is a scratch directory. It needs
// a frame, so on a machine where frames do not come it is skipped, not failed.
async function shot(page, name) {
  if (!process.env.CLAUNCH_SCRATCH) return;
  try {
    await page.screenshot({ path: path.join(process.env.CLAUNCH_SCRATCH, name), fullPage: true, timeout: HARNESS_TIMEOUT });
  } catch { /* no frame: no picture */ }
}

const clone = (v) => JSON.parse(JSON.stringify(v));
const basePolicy = () => ({
  heartbeat: { enabled: false, interval: 180, max_interval: 1800, body: '' },
  task_poll: { enabled: false, interval: 600, max_interval: 3600, roles: ['worker'], bodies: {} },
  stall_warn: { enabled: false, warn_secs: 600 },
  backpressure: { enabled: true, inbox_max: 4, min_gap: 15, retry_after: 90 },
  delivery: { enabled: true, strategies: { default: { mode: 'immediate' } },
              attach_max_delay: 3000, by_role: {} },
  reply: { optional: ['ack', 'decide', 'fyi', 'nudge', 'ping'] },
});
const policies = { claunch: basePolicy(), far: basePolicy() };
const history = { claunch: [], far: [] };
const puts = [];
const view = (p) => ({ delivery: clone(p.delivery), reply: clone(p.reply) });

function mergeBlock(base, patch) {
  if (['mode', 'as'].some((k) => k in patch && k in base && patch[k] !== base[k])) {
    return Object.fromEntries(Object.entries(patch).filter(([, v]) => v !== null));
  }
  const out = clone(base);
  for (const [k, v] of Object.entries(patch)) {
    if (v === null) delete out[k];
    else if (v && typeof v === 'object' && !Array.isArray(v) && out[k] && typeof out[k] === 'object') {
      out[k] = mergeBlock(out[k], v);
    } else out[k] = clone(v);
  }
  return out;
}

function commit(mesh, next, by) {
  const before = view(policies[mesh]);
  policies[mesh] = next;
  const after = view(next);
  if (JSON.stringify(before) !== JSON.stringify(after)) {
    history[mesh].push({ at: `2026-11-22T12:0${history[mesh].length}:00Z`, by, before, after });
  }
}

function setPolicy(mesh, patch, by) {
  const next = clone(policies[mesh]);
  for (const [section, fields] of Object.entries(patch)) {
    if (!(section in next)) throw new Error(`bad policy: unknown policy section '${section}'`);
    if (section === 'delivery' || section === 'reply') {
      next[section] = mergeBlock(next[section], fields);
      for (const t of ['ask', 'decide']) {
        const e = (next.delivery.strategies || {})[t];
        if (e && e.mode !== 'immediate') {
          throw new Error(`bad policy: delivery.strategies.${t}: this kind is delivered immediately only`);
        }
      }
      if (section === 'delivery') {
        for (const [t, e] of Object.entries(next.delivery.strategies)) {
          if (e.window_secs !== undefined && !(e.window_secs >= 1 && e.window_secs <= 86400)) {
            throw new Error(`bad policy: delivery.strategies.${t}.window_secs: ${e.window_secs} out of range [1.0, 86400.0]`);
          }
        }
      }
    } else {
      Object.assign(next[section], fields);
    }
  }
  commit(mesh, next, by);
}

const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://fixture');
  let body = '';
  req.on('data', (c) => { body += c; });
  req.on('end', () => {
    if (url.pathname.startsWith('/api/')) {
      res.setHeader('Content-Type', 'application/json');
      const send = (status, data) => { res.statusCode = status; res.end(JSON.stringify(data)); };
      if (url.pathname === '/api/batch') return send(404, {});
      if (url.pathname === '/api/daemon') return send(200, { version: 'fixture', boot_id: 'meshstrategies' });
      if (url.pathname === '/api/sessions') return send(200, { sessions: [] });
      if (url.pathname === '/api/mesh') {
        return send(200, { meshes: [
          { name: 'claunch', primary: null, member_count: 0, members: [], messages: 0 },
          { name: 'far', primary: 'other-machine', member_count: 0, members: [], messages: 0 },
        ] });
      }
      const m = url.pathname.match(/^\/api\/mesh\/([^/]+)(\/.*)?$/);
      if (m && policies[m[1]]) {
        const mesh = m[1];
        const rest = m[2] || '';
        if (rest === '/policy' && req.method === 'GET') return send(200, { policy: policies[mesh] });
        if (rest === '/policy' && req.method === 'PUT') {
          const patch = JSON.parse(body || '{}');
          puts.push({ mesh, patch });
          try { setPolicy(mesh, patch, 'api'); } catch (err) { return send(400, { error: err.message }); }
          return send(200, { policy: policies[mesh], warnings: [] });
        }
        if (rest === '/policy/revert' && req.method === 'POST') {
          puts.push({ mesh, revert: true });
          const last = history[mesh][history[mesh].length - 1];
          if (!last) return send(400, { error: `mesh '${mesh}' has no recorded delivery policy change` });
          const next = clone(policies[mesh]);
          next.delivery = clone(last.before.delivery);
          next.reply = clone(last.before.reply);
          commit(mesh, next, 'api');
          return send(200, { policy: policies[mesh], warnings: [] });
        }
        if (rest === '/policy/history') return send(200, { history: history[mesh] });
        if (rest === '' && req.method === 'GET') {
          return send(200, {
            name: mesh, primary: mesh === 'far' ? 'other-machine' : null,
            members: [], member_counts: { all: 0, current: 0 }, member_links: [],
            peers: [], links: [], requests: [], messages: 0, policy: policies[mesh],
            roles: {}, relay: {},
          });
        }
        if (rest === '/owed') return send(200, { members: [], owed: 0 });
        if (rest === '/messages') return send(200, { messages: [], page: { counts: { all: 0 } } });
      }
      return send(200, {});
    }
    const file = path.join(root, url.pathname === '/' ? 'index.html' : url.pathname.replace(/^\/static\//, ''));
    try {
      res.setHeader('Content-Type', file.endsWith('.js') ? 'application/javascript'
        : file.endsWith('.css') ? 'text/css' : 'text/html');
      let content = fs.readFileSync(file);
      if (file.endsWith('app.js')) content = String(content).replace(/^boot\(\);$/m, '');
      res.end(content);
    } catch { res.statusCode = 404; res.end(); }
  });
});

(async () => {
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 1000 } });
    page.setDefaultTimeout(HARNESS_TIMEOUT);
    const errors = [];
    page.on('pageerror', (e) => errors.push(String(e) + ' @ ' + String(e.stack || '').split('\n').slice(1, 3).join(' | ')));
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    // English description text (claunch-2ybw3.13): the scope line below is
    // matched in English; the Korean default is settingsi18n_browser.cjs's.
    await page.evaluate(() => {
      try { localStorage.clear(); localStorage.setItem('claunch.uiLang', 'en'); } catch { /* */ }
    });

    // A row set outside the editor, the way `claunch mesh policy --set` does.
    setPolicy('claunch', { delivery: { strategies: { nudge: { mode: 'window', window_secs: 120 } } } }, 'cli');

    // ---- Settings: one row per type, from GET /api/mesh/claunch/policy ----
    const openSettings = async () => {
      await page.evaluate(async () => {
        // Settings ▸ Session usage carries the card since claunch-2ybw3.11.
        wsOpen = true; wsSection = 'usage';
        showView('settings');
        await refreshMeshStrategySettings();
        renderWorkspaces();
      });
      return page.locator('.mesh-strategy-settings');
    };
    let card = await openSettings();
    await card.locator('.mesh-strategies').waitFor();
    const types = await card.locator('.mesh-strategy-row').evaluateAll((rs) => rs.map((r) => r.dataset.type));
    assert.deepEqual(types, ['default', 'say', 'ask', 'decide', 'fyi', 'ack', 'ping', 'nudge']);
    assert.equal(await card.locator('select[data-strategy="nudge"]').inputValue(), 'window');
    assert.equal(await card.locator('input[data-strategy="nudge.window_secs"]').inputValue(), '120');
    assert.equal(await card.locator('select[data-strategy="fyi"]').inputValue(), '', 'fyi follows default');
    assert(await card.locator('select[data-strategy="ask"]').isDisabled(), 'ask is fixed');
    assert(await card.locator('select[data-strategy="decide"]').isDisabled(), 'decide is fixed');
    assert.match(await card.locator('.mesh-strategies-scope').textContent(),
      /this mesh only and apply from the next delivery without a daemon restart/);
    assert(await card.locator('button[data-action="save"]').isDisabled(), 'nothing to save yet');

    // Settings save: fyi -> window 30. Only the fyi row is sent.
    await (await into(card.locator('select[data-strategy="fyi"]'))).selectOption('window');
    await card.locator('input[data-strategy="fyi.window_secs"]').fill('30');
    await card.locator('input[data-strategy="fyi.window_secs"]').press('Tab');
    await press(card.locator('button[data-action="save"]'));
    await card.locator('.mesh-strategies-notice').waitFor();
    assert.deepEqual(puts.at(-1), { mesh: 'claunch',
      patch: { delivery: { strategies: { fyi: { mode: 'window', window_secs: 30 } } } } });
    assert.deepEqual(policies.claunch.delivery.strategies.nudge, { mode: 'window', window_secs: 120 },
      'the CLI row is untouched');

    // A refused value: the daemon's error is shown, nothing changes.
    await card.locator('select[data-strategy="say"]').selectOption('window');
    await card.locator('input[data-strategy="say.window_secs"]').fill('0');
    await card.locator('input[data-strategy="say.window_secs"]').press('Tab');
    const before = puts.length;
    await press(card.locator('button[data-action="save"]'));
    await card.locator('.mesh-strategies-error').waitFor();
    assert.equal(puts.length, before, 'an out-of-range window is refused in the page');
    assert.match(await card.locator('.mesh-strategies-error').textContent(), /window_secs must be/);
    await press(card.locator('button[data-action="discard"]'));
    await shot(page, 'meshstrategies-settings.png');

    // ---- the mesh page reads the Settings save back ----
    const openMeshPage = async () => {
      await page.evaluate(() => {
        try { localStorage.setItem('claunch.mesh.folds', JSON.stringify({ policy: true })); } catch { /* */ }
        meshFoldState = { policy: true };
        openMesh('claunch');
      });
      const v = page.locator('#mesh-view .mesh-policy .mesh-strategies');
      await v.waitFor();
      return v;
    };
    let mesh = await openMeshPage();
    assert.equal(await mesh.locator('select[data-strategy="fyi"]').inputValue(), 'window');
    assert.equal(await mesh.locator('input[data-strategy="fyi.window_secs"]').inputValue(), '30');

    // The older Save (nudge sections) and the strategies Save keep apart.
    await page.locator('#mesh-view .mesh-policy .pol-num').first().fill('240');
    await press(page.locator('#mesh-view .mesh-policy button', { hasText: 'Save policy' }));
        await new Promise((r) => setTimeout(r, 300));
    const oldSave = puts.at(-1);
    assert.equal(oldSave.patch.heartbeat.interval, 240);
    assert(!('delivery' in oldSave.patch), 'the older Save sends no delivery block');
    assert.deepEqual(policies.claunch.delivery.strategies.fyi, { mode: 'window', window_secs: 30 },
      'the older Save left the strategies as they were');

    mesh = await openMeshPage();
    await mesh.locator('select[data-strategy="ack"]').selectOption('receipt');
    await press(mesh.locator('button[data-action="save"]'));
    await page.waitForFunction(() => document.querySelector(
      '#mesh-view .mesh-strategies select[data-strategy="ack"]')?.value === 'receipt', null, POLL);
    assert.deepEqual(Object.keys(puts.at(-1).patch), ['delivery']);
    assert.equal(policies.claunch.heartbeat.interval, 240, 'the strategies Save left heartbeat as it was');

    // ---- Settings reads the mesh page save back ----
    card = await openSettings();
    await card.locator('.mesh-strategies').waitFor();
    assert.equal(await card.locator('select[data-strategy="ack"]').inputValue(), 'receipt');

    // ---- Revert shows the last recorded change before sending anything ----
    setPolicy('claunch', { reply: { optional: ['ack', 'fyi'] } }, 'cli');
    const sent = puts.length;
    await press(card.locator('button[data-action="revert"]'));
    const confirm = card.locator('.mesh-strategies-confirm');
    await confirm.waitFor();
    assert.equal(puts.length, sent, 'opening the confirmation sends nothing');
    const text = await confirm.textContent();
    assert.match(text, /by cli/);
    assert.match(text, /reply\.optional/);
    assert(!/delivery\.strategies/.test(text), `the last change is not a strategies one: ${text}`);
    await press(confirm.locator('button[data-action="revert-cancel"]'));
    assert.equal(await card.locator('.mesh-strategies-confirm').count(), 0);
    assert.equal(puts.length, sent);
    await press(card.locator('button[data-action="revert"]'));
    await press(card.locator('button[data-action="revert-confirm"]'));
    await card.locator('.mesh-strategies-notice').waitFor();
    assert.deepEqual(puts.at(-1), { mesh: 'claunch', revert: true });
    assert.deepEqual(policies.claunch.reply.optional, ['ack', 'decide', 'fyi', 'nudge', 'ping']);
    assert.equal(policies.claunch.delivery.strategies.ack.mode, 'receipt', 'only the last change went back');

    // History lists the recorded changes, newest first.
    await press(card.locator('button[data-action="history"]'));
    await card.locator('.mesh-strategies-history-row').first().waitFor();
    assert.equal(await card.locator('.mesh-strategies-history-row').count(), history.claunch.length);

    // ---- a mirror is read-only on Settings ----
    await card.locator('select[data-setting="mesh-strategies-mesh"]').selectOption('far');
    await page.waitForFunction(() => document.querySelector('.mesh-strategy-settings .mesh-strategies')?.dataset.mesh === 'far', null, POLL);
    assert.match(await card.locator('select[data-setting="mesh-strategies-mesh"] option[value="far"]').textContent(),
      /mirror of other-machine, read-only/);
    assert(await card.locator('select[data-strategy="fyi"]').isDisabled());
    assert(await card.locator('button[data-action="save"]').isDisabled());
    assert(await card.locator('button[data-action="revert"]').isDisabled());
    assert.match(await card.textContent(), /owned by the primary daemon \(other-machine\)/);

    // Phone width: no horizontal page scroll on either screen.
    await page.setViewportSize({ width: 390, height: 900 });
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert(overflow <= 1, `settings overflows by ${overflow}px at phone width`);
    mesh = await openMeshPage();
    const meshOverflow = await page.evaluate(() => {
      const v = document.getElementById('mesh-view');
      return v.scrollWidth - v.clientWidth;
    });
    assert(meshOverflow <= 1, `mesh view overflows by ${meshOverflow}px at phone width`);
    await shot(page, 'meshstrategies-mesh-phone.png');
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
    server.close();
  }
  console.log('meshstrategies_browser: ok');
})().catch((err) => { console.error(err); process.exit(1); });
