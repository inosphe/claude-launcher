/* Profile usage page (profile-usage.js): a usage read renders whatever way
   the answer came back, and its values read the way `claunch usage` prints
   them (claunch-f5w4x.1).

   What has to hold:
     no headers   -- an answer from /api/batch has no `headers`; the read
                     takes the cache facts from the body and does not throw
                     ("Cannot read properties of undefined (reading 'get')").
     out of batch -- the read asks api() not to batch it.
     headers      -- an answer with headers and no body facts still reads.
     format       -- reset as "resets in 2h16m", only windows with use or a
                     reset time (all when none has either).
     next read    -- a read sets the key's next periodic read from the body's
                     next_at; the countdown reads "next read in 14:03" and
                     "due" once passed; a key past it is read again,
                     automatically, on the next tick (claunch-f5w4x.3).
     chart        -- the 5h and 7d lines from the samples, clamped to 0-100,
                     split where two samples are more than two periods apart;
                     a window the table does not name draws nothing.
     dollars      -- samples with no 5h/7d window but dollar fields (a
                     Fireworks account, claunch-f5w4x.5) chart in dollars:
                     credit left and month spend, unclamped; a dollar window
                     is shown even at 0%; the axis tops out at a 1-2-5 step.
     disk         -- sizes read as B / KB / MB.
     api keys     -- an account's month split by API key (claunch-uqnek):
                     each key's label and share of the account total, and a
                     note when the account does not break spend down.
     key pool     -- a multi-key profile lists every key of its pool
                     (claunch-feb3f): the pooled card asks /api/usage/keys
                     alone (that answer carries the profile's own reading, so
                     one account is not read twice), each key row carries
                     that key's own windows and the current-key mark, a
                     failed key is that row's error, and every empty answer
                     says which one it is (unread, failed, unmeasurable, no
                     keys). */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const src = fs.readFileSync(
  path.join(__dirname, '../../src/claude_launcher/web/static/profile-usage.js'), 'utf8');

const calls = [];
let answer = null;
const ctx = vm.createContext({
  globalThis: {}, Date, Number, String, Math, Set, Map, Promise, Error, Object,
  setInterval: () => 0, clearInterval: () => {},
  document: { getElementById: () => null },
  api: async (p, opts) => { calls.push([p, opts]); return answer; },
});
ctx.globalThis = ctx;
vm.runInContext(src, ctx);
const T = ctx.ProfileUsagePage._test;

const row = { key: 'nc/anthropic/claude', profile: 'nc' };
const body = {
  key: 'nc/anthropic/claude', profile: 'nc', provider: 'anthropic', harness: 'claude',
  source: 'ratelimit-headers', windows: [], cached: true, updated_at: 1792650000,
};

