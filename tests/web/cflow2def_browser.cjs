/* The session header's definition-update control (claunch-f1og0).

   A live v2 run's chart is a snapshot taken at start, so a definition edited
   on disk never reached it. This control shows the rail row's
   `definition_update` verdict and applies it with one press, keeping the
   callstack. All APIs are fixtures; no live run is touched.

   What this harness holds to: the chip is hidden when there is nothing to
   apply, blue when the update has a seat for every live frame, amber when it
   does not, the press posts the rail row's cwd/scope/run, a 409 refusal names
   the blocking frames and applies nothing, and a successful apply re-reads the
   rail so the chip disappears. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const root = path.join(__dirname, '../../src/claude_launcher/web/static');

const row = {
  cwd: '/repo', scope: 'demo', run: 'def-run', workflow: 'improv-worker-v2',
  status: 'running', gated: false, owed: [], answers: [], current: ['work'],
  definition_update: { state: 'differs', workflow: 'improv-worker-v2',
    snapshot: 'aaa', current: 'bbb', problems: [], instances: 4, source: '/repo/.claunch/workflows/v2/improv-worker-v2.yaml' },
};
const posts = [];
let refusal = null;
/* How many times the rail was fetched. The session-switch check below asserts
   this does NOT move: the defect it covers lives in the window where the rail
   answer is unchanged, so a check that refetched would be measuring a
   different code path (claunch-wlk4s). */
