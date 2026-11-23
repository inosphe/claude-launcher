/* The New session form fills the column it is given (claunch-1u4zq).

   The dashboard draws the form in a few-pixel column on some browsers while
   the page beside it keeps its whitespace. What makes that possible is not a
   narrow window: `#new-session` carried `container: session-form / inline-size`
   itself, and inline-size containment computes an element's own intrinsic
   inline size as zero whatever it holds. The form's width then has no bearing
   on the rows inside it, and a parent that sizes itself by its contents — a
   shrink-to-fit wrapper, a flex item that is not stretched — reduces the whole
   form to that zero.

   So the assertion that catches it is the form's own max-content
   contribution: measure a detached `width: max-content` clone. It read 0px
   before the container moved to the form's hosts (`#new-view` and the modal
   box) and reads the form's real width after. Around it, the assertions that
   should never have been false: the form is as wide as the column it sits in,
   every section inside it is as wide as the form (or half of it, in the
   two-column row), and the `@container session-form` breakpoints still fire
   in both hosts. */
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '../../src/claude_launcher/web/static');

(async () => {
 const browser = budgeted(await chromium.launch({ headless: true }));
 try {
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  await page.addInitScript(() => { window.setInterval = () => 0; });
  await page.route('http://session.test/**', async route => {
   const url = new URL(route.request().url());
   if (url.pathname.startsWith('/api/')) return route.fulfill({ json: {} });
   const name = url.pathname === '/' ? 'index.html' : url.pathname.replace('/static/', '');
   let content = fs.readFileSync(path.join(root, name));
   if (name === 'app.js') content = content.toString().replace(/^boot\(\);$/m, '');
   await route.fulfill({ body: content,
     contentType: name.endsWith('.js') ? 'text/javascript' : name.endsWith('.css') ? 'text/css' : 'text/html' });
  });
  await page.goto('http://session.test/');
  await page.evaluate(() => {
   sessionsCache = [{ name: 'lead', status: 'idle', harness: 'claude', conversation_id: 'c1', cwd: 'F:/repo' }];
   for (const name of ['refreshWorkspaces', 'refreshNewWorktree', 'refreshWorkflowChoices', 'refreshRoles',
     'refreshSpawnPolicy', 'refreshSessionConnect', 'syncSpawnMode', 'syncOnboardPickers',
     'refreshIssueChoices', 'syncForkAvailability', 'refreshSessKids']) window[name] = () => {};
   refreshSessions = async () => {};
   sessMeshes = () => [{ mesh: 'team', role: 'leader' }];
   sessCflowRun = () => ({ workflow: 'leader-flow' });
   meshCache = [{ name: 'team', members: [{ handle: 'lead', session: 'lead', role: 'leader', roles: ['leader'], local: true }] },
     { name: 'other', members: [] }];
   spawnRecall = () => ({});
   const f = document.getElementById('new-session');
   f.profile.add(new Option('work', 'work')); f.harness.add(new Option('claude', 'claude'));
   f.mesh.add(new Option('none', '')); f.role.add(new Option('none', ''));
   f.workflow.add(new Option('none', '')); f.cwd.add(new Option('repo', 'F:/repo'));
   api = async () => ({ ok: true, json: async () => ({}) });
   showView('new');
  });

  /* The form's own contribution to a parent that sizes to it. Zero here is
     the defect: nothing else about the form's width can be trusted while the
     rows inside it do not contribute. */
  const intrinsic = await page.locator('#new-session').evaluate(form => {
   const probe = document.createElement('div');
   probe.style.cssText = 'position:absolute;left:-99999px;top:0;width:max-content';
   const clone = form.cloneNode(true);
   probe.appendChild(clone);
   document.body.appendChild(probe);
   const width = Math.round(clone.getBoundingClientRect().width);
   probe.remove();
   return width;
  });
  assert.ok(intrinsic > 0,
   `the form's max-content contribution is ${intrinsic}px — its rows cannot size it, so a`
   + ' shrink-to-fit parent collapses it (the container belongs on the host, not on #new-session)');

  const geometry = async () => page.evaluate(() => {
   const box = el => { const r = el.getBoundingClientRect(); return { x: r.x, w: r.width, y: r.y }; };
   // Top-level tracks in a computed `grid-template-columns`, so that the
   // `minmax(0px, 1fr)` of the one-column layout counts as one and not two.
   const tracks = value => {
    // Chromium keeps a `repeat(2, …)` verbatim in the computed value and
    // resolves a plain track list to `281px 281px`, so both shapes are read.
    const repeat = /^repeat\(\s*(\d+)\s*,/.exec(value);
    if (repeat) return Number(repeat[1]);
    let depth = 0, count = 1;
    for (const ch of value) {
     if (ch === '(') depth++;
     else if (ch === ')') depth--;
     else if (ch === ' ' && depth === 0) count++;
    }
    return count;
   };
   const form = document.getElementById('new-session');
   const view = document.getElementById('new-view');
   const cs = getComputedStyle(view);
   const content = view.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
   return {
    form: box(form), viewContent: content,
    sections: [...form.querySelectorAll(':scope > fieldset')]
      .filter(el => el.getBoundingClientRect().width > 0 || !el.classList.contains('session-field-hidden'))
      .map(el => ({ id: el.id, ...box(el) })),
    onboardTracks: tracks(getComputedStyle(document.getElementById('new-onboard')).gridTemplateColumns),
   };
  });

  for (const width of [320, 390, 586, 768, 1024, 1200]) {
   await page.setViewportSize({ width, height: 900 });
   const g = await geometry();
   assert.ok(Math.abs(g.form.w - g.viewContent) <= 1,
     `page@${width}: the form is ${Math.round(g.form.w)}px inside a ${Math.round(g.viewContent)}px column`);
   for (const section of g.sections) {
    // A section takes the whole row, or one of the two columns #new-where and
    // #new-identity share on a wide form. Anything less is the collapse.
    assert.ok(section.w >= g.form.w * 0.49 - 2,
      `page@${width}: #${section.id} is ${Math.round(section.w)}px of a ${Math.round(g.form.w)}px form`);
   }
   // No two sections may be drawn on top of each other: the collapsed form
   // paints every legend at the same x, which is what the screenshot showed.
   const rows = new Map();
   for (const section of g.sections) {
    const key = Math.round(section.y);
    rows.set(key, (rows.get(key) || 0) + 1);
   }
   for (const [y, count] of rows) {
    assert.ok(count <= 2, `page@${width}: ${count} sections share the row at y=${y}`);
   }
   const narrow = width <= 520;
   assert.equal(narrow, g.onboardTracks === 1,
     `page@${width}: #new-onboard has ${g.onboardTracks} column(s) (one column expected below 520px)`);
  }

  // The dialog host: the same form, a box the reader can drag narrow. The
  // container moved there too, so its breakpoints must still fire.
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.evaluate(() => openSpawnModal('lead'));
  await page.waitForTimeout(100);
  const wide = await page.evaluate(() => {
   const box = document.querySelector('#modal-overlay .modal-box');
   const form = document.getElementById('new-session');
   const cs = getComputedStyle(box);
   const content = box.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
   const value = getComputedStyle(document.getElementById('new-onboard')).gridTemplateColumns;
   const repeat = /^repeat\(\s*(\d+)\s*,/.exec(value);
   let depth = 0, tracks = repeat ? Number(repeat[1]) : 1;
   if (!repeat) for (const ch of value) {
    if (ch === '(') depth++;
    else if (ch === ')') depth--;
    else if (ch === ' ' && depth === 0) tracks++;
   }
   return { form: form.getBoundingClientRect().width, content, tracks };
  });
  assert.ok(Math.abs(wide.form - wide.content) <= 1,
   `modal@1280: the form is ${Math.round(wide.form)}px inside a ${Math.round(wide.content)}px dialog`);
  assert.equal(wide.tracks, 2, `modal@1280: #new-onboard has ${wide.tracks} column(s)`);
  await page.locator('#modal-overlay .modal-box').evaluate(el => { el.style.width = '420px'; });
  await page.waitForTimeout(100);
  const narrow = await page.evaluate(() => ({
   onboard: getComputedStyle(document.getElementById('new-onboard')).gridTemplateColumns,
   form: document.getElementById('new-session').getBoundingClientRect().width,
  }));
  assert.equal(narrow.onboard, 'minmax(0px, 1fr)',
   `modal@420: #new-onboard columns are ${narrow.onboard} (the narrow breakpoint did not fire)`);
  assert.ok(narrow.form <= 400, `modal@420: the form is ${Math.round(narrow.form)}px, wider than its box`);
  await page.evaluate(() => sessionModalClose());
 } finally {
  await browser.close();
 }
 console.log('ok');
})().catch(err => { console.error(err.message); process.exit(1); });
