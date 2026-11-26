/* Delivery presets (claunch-trh9f.6) in a browser: the performance / eco
   buttons on the three places delivery is edited — Settings ▸ Session usage
   "Daemon notice delivery", the same tab's "Mesh delivery strategies" card,
   and the mesh page's Delivery policy section.

   The fixture daemon holds one notice_delivery block and one policy per mesh
   and answers POST .../preset like daemon/api.py: dry_run writes nothing and
   answers the rows that would change, an apply replaces the table, records
   the change in the history and answers which preset the block now equals
   ("custom" when none). The notice route refuses an `expect` that differs
   from the held block with 409, as the real one does.

   What is checked:
   - each place shows a badge naming the preset its values equal, or
     "custom";
   - pressing a preset sends a dry run only and shows the rows it would
     change; Cancel sends nothing more; Apply sends the write (the notice one
     with `expect` = the block the page showed) and the badge follows;
   - a preset pressed while the card has unsaved edits is refused in the
     page, nothing sent;
   - a mesh apply answered 409 (another writer changed the block) writes
     nothing, reads the policy again and shows it, keeps it across a
     re-render of the Settings card, and a second press applies with the
     block read again as `expect` (claunch-trh9f.6.2.2);
   - the mesh page reads the preset applied on Settings back, and the other
     way round;
   - a mirror mesh's preset buttons are disabled;
   - no horizontal page scroll at phone width. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require('./harness_timeout.cjs');
const root = path.join(__dirname, '../../src/claude_launcher/web/static');

// Clicks are dispatched (meshstrategies_browser.cjs: on this machine's
// headless Chromium requestAnimationFrame may not fire, cause unknown); the
// checks a real click makes are asserted here.
async function press(loc) {
  await loc.waitFor();
  const why = await loc.evaluate((n) => {
    n.scrollIntoView({ block: 'center' });
    const r = n.getBoundingClientRect();
    if (!r.width || !r.height) return 'zero size';
    if (n.disabled) return 'disabled';
    const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    if (top && (top === n || n.contains(top))) return '';
    return `covered by ${top ? top.outerHTML.slice(0, 80) : 'nothing'}`;
  });
  assert.equal(why, '', `cannot press: ${why}`);
  await loc.dispatchEvent('click');
}
const POLL = { polling: 100 };

const clone = (v) => JSON.parse(JSON.stringify(v));
// delivery_strategy.ECO_BACKOFF / MESH_PRESETS / NOTICE_PRESETS.
const BACKOFF = { base: 600, factor: 2, max: 3000 };
const MESH_PRESETS = {
  performance: { default: { mode: 'immediate' }, ack: { mode: 'receipt' } },
  eco: { default: { mode: 'immediate' }, fyi: { mode: 'window', window_secs: 300 }, ack: { mode: 'receipt' } },
};
const NOTICE_PRESETS = {
  performance: { default: { mode: 'immediate' } },
  eco: { default: { mode: 'immediate' }, cflow_watch: { mode: 'attach' },
         cflow2_renudge: { mode: 'immediate', backoff: BACKOFF },
         session_reminder: { mode: 'immediate', backoff: BACKOFF } },
};
const MESH_TYPES = ['say', 'ask', 'decide', 'fyi', 'ack', 'ping', 'nudge'];
const NOTICE_KINDS = ['session_resume', 'session_reminder', 'cflow2_renudge', 'cflow_watch', 'timer'];
const eff = (t, k) => JSON.stringify(t[k] || t.default || { mode: 'immediate' });
const keysOf = (a, b, known) => [...new Set(['default', ...known, ...Object.keys(a), ...Object.keys(b)])].sort();
const changes = (a, b, known) => keysOf(a, b, known).filter((k) => eff(a, k) !== eff(b, k))
  .map((k) => ({ key: k, before: JSON.parse(eff(a, k)), after: JSON.parse(eff(b, k)) }));
const matchOf = (table, presets, known) => {
  for (const name of ['performance', 'eco']) {
    if (!changes(table, presets[name], known).length) return name;
  }
  return 'custom';
};

let notice = { enabled: true, kinds: { default: { mode: 'immediate' } }, attach_max_delay: 3000 };
const policies = {
  claunch: { delivery: { enabled: true, strategies: { default: { mode: 'immediate' } }, attach_max_delay: 3000, by_role: {} },
             reply: { optional: ['ack'] },
             heartbeat: { enabled: false, interval: 180, max_interval: 1800, body: '' },
             task_poll: { enabled: false, interval: 600, max_interval: 3600, roles: ['worker'], bodies: {} },
             stall_warn: { enabled: false, warn_secs: 600 },
             backpressure: { enabled: true, inbox_max: 4, min_gap: 15, retry_after: 90 } },
};
policies.far = clone(policies.claunch);
const calls = [];
const meshPreset = (m) => matchOf(policies[m].delivery.strategies, MESH_PRESETS, MESH_TYPES);
const noticeDoc = () => ({
  value: clone(notice), default: { enabled: true, kinds: { default: { mode: 'immediate' } }, attach_max_delay: 3000 },
  configured: true, error: '', warnings: [], strategies: ['immediate', 'window', 'attach', 'receipt', 'observe'],
  estimates: ['immediate', 'window', 'attach', 'receipt'], immediate_on_defaults: {}, live: true,
  kinds: ['default', ...NOTICE_KINDS].map((k) => ({ kind: k, header: '', module: '', forced: false,
    backoff: ['session_reminder', 'cflow2_renudge'].includes(k), applied: ['immediate', 'observe'] })),
  preset: matchOf(notice.kinds, NOTICE_PRESETS, NOTICE_KINDS), presets: clone(NOTICE_PRESETS),
});
const meshAnswer = (m, extra = {}) => ({ policy: policies[m], warnings: [], delivery_preset: meshPreset(m),
  delivery_presets: clone(MESH_PRESETS), ...extra });

const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://fixture');
  let body = '';
  req.on('data', (c) => { body += c; });
  req.on('end', () => {
    if (url.pathname.startsWith('/api/')) {
      res.setHeader('Content-Type', 'application/json');
      const send = (status, data) => { res.statusCode = status; res.end(JSON.stringify(data)); };
      const json = body ? JSON.parse(body) : {};
      if (url.pathname === '/api/batch') return send(404, {});
      if (url.pathname === '/api/daemon') return send(200, { version: 'fixture', boot_id: 'deliverypreset' });
      if (url.pathname === '/api/sessions') return send(200, { sessions: [] });
      if (url.pathname === '/api/notice-delivery') return send(200, noticeDoc());
      if (url.pathname === '/api/notice-delivery/history') return send(200, { history: [] });
      if (url.pathname === '/api/notice-delivery/preset') {
        calls.push({ path: url.pathname, body: json });
        const table = NOTICE_PRESETS[json.name];
        if (!table) return send(400, { error: `unknown preset '${json.name}'` });
        if (!json.dry_run && json.expect && JSON.stringify(json.expect) !== JSON.stringify(notice)) {
          return send(409, { error: 'notice_delivery changed since it was read; read it again', conflict: true, current: clone(notice) });
        }
        const after = { ...clone(notice), enabled: true, kinds: clone(table) };
        const applied = { preset: json.name, changes: changes(notice.kinds, after.kinds, NOTICE_KINDS), dry_run: !!json.dry_run };
        if (!json.dry_run) notice = after;
        return send(200, { ...noticeDoc(), applied });
      }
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
        if (rest === '/policy' && req.method === 'GET') return send(200, meshAnswer(mesh));
        if (rest === '/policy/history') return send(200, { history: [] });
        if (rest === '/policy/preset') {
          calls.push({ path: url.pathname, body: json });
          const table = MESH_PRESETS[json.name];
          if (!table) return send(400, { error: `bad policy: unknown preset '${json.name}'` });
          if (!json.dry_run && json.expect && JSON.stringify(json.expect) !== JSON.stringify(policies[mesh].delivery)) {
            return send(409, { error: 'mesh delivery changed since it was read; nothing was written', conflict: true, current: clone(policies[mesh].delivery) });
          }
          const rows = changes(policies[mesh].delivery.strategies, table, MESH_TYPES);
          if (!json.dry_run) {
            policies[mesh].delivery = { ...policies[mesh].delivery, enabled: true, by_role: {}, strategies: clone(table) };
          }
          return send(200, meshAnswer(mesh, { changes: rows, dry_run: !!json.dry_run, applied_preset: json.name }));
        }
        if (rest === '' && req.method === 'GET') {
          return send(200, {
            name: mesh, primary: mesh === 'far' ? 'other-machine' : null,
            members: [], member_counts: { all: 0, current: 0 }, member_links: [],
            peers: [], links: [], requests: [], messages: 0, policy: policies[mesh],
            delivery_preset: meshPreset(mesh), roles: {}, relay: {},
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
    page.on('pageerror', (e) => errors.push(String(e)));
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    await page.evaluate(() => {
      try { localStorage.clear(); localStorage.setItem('claunch.uiLang', 'en'); } catch { /* */ }
    });

    const openSettings = async () => {
      await page.evaluate(async () => {
        wsOpen = true; wsSection = 'usage';
        showView('settings');
        await Promise.all([refreshNoticeDelivery(), refreshMeshStrategySettings()]);
        renderWorkspaces();
      });
      const view = page.locator('#ws-view');
      await view.locator('.notice-delivery .delivery-preset').waitFor();
      await view.locator('.mesh-strategy-settings .delivery-preset').waitFor();
      return view;
    };
    const badge = (scope) => scope.locator('.delivery-preset-badge').first().getAttribute('data-preset-badge');

    // ---- the notice card ----
    let view = await openSettings();
    let card = view.locator('.notice-delivery');
    assert.equal(await badge(card), 'performance');
    assert.match(await card.locator('.delivery-preset-badge').textContent(), /performance \(default\)/);
    let sent = calls.length;
    await press(card.locator('button[data-action="preset-eco"]'));
    await card.locator('.delivery-preset-confirm').waitFor();
    assert.deepEqual(calls.slice(sent).map((c) => c.body.dry_run), [true], 'pressing sends a dry run only');
    const lines = await card.locator('.delivery-preset-confirm li').allTextContents();
    assert.deepEqual(lines.map((l) => l.split(':')[0]), ['cflow2_renudge', 'cflow_watch', 'session_reminder']);
    assert.match(lines[0], /backoff 600×2≤3000/);
    assert.equal(notice.kinds.cflow_watch, undefined, 'the dry run wrote nothing');
    await press(card.locator('button[data-action="preset-cancel"]'));
    assert.equal(await card.locator('.delivery-preset-confirm').count(), 0);
    assert.equal(calls.length, sent + 1, 'Cancel sends nothing');

    await press(card.locator('button[data-action="preset-eco"]'));
    await card.locator('.delivery-preset-confirm').waitFor();
    const shown = (await page.evaluate(() => noticeDelivery.doc.value));
    await press(card.locator('button[data-action="preset-apply"]'));
    await page.waitForFunction(() => document.querySelector('.notice-delivery .delivery-preset-badge')?.dataset.presetBadge === 'eco', null, POLL);
    const apply = calls.at(-1);
    assert.equal(apply.body.dry_run, false);
    assert.deepEqual(apply.body.expect, shown, 'the apply carries the block the page showed');
    assert.deepEqual(notice.kinds.cflow_watch, { mode: 'attach' });
    card = view.locator('.notice-delivery');
    assert.match(await card.locator('.notice-delivery-notice').textContent(), /Applied eco/);

    // An unsaved edit blocks a preset in the page.
    await page.evaluate(() => { noticeDelivery.draft.timer = { mode: 'observe', as: 'window' }; renderWorkspaces(); });
    sent = calls.length;
    await press(view.locator('.notice-delivery button[data-action="preset-performance"]'));
    await view.locator('.notice-delivery-error').waitFor();
    assert.match(await view.locator('.notice-delivery-error').textContent(), /unsaved changes/);
    assert.equal(calls.length, sent, 'nothing sent with unsaved edits');
    await press(view.locator('.notice-delivery button[data-action="notice-discard"]'));

    // ---- the mesh card on Settings ----
    view = await openSettings();
    let mcard = view.locator('.mesh-strategy-settings');
    assert.equal(await badge(mcard), 'custom', 'the code default has no ack receipt');
    assert.match(await mcard.locator('.delivery-preset-badge').textContent(), /custom/);
    sent = calls.length;
    await press(mcard.locator('button[data-action="preset-eco"]'));
    await mcard.locator('.delivery-preset-confirm').waitFor();
    assert.deepEqual((await mcard.locator('.delivery-preset-confirm li').allTextContents()).map((l) => l.split(':')[0]),
      ['ack', 'fyi']);
    assert.equal(calls.length, sent + 1);
    const meshShown = clone(policies.claunch.delivery);
    await press(mcard.locator('button[data-action="preset-apply"]'));
    await page.waitForFunction(() => document.querySelector('.mesh-strategy-settings .delivery-preset-badge')?.dataset.presetBadge === 'eco', null, POLL);
    const meshApply = calls[calls.length - 1];
    assert.equal(meshApply.body.dry_run, false);
    assert.deepEqual(meshApply.body.expect, meshShown, 'the mesh apply carries the block the page showed (claunch-trh9f.6.2)');
    assert.deepEqual(policies.claunch.delivery.strategies.fyi, { mode: 'window', window_secs: 300 });
    assert.equal(await mcard.locator('select[data-strategy="fyi"]').inputValue(), 'window', 'the rows show the applied table');

    // ---- a 409 reads the policy again, and the retry carries the new block (claunch-trh9f.6.2.2) ----
    // Another writer (the CLI, another window) puts the performance table in
    // after this card read the eco one.
    const stale = clone(policies.claunch.delivery);
    policies.claunch.delivery = { ...clone(policies.claunch.delivery), strategies: clone(MESH_PRESETS.performance) };
    await press(mcard.locator('button[data-action="preset-eco"]'));
    await mcard.locator('.delivery-preset-confirm').waitFor();
    sent = calls.length;
    await press(mcard.locator('button[data-action="preset-apply"]'));
    await view.locator('.mesh-strategy-settings .mesh-strategies-error').waitFor();
    assert.equal(calls.length, sent + 1, 'one apply sent');
    assert.deepEqual(calls.at(-1).body.expect, stale, 'the refused apply carried the block the page had read');
    assert.deepEqual(policies.claunch.delivery.strategies, MESH_PRESETS.performance, 'the 409 wrote nothing');
    mcard = view.locator('.mesh-strategy-settings');
    assert.match(await mcard.locator('.mesh-strategies-error').textContent(), /changed after this screen read it/);
    assert.equal(await mcard.locator('.delivery-preset-confirm').count(), 0, 'the confirm box is closed');
    assert.equal(await badge(mcard), 'performance', 'the badge follows the block read again');
    assert.equal(await mcard.locator('select[data-strategy="fyi"]').inputValue(), '', 'the rows show the block read again (fyi follows default in performance)');
    // The Settings card rebuilds the editor from its own copy: it must hold
    // the block read again too, or a re-render puts the stale one back. A
    // plain re-render (no fetch): openSettings() would read the server again
    // and hide a stale copy.
    await page.evaluate(() => renderWorkspaces());
    mcard = view.locator('.mesh-strategy-settings');
    assert.equal(await badge(mcard), 'performance', 'a re-render keeps the block read again');
    // The retry is a plain second press: its expect is the current block and it is applied.
    await press(mcard.locator('button[data-action="preset-eco"]'));
    await mcard.locator('.delivery-preset-confirm').waitFor();
    const current = clone(policies.claunch.delivery);
    await press(mcard.locator('button[data-action="preset-apply"]'));
    await page.waitForFunction(() => document.querySelector('.mesh-strategy-settings .delivery-preset-badge')?.dataset.presetBadge === 'eco', null, POLL);
    assert.equal(calls.at(-1).body.dry_run, false);
    assert.deepEqual(calls.at(-1).body.expect, current, 'the retry carries the block read after the 409');
    assert.deepEqual(policies.claunch.delivery.strategies, MESH_PRESETS.eco, 'the retry is applied');
    assert.equal(await view.locator('.mesh-strategy-settings .mesh-strategies-error').count(), 0, 'the conflict line is gone after the retry');

    // ---- the mesh page reads it back and applies the other preset ----
    const openMeshPage = async () => {
      await page.evaluate(() => {
        try { localStorage.setItem('claunch.mesh.folds', JSON.stringify({ policy: true })); } catch { /* */ }
        meshFoldState = { policy: true };
        openMesh('claunch');
      });
      const v = page.locator('#mesh-view .mesh-policy .mesh-strategies');
      await v.locator('.delivery-preset').waitFor();
      return v;
    };
    let mesh = await openMeshPage();
    assert.equal(await badge(mesh), 'eco');
    await press(mesh.locator('button[data-action="preset-performance"]'));
    await mesh.locator('.delivery-preset-confirm').waitFor();
    await press(mesh.locator('button[data-action="preset-apply"]'));
    await page.waitForFunction(() => document.querySelector('#mesh-view .delivery-preset-badge')?.dataset.presetBadge === 'performance', null, POLL);
    assert.deepEqual(policies.claunch.delivery.strategies, MESH_PRESETS.performance);
    view = await openSettings();
    assert.equal(await badge(view.locator('.mesh-strategy-settings')), 'performance');

    // ---- a mirror: preset buttons disabled ----
    mcard = view.locator('.mesh-strategy-settings');
    await mcard.locator('select[data-setting="mesh-strategies-mesh"]').selectOption('far');
    await page.waitForFunction(() => document.querySelector('.mesh-strategy-settings .mesh-strategies')?.dataset.mesh === 'far', null, POLL);
    assert(await mcard.locator('button[data-action="preset-eco"]').isDisabled());
    assert(await mcard.locator('button[data-action="preset-performance"]').isDisabled());

    // Phone width: no horizontal page scroll.
    await page.setViewportSize({ width: 390, height: 900 });
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert(overflow <= 1, `settings overflows by ${overflow}px at phone width`);
    mesh = await openMeshPage();
    const meshOverflow = await page.evaluate(() => {
      const v = document.getElementById('mesh-view');
      return v.scrollWidth - v.clientWidth;
    });
    assert(meshOverflow <= 1, `mesh view overflows by ${meshOverflow}px at phone width`);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
    server.close();
  }
  console.log('deliverypreset_browser: ok');
})().catch((err) => { console.error(err); process.exit(1); });
