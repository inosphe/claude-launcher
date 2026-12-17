/* Settings ▸ Session usage (claunch-2ybw3.11) in a browser.

   The fixture daemon answers the routes the tab reads: /api/stats/delivery
   (a week's summary), /api/reduce-settings, /api/notice-delivery (+ history,
   revert) and the mesh routes the mesh strategies card reads. Its
   notice_delivery PUT behaves like daemon/api.py: the patch is merged over
   the block it holds (a null takes a key out, a changed mode replaces the
   entry), and an `expect` that differs from the held block is answered 409
   with the current block, writing nothing. `cli()` changes the held block
   the way `claunch daemon notice-delivery --set` does, between page reads.

   What is checked:
   - the tab renders the summary tables, the reduction card with the
     re-nudge row, one notice row per kind and the mesh strategies card;
     General keeps only a link to the tab;
   - every notice row says what it is now, its default, and that it applies
     without a restart; a forced kind cannot be changed;
   - a save sends only the changed row, with `expect` = the block the page
     showed; a row set from the CLI is not sent and stays; the page shows the
     answer it got back;
   - the CLI writes after the page read: the page's save is refused (409),
     the page says so, reads the block again (the CLI's value shows), keeps
     the unsaved choice, and the next save goes through with both values;
   - a value out of range is refused in the page, nothing sent;
   - the re-nudge interval saves through /api/reduce-settings; the cflow v2
     reply schema is a select row offering v2/v3, showing the default v2, and
     saving only its own key;
   - the thread tool and limit cards (claunch-2ybw3.16) sit between the
     reduction card and notice delivery, each row shows its current value,
     default, description and when a save applies, and a save sends only
     that key; General shows neither card;
   - no horizontal page scroll at phone width. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require('./harness_timeout.cjs');
const root = path.join(__dirname, '../../src/claude_launcher/web/static');

// Clicks are dispatched: on this machine's headless Chromium
// requestAnimationFrame does not fire (meshstrategies_browser.cjs, measured
// 2026-11-22, cause unknown), so Playwright's actionability wait stalls. The
// checks a real click makes are asserted here instead.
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
async function fill(loc, value) {
  await loc.evaluate((n, v) => {
    n.value = v;
    n.dispatchEvent(new Event('change', { bubbles: true }));
  }, value);
}
async function choose(loc, value) {
  await loc.evaluate((n, v) => {
    n.value = v;
    n.dispatchEvent(new Event('change', { bubbles: true }));
  }, value);
}
const POLL = { polling: 100 };
async function shot(page, name) {
  if (!process.env.CLAUNCH_SCRATCH) return;
  try {
    await page.screenshot({ path: path.join(process.env.CLAUNCH_SCRATCH, name), fullPage: true, timeout: HARNESS_TIMEOUT });
  } catch { /* no frame: no picture */ }
}

const clone = (v) => JSON.parse(JSON.stringify(v));
const DEFAULT_BLOCK = { enabled: true, kinds: { default: { mode: 'immediate' } }, attach_max_delay: 3000 };
const KINDS = [
  { kind: 'default', header: '', module: '', forced: false, backoff: false,
    applied: ['immediate', 'observe', 'attach'] },
  { kind: 'session_resume', header: '# claunch: session resume', module: 'daemon/resume.py',
    forced: false, backoff: false, applied: ['immediate', 'observe', 'attach'] },
  { kind: 'session_reminder', header: '# claunch session: reminder', module: 'daemon/session_reminder.py',
    forced: false, backoff: true, applied: ['immediate', 'observe'] },
  { kind: 'parent_gate', header: '# claunch cflow2: a run you parent is waiting on you',
    module: 'daemon/cflow_clock.py', forced: true, backoff: false, applied: ['immediate', 'observe'] },
  { kind: 'timer', header: '# claunch timer: scheduled message', module: 'daemon/agent_timers.py',
    forced: false, backoff: false, applied: ['immediate', 'observe'] },
];
let block = clone(DEFAULT_BLOCK);
const history = [];
const calls = [];
let gets = 0;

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
function write(next, by) {
  history.push({ at: `2026-11-23T03:0${history.length}:00Z`, by, before: clone(block), after: clone(next) });
  block = next;
}
function cli(patch) { write(mergeBlock(block, patch), 'cli'); }
const doc = () => ({
  value: clone(block), default: clone(DEFAULT_BLOCK), configured: true, error: '', warnings: [],
  kinds: KINDS, strategies: ['immediate', 'window', 'attach', 'receipt', 'observe'],
  estimates: ['immediate', 'window', 'attach', 'receipt'],
  immediate_on_defaults: { session_resume: ['ended'] }, live: true,
});