(async () => {
  // The shape app.js batchResponse() hands back: no headers.
  answer = { ok: true, status: 200, batched: true, json: async () => body };
  await T.readUsage(row, false);
  let got = T.state.values.get(row.key);
  assert.strictEqual(got.error, '', `batched read failed: ${got.error}`);
  assert.strictEqual(got.cached, true);
  assert.strictEqual(got.updatedAt, 1792650000);
  assert.strictEqual(calls[0][0], '/api/usage?profile=nc&refresh=auto');
  assert.strictEqual(calls[0][1].noBatch, true);

  // A direct fetch from an older daemon: the facts only in the headers.
  const headers = { 'X-Usage-Cached': 'false', 'X-Usage-Updated-At': '1792650100' };
  const facts = T.readFacts({ headers: { get: (k) => headers[k] ?? null } }, {});
  assert.deepStrictEqual([facts.cached, facts.updatedAt], [false, 1792650100]);

  // Reset text under the page's unit rule (claunch-hz9ma): minutes, hours,
  // then days — the same rule the create form's readout uses.
  const now = Date.UTC(2026, 9, 22, 7, 0, 0);
  const at = (m) => new Date(now + m * 60000 + 30000);
  assert.strictEqual(T.resetText(at(136), now), 'resets in 2h16m');
  assert.strictEqual(T.resetText(at(5336), now), 'resets in 3d 16h');
  assert.strictEqual(T.resetText(at(25832), now), 'resets in 17d 22h');
  assert.strictEqual(T.resetText(at(42), now), 'resets in 42m');
  assert.strictEqual(T.resetText(new Date(now - 1000), now), 'resetting');

  // Windows as cli._print_usage picks them.
  const used = { name: 'five_hour', utilization: 2, resets_at: null };
  const reset = { name: 'seven_day', utilization: 0, resets_at: '2030-01-01T00:00:00Z' };
  const idle = { name: 'seven_day_opus', utilization: 0, resets_at: null };
  assert.deepStrictEqual(T.shownWindows([used, reset, idle]).map((w) => w.name),
    ['five_hour', 'seven_day']);
  assert.deepStrictEqual(T.shownWindows([idle]).map((w) => w.name), ['seven_day_opus']);
  // A reading with no percentage and no money carries a line instead, and is
  // shown rather than dropped (opengateway-local, claunch-firtc).
  const local = { name: 'today', utilization: 0, resets_at: null, detail: '2 req · in 1.4k' };
  assert.deepStrictEqual(T.shownWindows([idle, local]).map((w) => w.name), ['today']);
  // A window whose only content is the share the estimate could not price is
  // shown too (claunch-8jcu5.1.1).
  const unpricedOnly = { name: 'month', utilization: 0, resets_at: null, unpriced: '비용 미산정: …' };
  assert.deepStrictEqual(T.shownWindows([idle, unpricedOnly]).map((w) => w.name), ['month']);

  // The value cell holds a number; a sentence is the reader's own line and
  // goes to its own row (claunch-8jcu5.1.1). A sentence in the value column
  // took the whole auto column and squeezed the label beside it.
  assert.strictEqual(T.windowValueText({ name: 'today', utilization: 0, detail: '2 req' }), '');
  assert.strictEqual(T.windowDetailText({ name: 'today', utilization: 0, detail: '2 req' }), '2 req');
  assert.strictEqual(T.windowDetailText({ name: 'today', utilization: 0 }), '');
  assert.strictEqual(T.windowValueText({ name: 'five_hour', utilization: 12.34 }), '12.3%');
  assert.strictEqual(
    T.windowValueText({ name: 'credit', utilization: 0, used_dollars: 3 }), '$3.00');
  assert.strictEqual(T.windowValueText({ name: 'seven_day', utilization: 0 }), '0.0%');
  assert.strictEqual(T.windowValueText({ name: 'seven_day_opus' }), '—');
  // The unpriced share is its own row, and absent when the daemon sent none.
  assert.strictEqual(T.windowUnpricedText({ name: 'month', unpriced: '비용 미산정: …' }),
    '비용 미산정: …');
  assert.strictEqual(T.windowUnpricedText({ name: 'month' }), '');

  // The next periodic read rides in the body.
  answer = { ok: true, status: 200, json: async () => ({ ...body, next_at: 1792650900 }) };
  await T.readUsage(row, false);
  assert.strictEqual(T.state.nextAt.get(row.key), 1792650900);
  // A failed read waits one period.
  answer = { ok: false, status: 400, json: async () => ({ error: 'no login' }) };
  const before = Date.now() / 1000;
  await T.readUsage(row, true);
  const waited = T.state.nextAt.get(row.key) - before;
  assert.ok(waited >= T.state.period - 1 && waited <= T.state.period + 1, `waited ${waited}`);

  // Countdown text.
  assert.strictEqual(T.countdownText(1000 + 843, 1000 * 1000), 'next read in 14:03');
  assert.strictEqual(T.countdownText(1000 + 5, 1000 * 1000), 'next read in 0:05');
  assert.strictEqual(T.countdownText(999, 1000 * 1000), 'next read: due');
  assert.strictEqual(T.countdownText(undefined, 1000 * 1000), 'next read: due');

  // A key past its next read is read again (automatic) on the tick.
  T.state.open = true;
  T.state.targets = [{ ...row, supported: true }];
  T.state.nextAt.set(row.key, Date.now() / 1000 - 1);
  calls.length = 0;
  answer = { ok: true, status: 200, json: async () => ({ ...body, next_at: Date.now() / 1000 + 900 }) };
  T.tick();
  await new Promise((r) => setTimeout(r, 0));
  assert.deepStrictEqual(calls.map((c) => c[0]), ['/api/usage?profile=nc&refresh=auto']);
  T.tick();
  assert.strictEqual(calls.length, 1, 'a key inside its period is not read again');
  T.state.open = false;

  // Arrays built inside the vm context are another realm's: compare as JSON.
  const same = (a, b) => assert.strictEqual(JSON.stringify(a), JSON.stringify(b));
  // Chart series.
  const sample = (at, five, seven) => ({ at, windows: [
    { name: 'five_hour', utilization: five }, { name: 'seven_day', utilization: seven },
    { name: 'seven_day_opus', utilization: 1 }] });
  const series = T.chartSeries([sample(0, 2, 50), sample(900, 120, 51), sample(900 * 5, 3, 52)], 900);
  same(series.map((s) => s.label), ['5h', '7d']);
  same(series[0].runs, [[[0, 2], [900, 100]], [[4500, 3]]]);
  assert.strictEqual(series[1].runs.length, 2);
  same(T.chartSeries([{ at: 0, windows: [{ name: 'primary', utilization: 4 }] }], 900), []);
  // OpenCode Go: 5h, calendar week and plan month on the same percentage axis.
  const go = T.chartSeries([{ at: 0, windows: [
    { name: 'five_hour', utilization: 41 }, { name: 'weekly', utilization: 17 },
    { name: 'monthly', utilization: 8 }] }], 900);
  same(go.map((s) => s.label), ['5h', 'week', 'month']);
  same(go[2].runs, [[[0, 8]]]);

  // Dollar charts.
  const fw = (at, spend, left) => ({ at, windows: [
    { name: 'monthly_spend', utilization: 0, used_dollars: spend },
    { name: 'credit', utilization: 10, used_dollars: 50, limit_dollars: 500, remaining_dollars: left }] });
  let plan = T.chartPlan([fw(0, 240, 260), fw(900, 247.84, 252.16)], 900);
  assert.strictEqual(plan.unit, 'usd');
  same(plan.series.map((s) => s.label), ['credit left', 'month spend']);
  same(plan.series[0].runs, [[[0, 260], [900, 252.16]]]);
  same(plan.series[1].runs, [[[0, 240], [900, 247.84]]]);
  assert.strictEqual(T.chartPlan([sample(0, 2, 50)], 900).unit, 'pct');
  // Without a credit entry only the spend line is drawn; null is no point.
  plan = T.chartPlan([{ at: 0, windows: [
    { name: 'monthly_spend', utilization: 0, used_dollars: 3, remaining_dollars: null }] }], 900);
  same(plan.series.map((s) => s.name), ['monthly_spend']);
  assert.deepStrictEqual([T.niceMax(247.84), T.niceMax(1000), T.niceMax(0.3), T.niceMax(0)],
    [500, 1000, 0.5, 1]);
  const spend = { name: 'monthly_spend', utilization: 0, resets_at: null, used_dollars: 0 };
  assert.deepStrictEqual(T.shownWindows([used, spend]).map((w) => w.name),
    ['five_hour', 'monthly_spend']);

  // The crosshair's viewBox x under the cursor (claunch-4mi9b): a box of the
  // drawing's own ratio maps linearly; a box wider than the drawing (the svg
  // capped by max-height) centres it, so its edges land on 0 and W.
  assert.strictEqual(T.viewX(110, { left: 10, width: 640, height: 180 }, 640, 180), 100);
  const wide = { left: 10, width: 1000, height: 220 };
  const scale = 220 / 180, pad = (1000 - 640 * scale) / 2;
  assert.ok(Math.abs(T.viewX(10 + pad, wide, 640, 180)) < 1e-9);
  assert.ok(Math.abs(T.viewX(10 + pad + 640 * scale, wide, 640, 180) - 640) < 1e-9);
  assert.ok(Math.abs(T.viewX(10 + pad + 36 * scale, wide, 640, 180) - 36) < 1e-9);

  // The chart's own hover path puts the crosshair on the sample under the
  // cursor in a box wider than the drawing: the right end of the plot is
  // the last sample, a quarter in is the sample nearest that time. The
  // width-ratio mapping this replaced picked an earlier sample at the right
  // end and missed the quarter point (claunch-4mi9b).
  const made = [];
  const element = (tag) => {
    const el = {
      tag, attrs: {}, children: [], listeners: {}, style: {}, textContent: '',
      classList: { add() {}, remove() {} },
      setAttribute(k, v) { this.attrs[k] = String(v); },
      append(...kids) { this.children.push(...kids); },
      addEventListener(type, fn) { this.listeners[type] = fn; },
    };
    made.push(el);
    return el;
  };
  ctx.document = { getElementById: () => null, createElement: element,
    createElementNS: (ns, tag) => element(tag), createTextNode: (text) => ({ text }) };
  const hourly = Array.from({ length: 9 }, (_, i) => fw(i * 3600, 200 + i, 300 - i));
  T.state.period = 900;
  T.chart(hourly);
  const plot = made.find((el) => el.tag === 'svg');
  const cross = made.find((el) => el.attrs.class === 'pu-cross');
  const hit = made.find((el) => el.tag === 'rect');
  // The same 1000x220 box as above: the drawing is scaled and centred.
  plot.getBoundingClientRect = () => wide;
  const L = 36, R = 34, W = 640;
  const hover = (vx) => {
    hit.listeners.mousemove({ clientX: wide.left + pad + vx * scale });
    return Number(cross.attrs.x1);
  };
  assert.ok(Math.abs(hover(W - R - 0.5) - (W - R)) < 1e-6, 'right end: last sample');
  const quarter = L + (W - L - R) / 4;
  assert.ok(Math.abs(hover(quarter) - quarter) < 1e-6, 'a quarter in: the sample at 2h');

  // API keys of one account (claunch-uqnek): a Fireworks account several
  // keys share reports one total whichever key asks, so the card splits it.
  // The label is the local profile that holds the key when the daemon can
  // tell, the console's own name next, the key id last; the share is against
  // the account's month, and an answer with no breakdown says so instead of
  // drawing nothing.
  const split = T.keyRows({ data: { source: 'fireworks-billing', windows: [
    { name: 'monthly_spend', utilization: 0, used_dollars: 5.97 }],
    api_keys: [
      { key_id: 'key_b', label: 'ds4-kdj', used_dollars: 3.44 },
      { key_id: 'key_a', label: 'ds4', used_dollars: 2.53 },
      { key_id: 'key_c', used_dollars: 0 }] } });
  const rows = split.children.slice(1);
  same(rows.map((el) => el.children[0].textContent), ['ds4-kdj', 'ds4', 'key_c']);
  same(rows.map((el) => el.children.find((c) => c.tag === 'small').textContent),
    ["58% of the account's month", "42% of the account's month",
     "0% of the account's month"]);
  assert.strictEqual(rows[2].children[1].textContent, '$0.00');
  const bare = T.keyRows({ data: { windows: [], api_keys: [] } });
  assert.strictEqual(bare.children.length, 1);
  assert.ok(bare.children[0].textContent.includes('did not break its spend down by API key'));
  // The daemon words the reason when it has one (claunch-uqnek.1): an empty
  // month, unreadable keys and an account that does not rate keys are three
  // answers, and the card shows the daemon's sentence rather than one of its
  // own. The sentence above is the fallback for an older daemon.
  const emptyMonth = T.keyRows({ data: { source: 'fireworks-billing', windows: [], api_keys: [],
    api_keys_note: 'No spend this month yet, so there is nothing to break down by API key.' } });
  assert.strictEqual(emptyMonth.children[0].textContent,
    'No spend this month yet, so there is nothing to break down by API key.');
  const unread = T.keyRows({ data: { source: 'fireworks-billing', windows: [], api_keys: [],
    api_keys_note: "The account's key-by-key spend could not be read; only the account total is shown." } });
  assert.ok(unread.children[0].textContent.includes('could not be read'));

  // Every key of a multi-key profile (claunch-feb3f): the pooled card asks
  // /api/usage/keys alone — that answer carries both the pool and the
  // profile's own reading (`usage`), so asking /api/usage beside it would
  // read the same account twice — and a profile without a pool asks nothing
  // more (the reads above count one call each).
  const pooled = { ...row, key: 'oc/opencode/opencode-go', profile: 'oc', pooled: true };
  calls.length = 0;
  answer = { ok: true, status: 200, json: async () => ({
    profile: 'oc', pooled: true, keys: [],
    usage: { source: 'opencode-go', windows: [{ name: 'five_hour', utilization: 42 }],
      cached: false, updated_at: 1792650200, next_at: 1792651100 } }) };
  await T.readUsage(pooled, false);
  same(calls.map((c) => c[0]), ['/api/usage/keys?profile=oc&refresh=auto']);
  assert.strictEqual(calls[0][1].noBatch, true);
  assert.strictEqual(T.state.values.get(pooled.key).data.source, 'opencode-go');
  assert.strictEqual(T.state.values.get(pooled.key).updatedAt, 1792650200);
  assert.strictEqual(T.state.nextAt.get(pooled.key), 1792651100);
  // A pool read that fails takes the card's reading with it (one request
  // carried both), and the card says why.
  answer = { ok: false, status: 409, json: async () => ({ error: 'cannot read key pool: bad json' }) };
  await T.readKeyPool(pooled, '&refresh=manual');
  assert.strictEqual(T.state.keyPools.get(pooled.key).error, 'cannot read key pool: bad json');
  assert.strictEqual(T.state.values.get(pooled.key).error, 'cannot read key pool: bad json');
  // A pool that answered without a reading for the account keeps the keys and
  // shows the daemon's reason above them.
  answer = { ok: true, status: 200, json: async () => ({
    profile: 'oc', pooled: true, keys: [], usage: null, usage_error: 'no login' }) };
  await T.readKeyPool(pooled, '&refresh=auto');
  assert.strictEqual(T.state.keyPools.get(pooled.key).error, '');
  assert.strictEqual(T.state.values.get(pooled.key).error, 'no login');

  // The pool's rows: the label (the mask when it has none), the key's own
  // windows, the current-key mark, and one failing key that does not blank
  // the others.
  const poolOf = (keys, unmeasurable) => ({
    data: { profile: 'oc', pooled: true, unmeasurable: unmeasurable || null, keys }, error: '' });
  const two = T.keyPoolRows(poolOf([
    { id: 'k-79fde7', label: '', masked: 'oc_s…BUEB', current: true,
      usage: { windows: [
        { name: 'five_hour', utilization: 41.2 },
        { name: 'weekly', utilization: 17 },
        { name: 'monthly', utilization: 8 }] } },
    { id: 'k-842cc4', label: 'gmail-inosphe2-nc', masked: 'oc_s…-igh', current: false,
      usage: { error: 'OpenCode rejected the API key (401)' } },
  ]), false);
  assert.strictEqual(two.children[0].textContent, "All 2 keys in this profile's pool");
  const keyLines = two.children.slice(1);
  same(keyLines.map((el) => el.children[0].textContent), ['oc_s…BUEB', 'gmail-inosphe2-nc']);
  assert.strictEqual(keyLines[0].children[1].textContent, '5h 41.2% · week 17.0% · month 8.0%');
  assert.strictEqual(keyLines[1].children[1].textContent, 'usage: OpenCode rejected the API key (401)');
  assert.ok(keyLines[0].children[2].textContent.includes('current'));
  assert.strictEqual(keyLines[0].children.length, 4, 'the key at 41% draws its bar');
  assert.strictEqual(keyLines[1].children.length, 3, 'a failed key draws no bar');
  assert.strictEqual(T.keyWindowText({ name: 'monthly_spend', utilization: 0, used_dollars: 5.97 }),
    'month spend $5.97');
  assert.strictEqual(T.keyWindowText({ name: 'today', utilization: 0, detail: '2 req · in 1.4k' }),
    'today 2 req · in 1.4k');
  // Every way the block can have nothing to list says which one it is.
  assert.ok(T.keyPoolRows(null, true).children[0].textContent.includes('Reading every key'));
  assert.ok(T.keyPoolRows(null, false).children[0].textContent.includes('has not been read yet'));
  assert.ok(T.keyPoolRows({ data: null, error: 'HTTP 409' }, false).children[0].textContent
    .includes('could not be read: HTTP 409'));
  assert.ok(T.keyPoolRows(poolOf([], 'the usage reader belongs to the login'), false)
    .children[0].textContent.includes('cannot be read: the usage reader belongs to the login'));
  assert.ok(T.keyPoolRows(poolOf([]), false).children[0].textContent.includes('no keys in its pool'));

  // The card() wiring: a pooled row draws the pool under its reading, and a
  // Fireworks reading keeps the account's month split by API key. The daemon
  // used to rebuild the preview body without api_keys/api_keys_note, so the
  // card told a Fireworks account it had not broken its spend down
  // (claunch-feb3f review).
  const cardRow = { key: 'fw/fireworks-billing', profile: 'fw',
    provider: 'fireworks', harness: 'claude', pooled: true };
  T.state.values.set(cardRow.key, { data: {
    source: 'fireworks-billing',
    windows: [{ name: 'monthly_spend', utilization: 0, used_dollars: 5.97 }],
    api_keys: [{ key_id: 'key_a', label: 'ds4', used_dollars: 5.97 }],
  }, cached: false, updatedAt: 1792650200, error: '' });
  T.state.keyPools.set(cardRow.key, poolOf([
    { id: 'k-1', label: 'main', masked: 'fw_…AB12', current: true,
      usage: { windows: [{ name: 'monthly_spend', utilization: 0, used_dollars: 5.97 }] } }]));
  const texts = (el) => [el.textContent].concat(...el.children.map(texts));
  const shown = texts(T.card(cardRow)).join('\n');
  assert.ok(shown.includes('This month by API key'), 'the card keeps the API-key split');
  assert.ok(!shown.includes('did not break its spend down'), 'the card does not deny the split');
  assert.ok(shown.includes("All 1 key in this profile's pool"), 'the card draws the pool rows');

  T.state.profileSeries = { currency: '$', profiles: { fw: { points: [
    { day: '2026-10-21', input: 10, cache_read: 20, cache_write: 3, output: 4,
      cost: 0.5, priced_tokens: 37, unpriced_tokens: 0 },
    { day: '2026-10-22', input: 5, cache_read: 0, cache_write: 0, output: 2,
      cost: 0, priced_tokens: 0, unpriced_tokens: 7 },
  ] } } };
  T.state.histories.set(cardRow.key, { range: 'All', data: { samples: [] } });
  const recorded = texts(T.card({ ...cardRow, supported: false })).join('\n');
  assert.ok(recorded.includes('read: 15'));
  assert.ok(recorded.includes('cached read: 20'));
  assert.ok(recorded.includes('unpriced tokens: 7'));
  assert.ok(recorded.includes('$0.50'));
  const combined = T.card({ ...cardRow, supported: false });
  const descendants = (el) => [el].concat(...el.children.map(descendants));
  const elements = descendants(combined);
  const charts = elements.filter((el) => el.tag === 'svg');
  assert.strictEqual(charts.length, 1, 'tokens and cost use the same chart');
  assert.strictEqual(elements.filter((el) => el.tag === 'polyline').length, 1);
  const labels = elements.filter((el) => el.tag === 'text').map((el) => el.textContent);
  assert.ok(labels.includes('Tokens') && labels.includes('Cost ($)'));
  assert.ok(labels.includes('2026-10-21') && labels.includes('2026-10-22'));
  assert.ok(labels.includes('$0.50'), 'cost axis is labelled in currency');
  assert.ok(texts(combined).join('\n').includes('estimated cost ($)'), 'cost legend names its unit');

  // Billing history and recorded usage share the SVG, the calendar axis and
  // the same dollar scale, even when provider spend is much larger.
  const spendAt = Date.parse('2026-10-21T00:00:00Z') / 1000;
  T.state.histories.set(cardRow.key, { range: 'All', data: { samples: [
    { at: spendAt, windows: [{ name: 'monthly_spend', used_dollars: 100 }] },
    { at: spendAt + 900, windows: [{ name: 'monthly_spend', used_dollars: 200 }] },
  ] } });
  const all = descendants(T.card(cardRow));
  const allCharts = all.filter((el) => el.tag === 'svg');
  assert.strictEqual(allCharts.length, 1, 'three series share one chart');
  const lines = all.filter((el) => el.tag === 'polyline');
  assert.strictEqual(lines.length, 2, 'estimated and provider costs are separate lines');
  assert.ok(texts(T.card(cardRow)).join('\n').includes('provider month spend ($)'));
  assert.ok(all.filter((el) => el.tag === 'text').some((el) => el.textContent === '$200.00'));
  const estimated = lines.find((el) => el.attrs.stroke === '#e34c62');
  const spendLine = lines.find((el) => el.attrs.stroke === '#a16207');
  assert.ok(estimated && spendLine);
  const estimatedY = Number(estimated.attrs.points.split(' ')[0].split(',')[1]);
  const spendY = Number(spendLine.attrs.points.split(' ')[1].split(',')[1]);
  assert.ok(estimatedY > 190 && spendY === 25, 'both cost lines use the same dollar axis');
  T.state.profileSeries = { currency: '$', profiles: {} };
  const billingOnly = descendants(T.card(cardRow));
  assert.strictEqual(billingOnly.filter((el) => el.tag === 'svg').length, 1,
    'provider spend remains visible without recorded tokens');
  assert.ok(texts(T.card(cardRow)).join('\n').includes('estimated cost: unavailable'));

  // Range selection affects both daily token totals and provider history in
  // the one SVG; percentage and currency keep distinct axes and legends.
  const rangeNow = Date.now();
  const utcDay = (offset) => new Date(rangeNow - offset * 86400000).toISOString().slice(0, 10);
  T.state.profileSeries = { currency: '$', profiles: { fw: { points: [
    { day: utcDay(10), input: 100, cost: 5, priced_tokens: 100 },
    { day: utcDay(0), input: 7, cost: 1, priced_tokens: 7 },
  ] } } };
  T.state.histories.set(cardRow.key, { range: '7d', data: { samples: [
    { at: rangeNow / 1000 - 3600, windows: [
      { name: 'seven_day', utilization: 42 },
      { name: 'monthly_spend', used_dollars: 20 },
    ] },
  ] } });
  const ranged = T.card(cardRow);
  const rangedEls = descendants(ranged);
  assert.strictEqual(rangedEls.filter((el) => el.tag === 'svg').length, 1);
  const rangedText = texts(ranged).join('\n');
  assert.ok(rangedText.includes('read: 7') && !rangedText.includes('read: 107'));
  assert.ok(rangedText.includes('7d (%)') && rangedText.includes('provider month spend ($)'));
  assert.ok(rangedEls.some((el) => el.tag === 'text' && el.textContent === 'Usage (%)'));
  const percentPoint = rangedEls.find((el) => el.tag === 'circle' && el.attrs.fill === '#7c3aed');
  assert.ok(percentPoint, 'usage percentage appears in the unified chart');
  assert.ok(Math.abs(Number(percentPoint.attrs.cy) - (195 - 0.42 * 170)) < 1e-6,
    'usage percentage is plotted against the 0–100% axis');
  assert.ok(rangedEls.some((el) => el.tag === 'button' && el.textContent === '1d'));
  T.state.histories.set(cardRow.key, { range: 'All', data: { samples: [] } });
  assert.ok(texts(T.card(cardRow)).join('\n').includes('read: 107'));
  const unsupportedCard = T.card({ ...cardRow, supported: false });
  descendants(unsupportedCard).find((el) => el.tag === 'button' && el.textContent === '7d').listeners.click();
  assert.strictEqual(T.state.histories.get(cardRow.key).range, '7d');
  assert.ok(texts(T.card({ ...cardRow, supported: false })).join('\n').includes('read: 7'));

  // Sizes.
  assert.deepStrictEqual([T.sizeText(512), T.sizeText(2048), T.sizeText(3 * 1024 ** 2)],
    ['512 B', '2.0 KB', '3.0 MB']);

  console.log('profileusage_check: ok');
})().catch((err) => { console.error(err); process.exit(1); });
