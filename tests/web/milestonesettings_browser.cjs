/* Settings ▸ Milestone (milestone-settings.js, claunch-4iggu), on the real
   page with the API answered here.

   What it holds:
   - the Settings tab strip has Milestone and #/settings/milestone draws the
     milestone.* rows: each action's value and where it comes from (기본값 /
     설정 파일 / 잘못 적힌 줄), and the block's typos;
   - changing a row's value posts POST /api/permissions/milestone with that
     action and value, and the answer redraws the row;
   - a refused write (403, an agent's request) is shown as not saved and the
     row keeps the value the daemon holds;
   - the tab links to the Permissions page and draws none of its worktree
     records, and the Permissions page links back. */
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '../../src/claude_launcher/web/static');

const ACTIONS = ['milestone.verify.waive', 'milestone.export', 'milestone.decision.answer',
  'milestone.decision.new', 'milestone.reject'];

function view(values) {
  return {
    rows: ACTIONS.map((a) => {
      const v = values[a];
      if (v === undefined) return { action: a, value: 'deny', default: 'deny', source: 'default', raw: null };
      if (v === 'alow') return { action: a, value: 'deny', default: 'deny', source: 'malformed', raw: { agent: 'alow' } };
      return { action: a, value: v, default: 'deny', source: 'config', raw: { agent: v } };
    }),
    problems: Object.entries(values).filter(([, v]) => v === 'alow')
      .map(([a]) => `permissions.${a}.agent: one of allow, deny (got 'alow')`),
    values: ['allow', 'deny'],
    config: '/home/x/.claude-launcher/.claunch.yaml',
  };
}

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true,
    ...(process.env.PLAYWRIGHT_CHROMIUM_CHANNEL ? { channel: process.env.PLAYWRIGHT_CHROMIUM_CHANNEL } : {}) }));
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 1000 } });
    const errors = [];
    const posts = [];
    let values = { 'milestone.export': 'allow', 'milestone.decision.new': 'alow' };
    let refuse = false;
    page.on('pageerror', e => errors.push(e.message));
    await page.route('http://ms.test/**', async route => {
      const req = route.request();
      const url = new URL(req.url());
      if (url.pathname.startsWith('/api/')) {
        if (url.pathname === '/api/permissions/milestone') {
          if (req.method() === 'POST') {
            const body = JSON.parse(req.postData() || '{}');
            posts.push(body);
            if (refuse) {
              return route.fulfill({ status: 403, json: { error: 'an agent session cannot make this change' } });
            }
            values = { ...values, [body.action]: body.agent };
          }
          return route.fulfill({ json: view(values) });
        }
        if (url.pathname === '/api/permissions') return route.fulfill({ json: { trees: [], requests: [] } });
        return route.fulfill({ json: {} });
      }
      const name = url.pathname === '/' ? 'index.html' : url.pathname.replace('/static/', '');
      let content = fs.readFileSync(path.join(root, name));
      if (name === 'app.js') content = content.toString().replace(/^boot\(\);$/m, '');
      await route.fulfill({ body: content, contentType: name.endsWith('.js') ? 'text/javascript'
        : name.endsWith('.css') ? 'text/css' : 'text/html' });
    });
    await page.goto('http://ms.test/');
    await page.evaluate(() => { window.batchable = () => false; actedUntil = 0; openSettings('milestone'); });
    await page.waitForSelector('#ws-view .ms-perm-row');
    const texts = (sel) => page.locator(sel).evaluateAll(ns => ns.map(n => n.textContent.trim()));
    const rowOf = (a) => `#ws-view .ms-perm-row[data-action="${a}"]`;

    // ---- the tab and the rows
    assert.deepEqual(await texts('#ws-view .settings-tabs a.on'), ['Milestone'], 'the Milestone tab is up');
    assert.deepEqual(await page.locator('#ws-view .ms-perm-row').evaluateAll(ns => ns.map(n => n.dataset.action)),
      ACTIONS, 'one row per milestone.* action');
    assert.equal(await page.locator(`${rowOf('milestone.export')} select`).inputValue(), 'allow');
    assert.deepEqual(await texts(`${rowOf('milestone.export')} .ms-perm-source`), ['설정 파일']);
    assert.deepEqual(await texts(`${rowOf('milestone.reject')} .ms-perm-source`), ['기본값']);
    assert.equal(await page.locator(`${rowOf('milestone.decision.new')} select`).inputValue(), 'deny',
      'a malformed row reads deny');
    assert.ok((await texts(`${rowOf('milestone.decision.new')} .ms-perm-source`))[0].includes('잘못 적힌 줄'),
      'a malformed row says so');
    assert.deepEqual(await texts('#ws-view .ms-perm-problem'),
      ["permissions.milestone.decision.new.agent: one of allow, deny (got 'alow')"]);

    // ---- relation to the Permissions page: a link, none of its records
    assert.equal(await page.locator('#ws-view a.ms-perm-link').getAttribute('href'), '#/permissions');
    assert.equal(await page.locator('#ws-view .perm-tree, #ws-view .perm-group').count(), 0,
      'no worktree record is drawn on the tab');

    // ---- a person's write
    await page.locator(`${rowOf('milestone.reject')} select`).selectOption('allow');
    await page.waitForFunction(() => document.querySelector('#ws-view .ms-perm-ok'));
    assert.deepEqual(posts.shift(), { action: 'milestone.reject', agent: 'allow' });
    assert.equal(await page.locator(`${rowOf('milestone.reject')} select`).inputValue(), 'allow');
    assert.deepEqual(await texts(`${rowOf('milestone.reject')} .ms-perm-source`), ['설정 파일']);
    assert.ok((await texts('#ws-view .ms-perm-ok'))[0].includes('재시작 없이'));

    // ---- a refused write keeps the daemon's value
    refuse = true;
    await page.locator(`${rowOf('milestone.verify.waive')} select`).selectOption('allow');
    await page.waitForFunction(() => document.querySelector('#ws-view .ms-perm-error'));
    assert.deepEqual(posts.shift(), { action: 'milestone.verify.waive', agent: 'allow' });
    assert.ok((await texts('#ws-view .ms-perm-error')).some(t => t.includes('저장하지 못했습니다')));
    assert.equal(await page.locator(`${rowOf('milestone.verify.waive')} select`).inputValue(), 'deny',
      'the row shows the value the daemon holds');

    // ---- the Permissions page links back
    await page.evaluate(() => { showView('permissions'); PermissionsPage.open(); });
    await page.waitForSelector('#permissions-view .perm-milestone-link a');
    assert.equal(await page.locator('#permissions-view .perm-milestone-link a').getAttribute('href'),
      '#/settings/milestone');
    await page.evaluate(() => PermissionsPage.stop());

    assert.deepEqual(errors, [], 'no page errors');
    console.log('milestonesettings_browser: ok');
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