const REDUCE_DEFAULTS = {
  session_reminder_reduce: false, session_reminder_full_every: 8,
  flow_reply_reduce: false, flow_reply_full_every: 8, flow_reply_schema: 'v2',
  'compaction.hook': true, 'compaction.pty': true, 'compaction.ctxsize': true,
  'compaction.ctx_drop': 0.3, 'compaction.ctx_cooltime': 300, 'compaction.measure': false,
  cflow2_renudge_interval: 600,
  thread_reply_brief: true, thread_read_context: 5, thread_guest_tail: 10,
  thread_guest_unread: 50, thread_list_excerpt: 160,
  restart_wait_timeout: 1800, sessions_default_limit: 50,
};
const THREAD_KEYS = ['thread_reply_brief', 'thread_read_context', 'thread_guest_tail',
  'thread_guest_unread', 'thread_list_excerpt'];
const LIMIT_KEYS = ['restart_wait_timeout', 'sessions_default_limit'];
let reduce = clone(REDUCE_DEFAULTS);
const STATS = {
  deliveries: 12, unclassified: 0,
  strategies: { immediate: { deliveries: 10, turns: 10, messages: 10, fallback: 1, tokens_per_turn: 4200 },
                window: { deliveries: 2, turns: 2, messages: 5, fallback: 0, tokens_per_turn: null } },
  kinds: { session_reminder: { deliveries: 7, turns: 7, messages: 7, fallback: 0, tokens_per_turn: 3900 },
           'mesh:fyi': { deliveries: 5, turns: 5, messages: 8, fallback: 1, tokens_per_turn: 5100 } },
  observed: [], receipts: { blocks: 3, messages: 4, sessions: 1 },
  attached: { notices: 2, carried: 2, cap_hits: 0, kinds: {} },
  transcripts: { read: 1, sessions: 1, cap: 40 }, config: { warnings: [] },
};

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
      if (url.pathname === '/api/daemon') return send(200, { version: 'fixture', boot_id: 'sessionusage' });
      if (url.pathname === '/api/sessions') return send(200, { sessions: [] });
      if (url.pathname === '/api/stats/delivery') {
        calls.push({ path: url.pathname + url.search });
        return send(200, STATS);
      }
      if (url.pathname === '/api/reduce-settings') {
        if (req.method === 'PUT') {
          calls.push({ path: url.pathname, body: json });
          Object.assign(reduce, json.values);
        }
        return send(200, { values: reduce, defaults: REDUCE_DEFAULTS });
      }
      if (url.pathname === '/api/notice-delivery') {
        if (req.method === 'GET') { gets += 1; return send(200, doc()); }
        calls.push({ path: url.pathname, body: json });
        if (json.expect && JSON.stringify(json.expect) !== JSON.stringify(block)) {
          return send(409, { error: 'notice_delivery changed since it was read; read it again',
                             conflict: true, current: clone(block) });
        }
        const next = mergeBlock(block, json.patch || {});
        const range = (v) => v === undefined || (v >= 1 && v <= 86400);
        if (!range(next.attach_max_delay)) {
          return send(400, { error: 'notice_delivery.attach_max_delay out of range' });
        }
        write(next, 'web');
        return send(200, { ...doc(), saved_warnings: [] });
      }
      if (url.pathname === '/api/notice-delivery/history') return send(200, { history });
      if (url.pathname === '/api/notice-delivery/revert') {
        calls.push({ path: url.pathname, body: json });
        const last = history.at(-1);
        if (!last) return send(404, { error: 'no recorded notice_delivery change to revert' });
        write(clone(last.before), 'web');
        return send(200, doc());
      }
      if (url.pathname === '/api/mesh') {
        return send(200, { meshes: [{ name: 'claunch', primary: null, member_count: 0, members: [], messages: 0 }] });
      }
      if (url.pathname === '/api/mesh/claunch/policy') {
        return send(200, { policy: { delivery: { enabled: true, strategies: { default: { mode: 'immediate' } },
                                                 attach_max_delay: 3000, by_role: {} },
                                     reply: { optional: [] } } });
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
    await page.evaluate(() => {
      try { localStorage.clear(); localStorage.setItem('claunch.uiLang', 'en'); } catch { /* */ }
    });

    // A row set from the CLI before the page opens.
    cli({ kinds: { timer: { mode: 'observe', as: 'window', window_secs: 120 } } });

    const open = async (section) => {
      await page.evaluate(async (s) => {
        wsOpen = true; wsSection = s;
        showView('settings');
        if (s === 'usage') {
          await Promise.all([refreshReduceSettings(), refreshNoticeDelivery(),
                             refreshMeshStrategySettings(), refreshUsageDelivery()]);
        }
        renderWorkspaces();
      }, section);
      return page.locator('#ws-view');
    };

    // ---- General keeps a link only ----
    let view = await open('');
    assert.equal(await view.locator('.reduce-settings').count(), 0, 'the reduction card left General');
    assert.equal(await view.locator('.mesh-strategy-settings').count(), 0, 'the mesh card left General');
    assert.equal(await view.locator('.thread-tool-settings, .tool-limit-settings').count(), 0,
      'the thread and limit cards are not on General');
    assert.equal(await view.locator('a[data-action="usage-tab"]').getAttribute('href'), '#/settings/usage');
    assert.equal(await view.locator('.settings-tabs a[href="#/settings/usage"]').count(), 1);

    // ---- the tab ----
    view = await open('usage');
    const order = await view.locator('section.ws-add').evaluateAll((ss) => ss.map((s) => s.className));
    const idx = (cls) => order.findIndex((c) => c.split(' ').includes(cls));
    assert(idx('usage-delivery') >= 0 && idx('usage-delivery') < idx('reduce-settings')
      && idx('reduce-settings') < idx('notice-delivery') && idx('notice-delivery') < idx('mesh-strategy-settings'),
      `sections in order: ${order}`);
    assert(calls.some((c) => c.path === '/api/stats/delivery?window=week'), 'the summary reads a week');
    const strat = await view.locator('table[data-usage="strategies"] tr').allTextContents();
    assert.equal(strat.length, 3, 'header + two strategies');
    assert.match(strat[1], /immediate.*10.*10.*4\.20?k/);
    assert.match(await view.locator('.usage-delivery').textContent(), /3 ack blocks.*2 notices/);
    assert.equal(await view.locator('input[data-setting="cflow2_renudge_interval"]').inputValue(), '600');

    // ---- the thread tool and limit cards (claunch-2ybw3.16) ----
    assert(idx('reduce-settings') < idx('thread-tool-settings')
      && idx('thread-tool-settings') < idx('tool-limit-settings')
      && idx('tool-limit-settings') < idx('notice-delivery'), `cards in order: ${order}`);
    for (const [cls, keys] of [['thread-tool-settings', THREAD_KEYS], ['tool-limit-settings', LIMIT_KEYS]]) {
      const c = view.locator(`.${cls}`);
      assert.equal(await c.locator('.reduce-settings-row').count(), keys.length, `${cls}: one row per key`);
      for (const key of keys) {
        const row = c.locator('.reduce-settings-row').filter({ has: page.locator(`[data-setting="${key}"]`) });
        const text = await row.textContent();
        assert.match(text, /\(default /, `${key}: default shown: ${text}`);
        assert.match(await row.locator(`[data-applies="${key}"]`).textContent(), /^Applies: .*No restart\./,
          `${key}: when it applies`);
        assert(await row.locator('p.wf-note').first().textContent(), `${key}: a description`);
      }
    }
    assert.equal(await view.locator('input[data-setting="thread_read_context"]').inputValue(), '5');
    assert.equal(await view.locator('input[data-setting="thread_reply_brief"]').isChecked(), true);
    assert.equal(await view.locator('input[data-setting="restart_wait_timeout"]').inputValue(), '1800');
    assert.match(await view.locator('[data-applies="sessions_default_limit"]').textContent(),
      /next claunch sessions run/);
    await fill(view.locator('input[data-setting="thread_guest_unread"]'), '20');
    await press(view.locator('button[data-setting="thread_guest_unread"]'));
    await page.waitForFunction(() => document.querySelector('.thread-tool-settings')?.textContent.includes('Saved.'), null, POLL);
    let tput = calls.filter((c) => c.path === '/api/reduce-settings').at(-1);
    assert.deepEqual(tput.body, { values: { thread_guest_unread: 20 } });
    assert.equal(await view.locator('.reduce-settings:not(.thread-tool-settings)').filter({ hasText: 'Saved.' }).count(), 0,
      'the saved notice is on the thread card only');
    const before = calls.length;
    await fill(view.locator('input[data-setting="sessions_default_limit"]'), '-1');
    await press(view.locator('button[data-setting="sessions_default_limit"]'));
    await view.locator('.tool-limit-settings .error').waitFor();
    assert.equal(calls.length, before, 'an out-of-range limit is refused in the page');
    await press(view.locator('input[data-setting="thread_reply_brief"]'));
    await page.waitForFunction(() => document.querySelector('input[data-setting="thread_reply_brief"]')?.checked === false, null, POLL);
    tput = calls.filter((c) => c.path === '/api/reduce-settings').at(-1);
    assert.deepEqual(tput.body, { values: { thread_reply_brief: false } });

    const card = view.locator('.notice-delivery');
    const kinds = await card.locator('.notice-kind-row').evaluateAll((rs) => rs.map((r) => r.dataset.kind));
    assert.deepEqual(kinds, KINDS.map((k) => k.kind));
    for (const k of kinds) {
      const facts = await card.locator(`.notice-kind-row[data-kind="${k}"] .notice-kind-facts`).textContent();
      assert.match(facts, /now: .* · default: .* · applies without a restart/, `${k}: ${facts}`);
    }
    assert.match(await card.locator('.notice-kind-row[data-kind="timer"] .notice-kind-facts').textContent(),
      /now: observe as window 120s/);
    assert(await card.locator('select[data-notice="parent_gate"]').isDisabled(), 'a forced kind is fixed');
    assert(await card.locator('button[data-action="notice-save"]').isDisabled(), 'nothing to save yet');

    // ---- a save sends only the changed row, with expect ----
    const shown = clone(block);
    await choose(card.locator('select[data-notice="session_resume"]'), 'attach');
    await fill(card.locator('input[data-notice="session_resume.max_delay"]'), '900');
    await press(card.locator('button[data-action="notice-save"]'));
    await card.locator('.notice-delivery-notice').waitFor();
    let put = calls.filter((c) => c.path === '/api/notice-delivery').at(-1);
    assert.deepEqual(put.body.patch, { kinds: { session_resume: { mode: 'attach', max_delay: 900 } } });
    assert.deepEqual(put.body.expect, shown, 'expect is the block the page showed');
    assert.deepEqual(block.kinds.timer, { mode: 'observe', as: 'window', window_secs: 120 }, 'the CLI row stays');
    assert.match(await card.locator('.notice-kind-row[data-kind="session_resume"] .notice-kind-facts').textContent(),
      /now: attach max 900s/, 'the page shows the answer');

    // ---- the CLI writes after the page read: 409, read again, keep the draft ----
    cli({ attach_max_delay: 600 });
    await card.locator('input[data-notice="enabled"]').evaluate((n) => {
      n.checked = false;
      n.dispatchEvent(new Event('change', { bubbles: true }));
    });
    const getsBefore = gets;
    await press(card.locator('button[data-action="notice-save"]'));
    await card.locator('.notice-delivery-conflict').waitFor();
    assert.match(await card.locator('.notice-delivery-conflict').textContent(),
      /Not saved: the block changed after this screen read it.*read again/);
    assert(gets > getsBefore, 'the page read the block again');
    assert.equal(await card.locator('input[data-notice="attach_max_delay"]').inputValue(), '600',
      'the CLI value shows after the read');
    assert.equal(block.enabled, true, 'the refused save wrote nothing');
    assert.equal(await card.locator('input[data-notice="enabled"]').isChecked(), false, 'the draft is kept');
    await press(card.locator('button[data-action="notice-save"]'));
    await card.locator('.notice-delivery-notice').waitFor();
    put = calls.filter((c) => c.path === '/api/notice-delivery').at(-1);
    assert.deepEqual(put.body.patch, { enabled: false }, 'only the kept choice is sent');
    assert.equal(block.enabled, false);
    assert.equal(block.attach_max_delay, 600, 'the CLI value survived the page save');
    assert.equal(await card.locator('.notice-delivery-conflict').count(), 0);

    // ---- out of range: refused in the page ----
    const sent = calls.length;
    await fill(card.locator('input[data-notice="attach_max_delay"]'), '0');
    await press(card.locator('button[data-action="notice-save"]'));
    await card.locator('.notice-delivery-error').waitFor();
    assert.match(await card.locator('.notice-delivery-error').textContent(), /attach_max_delay must be/);
    assert.equal(calls.length, sent, 'nothing sent');
    await press(card.locator('button[data-action="notice-discard"]'));

    // ---- history and revert ----
    await press(card.locator('button[data-action="notice-history"]'));
    await card.locator('.notice-delivery-history .mesh-strategies-history-row').first().waitFor();
    assert.equal(await card.locator('.notice-delivery-history .mesh-strategies-history-row').count(),
      Math.min(history.length, 10));
    await press(card.locator('button[data-action="notice-revert"]'));
    await page.waitForFunction(() => document.querySelector('.notice-delivery input[data-notice="enabled"]')?.checked === true, null, POLL);
    assert.equal(block.enabled, true, 'revert put back the last change');

    // ---- the re-nudge interval ----
    await fill(view.locator('input[data-setting="cflow2_renudge_interval"]'), '900');
    await press(view.locator('button[data-setting="cflow2_renudge_interval"]'));
    await page.waitForFunction(() => document.querySelector('input[data-setting="cflow2_renudge_interval"]')?.value === '900', null, POLL);
    const rput = calls.filter((c) => c.path === '/api/reduce-settings').at(-1);
    assert.deepEqual(rput.body, { values: { cflow2_renudge_interval: 900 } });

    // ---- the cflow v2 reply schema select (claunch-kj99i.2) ----
    const schemaSelect = view.locator('select[data-setting="flow_reply_schema"]');
    const schemaRow = view.locator('.reduce-settings-row').filter({ has: schemaSelect });
    assert.equal(await schemaSelect.inputValue(), 'v2', 'the reply schema shows its saved value');
    assert.deepEqual(await schemaSelect.locator('option').evaluateAll((os) => os.map((o) => o.value)),
      ['v2', 'v3'], 'the reply schema offers v2 and v3');
    assert.match(await schemaRow.textContent(), /\(default v2\)/, 'the reply schema names its default');
    assert.match(await schemaRow.textContent(), /cflow v2 reply schema/, 'the reply schema row has a label');
    await choose(schemaSelect, 'v3');
    await page.waitForFunction(
      () => document.querySelector('select[data-setting="flow_reply_schema"]')?.value === 'v3', null, POLL);
    const sput = calls.filter((c) => c.path === '/api/reduce-settings').at(-1);
    assert.deepEqual(sput.body, { values: { flow_reply_schema: 'v3' } }, 'the select saves only its key');
    await shot(page, 'sessionusage-desktop.png');

    // ---- phone width ----
    await page.setViewportSize({ width: 390, height: 900 });
    await open('usage');
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert(overflow <= 1, `the tab overflows by ${overflow}px at phone width`);
    await shot(page, 'sessionusage-phone.png');
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
    server.close();
  }
  console.log('sessionusage_browser: ok');
})().catch((err) => { console.error(err); process.exit(1); });