let railHits = 0;
const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://fixture');
  if (url.pathname.startsWith('/api/')) {
    res.setHeader('Content-Type', 'application/json');
    if (url.pathname === '/api/batch') { res.statusCode = 404; return res.end('{}'); }
    if (req.method === 'POST' && url.pathname === '/api/cflow2/definition-update') {
      let body = '';
      for await (const part of req) body += part;
      posts.push({ path: url.pathname, body: JSON.parse(body) });
      if (refusal) {
        res.statusCode = 409;
        return res.end(JSON.stringify({ error: refusal }));
      }
      row.definition_update = { state: 'same', workflow: 'improv-worker-v2', problems: [] };
      return res.end(JSON.stringify({ applied: true, reseated: 1, before: 'aaa', after: 'bbb' }));
    }
    let data = {};
    if (url.pathname === '/api/daemon') data = { version: 'fixture', boot_id: 'defupd' };
    if (url.pathname === '/api/sessions') data = { sessions: [] };
    if (url.pathname === '/api/cflow2/rail') { railHits += 1; data = { rows: { demo: row, quiet: quietRow } }; }
    if (url.pathname === '/api/observer') data = { sessions: [], enabled: false };
    return res.end(JSON.stringify(data));
  }
  const file = path.join(root, url.pathname === '/' ? 'index.html' : url.pathname.replace(/^\/static\//, ''));
  try {
    res.setHeader('Content-Type', file.endsWith('.js') ? 'application/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html');
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

/* The second session the switch check moves to: a live run with no
   definition verdict, so nothing is drawn for it (claunch-wlk4s). */
const quietRow = {
  cwd: '/repo', scope: 'quiet', run: 'quiet-run', workflow: 'improv-worker-v2',
  status: 'running', gated: false, owed: [], answers: [], current: ['work'],
};

const chip = (page) => page.locator('#term-defupdate');

async function paint(page) {
  /* Draw the header the way the app draws it for the attached session: the
     page's own state plus a rail refresh, which is all the chip reads.
     `cflow2RailCache` is a script-level `let`, so it is reachable as a bare
     identifier inside evaluate() but not as a property of globalThis. */
  await page.evaluate(async () => {
    document.getElementById('home-view').classList.add('hidden');
    document.getElementById('term-header').classList.remove('hidden');
    currentPage = 'terminal';
    currentName = 'demo';
    await refreshCflow2Rail();
    DefinitionUpdateUi.header();
  });
}

(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(HARNESS_TIMEOUT);
    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    await page.waitForFunction(() => typeof booted !== 'undefined' && booted);

    // 1. `differs`: the chip is up, blue, and its title says what a press does.
    await paint(page);
    assert.equal(await chip(page).isVisible(), true, 'differs shows the control');
    assert.match(await chip(page).getAttribute('title'), /press to apply/);
    assert.equal(await chip(page).evaluate(el => el.classList.contains('defupdate-blocked')), false);
    const bg = await chip(page).evaluate(el => getComputedStyle(el).backgroundColor);
    assert.equal(bg, 'rgb(16, 32, 46)', 'the apply state is the calm blue, not the amber: ' + bg);

    // 2. The press sends the rail row's own cwd/scope/run and disappears after.
    await chip(page).click();
    await page.waitForFunction(() => document.getElementById('term-defupdate').classList.contains('hidden'));
    assert.deepEqual(posts, [{ path: '/api/cflow2/definition-update',
      body: { cwd: '/repo', scope: 'demo', run: 'def-run' } }]);

    // 3. `mismatch`: amber, and the press reports the frames without applying.
    refusal = 'definition update refused: the live callstack has no seat in the new '
      + 'definition -- work@3 (work): no node with this id in the new definition';
    row.definition_update = { state: 'mismatch', workflow: 'improv-worker-v2',
      problems: [{ instance: 'work@3', node: 'work', label: 'work',
        why: 'no node with this id in the new definition' }], instances: 4 };
    await paint(page);
    assert.equal(await chip(page).isVisible(), true);
    assert.equal(await chip(page).evaluate(el => el.classList.contains('defupdate-blocked')), true,
      'a mismatch is the amber state');
    const amber = await chip(page).evaluate(el => getComputedStyle(el).backgroundColor);
    assert.equal(amber, 'rgb(58, 47, 11)');
    assert.match(await chip(page).getAttribute('title'), /no seat/);
    assert.match(await chip(page).getAttribute('title'), /work@3 \(work "work"\)/);
    assert.match(await chip(page).getAttribute('aria-label'), /no seat/);
    const before = posts.length;
    await chip(page).click();
    await page.waitForTimeout(400);
    assert.equal(posts.length, before + 1, 'the mismatch press still asks the server');
    assert.equal(await chip(page).isVisible(), true, 'a refusal leaves the control where it was');

    // 4. `same` (and the other quiet states) draw nothing at all.
    refusal = null;
    for (const state of ['same', 'none', 'unmeasured', 'unreadable']) {
      row.definition_update = { state, workflow: 'improv-worker-v2', problems: [] };
      await paint(page);
      assert.equal(await chip(page).isVisible(), false, `${state} shows no control`);
    }

    /* 5. Switching sessions redraws the chip, even when the rail answer has
       not moved (claunch-wlk4s).

       The rail poll returns early when its answer is unchanged
       (`sig === cflow2RailSig`), and the header's chips used to be painted
       only after that guard. A reader who switched sessions between two polls
       therefore kept the previous session's chip while the rail rows beside it
       were already correct. Each of the three attach paths calls
       `renderTermNote`, so that is what this switches with — no rail request,
       no poll, exactly the window the defect lives in. */
    row.definition_update = { state: 'differs', workflow: 'improv-worker-v2', problems: [] };
    await paint(page);
    assert.equal(await chip(page).isVisible(), true, 'demo shows the control before the switch');
    const railRequestsBefore = railHits;
    await page.evaluate(async () => {
      // A second session with no verdict, and a switch to it. `cflow2RailCache`
      // is already holding both rows; nothing here refetches.
      currentName = 'quiet';
      renderTermNote();
    });
    assert.equal(railHits, railRequestsBefore, 'the switch did not refetch the rail');
    assert.equal(await chip(page).isVisible(), false,
      'switching to a session with no verdict hides the previous one\'s chip');
    await page.evaluate(() => {
      currentName = 'demo';
      renderTermNote();
    });
    assert.equal(await chip(page).isVisible(), true,
      'switching back shows the verdict again');

    assert.deepEqual(errors, []);
    console.log('cflow2def_browser: differs/mismatch/same states, press, POST and refusal passed');
  } finally { await browser.close(); await new Promise(resolve => server.close(resolve)); }
})().catch(e => { console.error(e); process.exit(1); });
