/* A spawn request's Manual first screen (gds6-k3r4.1, gds6-k3r4.1.1,
   gds6-k3r4.1.3, gds6-k3r4.1.4).

   Pins: pressing Manual on a top-level request opens the New session tab with
   the Profile row standing on the ASKER's profile — not on the alphabetical
   first entry — and the Spawn child round trip keeps that answer. The box is
   opened on a page that already ran its boot restore, because that restore is
   what wrote the form's page-load values back over the row the opener hold had
   just answered (the defect this pins): boot() is cut out of app.js here, so
   the probe calls restoreNewFormDraft() the way boot does.

   Third case: a request whose own spec names a profile keeps THAT one — the
   request's word beats the opener's (claunch-130zs, claunch-8x6v2).

   Fourth case (gds6-k3r4.1.3): the page-load draft the browser remembered is
   NOT what a request-opened form starts on. The probe fills two rows the way
   an operator would, lets the boot restore remember them, then opens Manual:
   a row the request did not name has to come back to the value the page
   ships (claunch-130zs), so deleting the `restoreNewFormPristine()` call in
   openSessionModal turns this case red while the Profile row stays green.

   Fifth case (gds6-k3r4.1.4): with no session list at all the opener's profile
   cannot be known. The rule pinned here is the measured fallback — the row
   stands on the profile list's first entry (the form's own page-load value)
   and the request still opens on the New tab. */
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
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
// The draft an operator left behind in this browser: two rows filled by hand,
// neither of them the page-shipped answer.
const DRAFTED_ARGS = 'drafted-by-person';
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

/* One page, with boot() cut out of app.js and the given /api payloads. The
   caller drives the boot steps it needs (refreshProfiles, the draft restore,
   the asker's session) so each case can start from the state it pins. */
async function openPage(browser, { sessions, draft }) {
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
      if (url.pathname === '/api/sessions') return route.fulfill({ json: sessions });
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
  if (draft) {
    // The operator's own last answers from an EARLIER page load: they are in
    // localStorage before any of this page's script runs, so the page-load
    // snapshot still sees the values the page ships (claunch-130zs).
    await page.addInitScript((draft) => {
      localStorage.setItem('claunch_new_form:/', JSON.stringify(draft));
    }, draft);
  }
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
  });
  return { page, errors, getRequest: () => request, setRequest: (r) => { request = r; } };
}

async function pressManual(page) {
  await page.evaluate(() => gateFirstLoadPrime('spawn', []));
  await page.evaluate(() => refreshSpawnGate());
  const card = page.locator('.notice.spawn-gate', { hasText: 'no running session does it' });
  await card.waitFor();
  await page.evaluate(() => new Promise((done) => {
    for (const t of document.querySelectorAll('.notice .notice-fold-toggle')) t.click();
    requestAnimationFrame(() => requestAnimationFrame(done));
  }));
  await page.waitForTimeout(300);
  await card.locator('.gate-actions > button', { hasText: 'Manual' }).click();
  await page.waitForTimeout(500);
}

(async () => {
  const browser = budgeted(await chromium.launch({
    headless: true,
    ...(process.env.PLAYWRIGHT_CHROMIUM_CHANNEL ? { channel: process.env.PLAYWRIGHT_CHROMIUM_CHANNEL } : {}),
  }));
  try {
    const { page, errors, setRequest } = await openPage(browser, {
      sessions: SESSIONS, draft: { args: DRAFTED_ARGS },
    });
    if (!await page.evaluate(() => (sessionsCache || []).some((s) => s.name === 'ask1'))) {
      throw new Error('the asker is not in the session cache');
    }

    // 1. Manual's first screen stands on the asker's profile.
    await pressManual(page);
    const first = await page.evaluate(askerProfile);
    assert.equal(first.tab, 'new', 'Manual opens the New session tab');
    assert.equal(first.value, 'opencode',
      'the Profile row starts on the asker\'s profile, not on the list\'s first entry');

    // 2. A row the request did not name starts on the page's own value, not
    //    on the draft this browser remembered (claunch-130zs,
    //    gds6-k3r4.1.3). Deleting `restoreNewFormPristine()` here keeps the
    //    operator's `drafted-by-person`, which is what makes this case red.
    const drafted = await page.evaluate(() => {
      const f = document.getElementById('new-session');
      return { args: f.args.value, skip: f.elements.skip_permissions.checked };
    });
    assert.equal(drafted.args, '',
      'a row the request did not name is back on the value the page ships, not on the draft');
    assert.equal(drafted.skip, false,
      'a checkbox the request did not name is back on the page\'s value, not on the draft');

    // 3. The request's own rows are still on the form after that ride.
    const task = await page.evaluate(() => document.getElementById('new-session').task.value);
    assert.match(task, /Fix the login bug/, 'the request\'s task survives the opening');

    // 4. Spawn child and back: the row keeps the same answer.
    await page.evaluate(() => setSessionModalTab('spawn'));
    await page.waitForTimeout(300);
    const child = await page.evaluate(askerProfile);
    assert.equal(child.tab, 'spawn');
    assert.equal(child.value, '', 'the child tab stands on the inherit entry');
    await page.evaluate(() => setSessionModalTab('new'));
    await page.waitForTimeout(300);
    const back = await page.evaluate(askerProfile);
    assert.equal(back.value, 'opencode', 'the round trip keeps the asker\'s profile');

    // 5. A profile the request itself names beats the opener's.
    setRequest(rec(SPEC_OWN_PROFILE, 'bbb222'));
    await page.evaluate(() => sessionModalClose({ route: false }));
    await pressManual(page);
    const own = await page.evaluate(askerProfile);
    assert.equal(own.value, 'nc', 'the request\'s own profile is the newer word');

    assert.deepEqual(errors, [], `page errors: ${errors.join(' | ')}`);
    await page.close();

    // 6. No session list at all: the opener's profile cannot be known, so the
    //    row stands on the page's own answer (the list's first entry) and the
    //    request still opens on the New tab (gds6-k3r4.1.4). This is the
    //    measured fallback, recorded in that issue, not a new rule.
    const empty = await openPage(browser, { sessions: { sessions: [] }, draft: null });
    assert.equal(await empty.page.evaluate(() => (sessionsCache || []).length), 0,
      'the session cache is empty for this case');
    await pressManual(empty.page);
    const unknown = await empty.page.evaluate(askerProfile);
    assert.equal(unknown.tab, 'new', 'Manual still opens the New session tab');
    assert.equal(unknown.value, 'codex',
      'with no asker record the row stands on the profile list\'s first entry');
    assert.deepEqual(empty.errors, [], `page errors: ${empty.errors.join(' | ')}`);
    await empty.page.close();

    console.log('spawnmanualfirst_browser: ok');
  } finally {
    await browser.close();
  }
})().catch((err) => { console.error('FAIL', err); process.exit(1); });
