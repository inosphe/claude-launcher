/* A spawn request's Manual first screen (gds6-k3r4.1, gds6-k3r4.1.1).

   Pins: pressing Manual on a top-level request opens the New session tab with
   the Profile row standing on the ASKER's profile — not on the alphabetical
   first entry — and the Spawn child round trip keeps that answer. The box is
   opened on a page that already ran its boot restore, because that restore is
   what wrote the form's page-load values back over the row the opener hold had
   just answered (the defect this pins): boot() is cut out of app.js here, so
   the probe calls restoreNewFormDraft() the way boot does.

   Third case: a request whose own spec names a profile keeps THAT one — the
   request's word beats the opener's (claunch-130zs, claunch-8x6v2). */
const { chromium } = require('playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '../../src/claude_launcher/web/static');

const soon = () => new Date(Date.now() + 272000).toISOString();
// The profile list's first entry is `codex`: the answer a row lands on when
// nobody picked one, and the value the defect showed.
const PROFILE_OPTIONS = [
  { value: 'codex:codex', label: 'codex/codex', profile: 'codex', harness: 'codex', default: true, harness_available: true },
  { value: 'nc:claude', label: 'nc/claude', profile: 'nc', harness: 'claude', default: true, harness_available: true },
  { value: 'opencode:claude', label: 'opencode/claude', profile: 'opencode', harness: 'claude', default: true, harness_available: true },
];
const PROFILES = {
  profile_options: PROFILE_OPTIONS,
  profile_selectors: PROFILE_OPTIONS.map((o) => o.value),
  profiles: PROFILE_OPTIONS.map((o) => o.profile),
  profile_details: PROFILE_OPTIONS.map((o) => ({
    name: o.value, profile: o.profile, harness: o.harness, explicit: true, harness_available: true,
  })),
  compact_problems: {},
  reasoning_effort_choices: [],
};
// The session list carries the profile as the daemon publishes it: a selector
// (`<profile>:<harness>`), which is what spawnGateManual hands the form.
const SESSIONS = { sessions: [
  { name: 'ask1', status: 'idle', harness: 'claude', profile: 'opencode:claude', cwd: '/repo/alpha' },
] };
const askerProfile = (rec) => {
  const sel = document.getElementById('new-session');
  return { value: sel.profile.value, tab: sessionFormView().mode };
};
const rec = (spec, id = 'aaa111') => ({
  id, kind: 'spawn', scope: 'root', session: 'ask1', status: 'pending',
  reason: 'no running session does it', deadline: soon(), extensions: 0,
  spec, basis: { operator_name: 'Alpha', user_text: 'fix login' },
  requested_at: new Date().toISOString(),
});
const SPEC_NO_PROFILE = { task: 'Fix the login bug', workflow: 'improv-worker-v2', issue: 'alpha-7' };
const SPEC_OWN_PROFILE = { ...SPEC_NO_PROFILE, profile: 'nc' };

(async () => {
  const browser = await chromium.launch({
    headless: true,
    ...(process.env.PLAYWRIGHT_CHROMIUM_CHANNEL ? { channel: process.env.PLAYWRIGHT_CHROMIUM_CHANNEL } : {}),
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 1400 } });
    const errors = [];
    let request = rec(SPEC_NO_PROFILE);
    page.on('pageerror', (e) => errors.push(e.message));
    await page.route('http://manual.test/**', async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname.startsWith('/api/')) {
        if (url.pathname === '/api/spawn-requests') return route.fulfill({ json: { requests: [request] } });
        // Manual pauses the request and hands the form back to the page.
        if (/^\/api\/spawn-requests\/\w+\/manual$/.test(url.pathname)) {
          return route.fulfill({
            json: { ok: true, request: { ...request, status: 'manual', hold: 'manual' } },
          });
        }
        if (url.pathname === '/api/sessions') return route.fulfill({ json: SESSIONS });
        if (url.pathname === '/api/profiles') return route.fulfill({ json: PROFILES });
        return route.fulfill({ json: {} });
      }
      const name = url.pathname === '/' ? 'index.html' : url.pathname.replace('/static/', '');
      let content = fs.readFileSync(path.join(root, name));
      if (name === 'app.js') content = content.toString().replace(/^boot\(\);$/m, '');
      await route.fulfill({
        body: content,
        contentType: name.endsWith('.js') ? 'text/javascript'
          : name.endsWith('.css') ? 'text/css' : 'text/html',
      });
    });
    await page.goto('http://manual.test/');
    await page.evaluate(() => { window.batchable = () => false; });
    // boot() is cut out: fill the profile list and take the page-load snapshot
    // the way boot does, so the box opens on a form that has a "pristine"
    // state to be restored to.
    await page.evaluate(async () => {
      await refreshProfiles();
      await restoreNewFormDraft();
      if (!newFormPristine) throw new Error('the page-load snapshot was not taken');
      // The rail's poll, which is what puts the asker's record (and its
      // profile) in hand before the card's Manual reads it.
      await refreshSessions();
      if (!(sessionsCache || []).some((s) => s.name === 'ask1')) {
        throw new Error('the asker is not in the session cache');
      }
    });
    await page.evaluate(() => gateFirstLoadPrime('spawn', []));
    await page.evaluate(() => refreshSpawnGate());
    const card = page.locator('.notice.spawn-gate', { hasText: 'no running session does it' });
    await card.waitFor();
    await page.evaluate(() => new Promise((done) => {
      for (const t of document.querySelectorAll('.notice .notice-fold-toggle')) t.click();
      requestAnimationFrame(() => requestAnimationFrame(done));
    }));

    // 1. Manual's first screen stands on the asker's profile.
    await page.waitForTimeout(300);
    await card.locator('.gate-actions > button', { hasText: 'Manual' }).click();
    await page.waitForTimeout(500);
    const first = await page.evaluate(askerProfile);
    assert.equal(first.tab, 'new', 'Manual opens the New session tab');
    assert.equal(first.value, 'opencode',
      'the Profile row starts on the asker\'s profile, not on the list\'s first entry');

    // 2. The request's own rows are still on the form after that ride.
    const task = await page.evaluate(() => document.getElementById('new-session').task.value);
    assert.match(task, /Fix the login bug/, 'the request\'s task survives the opening');

    // 3. Spawn child and back: the row keeps the same answer.
    await page.evaluate(() => setSessionModalTab('spawn'));
    await page.waitForTimeout(300);
    const child = await page.evaluate(askerProfile);
    assert.equal(child.tab, 'spawn');
    assert.equal(child.value, '', 'the child tab stands on the inherit entry');
    await page.evaluate(() => setSessionModalTab('new'));
    await page.waitForTimeout(300);
    const back = await page.evaluate(askerProfile);
    assert.equal(back.value, 'opencode', 'the round trip keeps the asker\'s profile');

    // 4. A profile the request itself names beats the opener's.
    request = rec(SPEC_OWN_PROFILE, 'bbb222');
    await page.evaluate(() => sessionModalClose({ route: false }));
    await page.evaluate(() => refreshSpawnGate());
    await card.waitFor();
    await page.evaluate(() => new Promise((done) => {
      for (const t of document.querySelectorAll('.notice .notice-fold-toggle')) t.click();
      requestAnimationFrame(() => requestAnimationFrame(done));
    }));
    await page.waitForTimeout(300);
    await card.locator('.gate-actions > button', { hasText: 'Manual' }).click();
    await page.waitForTimeout(500);
    const own = await page.evaluate(askerProfile);
    assert.equal(own.value, 'nc', 'the request\'s own profile is the newer word');

    assert.deepEqual(errors, [], `page errors: ${errors.join(' | ')}`);
    console.log('spawnmanualfirst_browser: ok');
  } finally {
    await browser.close();
  }
})().catch((err) => { console.error('FAIL', err); process.exit(1); });
