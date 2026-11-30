/* Real definition catalog with fixture APIs; never writes a live definition. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { HARNESS_TIMEOUT, budgeted } = require('./harness_timeout.cjs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright');
const { safeListen } = require('./safe_listen.cjs');
const root = path.join(__dirname, '../../src/claude_launcher/web/static');
const requests = [], writes = [];
let slow = false;
const row = (name, kind, extra = {}) => ({ name, kind, version: 2, layer: 'project',
  path: `/claunch/.claunch/workflows/v2/${name}.yaml`, active: true, ...extra });
const definitions = [
  row('worker', 'workflow', { description: 'Implement and verify a scoped change.' }),
  row('simulation', 'procedure', { description: 'Model, explore, review and return the findings.' }),
  row('broken', 'procedure', { error: 'unknown task' }),
  row('shared', 'library', { description: 'Common rules and procedures.' }),
];
const legacy = { name: 'legacy', layer: 'global', path: '/global/legacy.yaml', active: true };
const text = 'name: legacy\nsteps:\n  work:\n    instructions: inspect\n';
const validation = { effective_yaml: text, steps: 1, start: 'work', bases: [],
  warnings: [], deprecations: [], advice: [] };
const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://fixture');
  if (!url.pathname.startsWith('/api/')) {
    const file = path.join(root, url.pathname === '/' ? 'index.html' : url.pathname.replace(/^\/static\//, ''));
    try {
      res.setHeader('Content-Type', file.endsWith('.js') ? 'application/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html');
      return res.end(fs.readFileSync(file));
    } catch { res.statusCode = 404; return res.end(); }
  }
  res.setHeader('Content-Type', 'application/json');
  if (url.pathname === '/api/batch') { res.statusCode = 404; return res.end('{}'); }
  if (url.pathname === '/api/cflow/definition/validate' || req.method === 'PUT') {
    let body = '';
    req.on('data', chunk => body += chunk);
    req.on('end', () => {
      const data = JSON.parse(body); writes.push({ method: req.method, ...data });
      res.end(JSON.stringify({ ...legacy, text: data.text, revision: 'r2', validation }));
    });
    return;
  }
  let data = {};
  if (url.pathname === '/api/daemon') data = { version: 'fixture', boot_id: 'definitions' };
  if (url.pathname === '/api/observer') data = { sessions: [], enabled: false };
  if (url.pathname === '/api/projects') data = { projects: [
    { name: 'claunch', default_cwd: '/claunch' }, { name: 'other', default_cwd: '/other' },
  ] };
  // The first session belongs to another project: the route must still load claunch.
  if (url.pathname === '/api/sessions') data = { sessions: [
    { name: 'other', project: 'other', cwd: '/other', status: 'idle', harness: 'codex' },
    { name: 'worker', project: 'claunch', cwd: '/claunch', status: 'idle', harness: 'codex' },
  ] };
  if (url.pathname === '/api/cflow/definitions') {
    requests.push(url.searchParams.get('cwd'));
    data = url.searchParams.get('cwd') === '/other'
      ? { definitions_v2: [row('other-flow', 'workflow')] }
      : { definitions: [legacy], definitions_v2: definitions };
  }
  if (url.pathname === '/api/cflow/definition') data = { ...legacy, text, revision: 'r1' };
  if (url.pathname === '/api/cflow2/definition') {
    const name = url.searchParams.get('name');
    const def = definitions.find(r => r.name === name) || row(name, 'workflow');
    data = { ...def, text: `cflow: 2\nkind: ${def.kind}\nname: ${name}`, findings: [],
      chart: { name, kind: def.kind, description: def.description, root: def.kind === 'library' ? null : 'step',
        nodes: def.kind === 'library' ? {} : { step: { id: 'step', type: 'task', title: 'Inspect evidence', children: [] } } } };
    if (slow && name === 'simulation') return setTimeout(() => res.end(JSON.stringify(data)), 350);
  }
  res.end(JSON.stringify(data));
});

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1600, height: 1000 } });
    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));
    await page.addInitScript(() => localStorage.setItem('claunch_token:/', 'fixture-token'));
    await page.goto(`http://127.0.0.1:${server.address().port}/#/flows/definitions?project=claunch`);
    const title = page.locator('#flow-definition-title');
    const tab = name => page.getByRole('tab', { name: new RegExp(`^${name}`) });
    await page.waitForFunction(() => document.getElementById('flow-definition-title').textContent === 'worker');
    assert.equal(await page.inputValue('#flow-editor-cwd'), '/claunch');
    assert.deepEqual(await page.locator('.flow-definition-item strong').allTextContents(), ['worker', 'legacy']);
    assert.equal(await page.locator('#flow-editor-text').evaluate(e => e.readOnly), true);
    await tab('Procedures').click();
    await page.getByRole('button', { name: /simulation.*v2/ }).click();
    await page.waitForFunction(() => document.getElementById('flow-editor-text').value.includes('name: simulation'));
    assert.match(await page.locator('#flow-definition-description').textContent(), /Model, explore/);
    await page.fill('#flow-definition-search', 'model');
    assert.deepEqual(await page.locator('.flow-definition-item strong').allTextContents(), ['simulation']);
    await page.fill('#flow-definition-search', '<script>');
    assert.match(await page.locator('.flow-definition-empty').textContent(), /No definitions match/);
    await page.fill('#flow-definition-search', '');
    await page.getByRole('button', { name: /broken.*v2/ }).click();
    await page.waitForFunction(() => document.getElementById('flow-editor-result').textContent.includes('Does not compile'));
    // Tab navigation is keyboard accessible; libraries never receive Save controls.
    await tab('Procedures').focus();
    await page.keyboard.press('ArrowRight');
    assert.equal(await tab('Libraries').getAttribute('aria-selected'), 'true');
    await page.waitForFunction(() => document.getElementById('flow-editor-text').value.includes('name: shared'));
    assert.match(await page.locator('#flow-editor-effective').textContent(), /library/);
    assert.equal(await page.locator('#flow-editor-save').isVisible(), false);
    // A late procedure response must not replace the newly selected library.
    slow = true;
    await tab('Procedures').click();
    await page.getByRole('button', { name: /simulation.*v2/ }).click();
    await tab('Libraries').click();
    await page.waitForTimeout(450);
    assert.equal(await title.textContent(), 'shared');
    assert.match(await page.inputValue('#flow-editor-text'), /name: shared/);
    // Keep a draft when a category change is cancelled.
    await tab('Workflows').click();
    await page.getByRole('button', { name: /legacy.*v1/ }).click();
    await page.waitForFunction(() => !document.getElementById('flow-editor-text').readOnly);
    await page.fill('#flow-editor-text', text + '# draft\n');
    page.once('dialog', d => d.dismiss());
    await tab('Procedures').click();
    assert.equal(await tab('Workflows').getAttribute('aria-selected'), 'true');
    assert.match(await page.inputValue('#flow-editor-text'), /draft/);
    // Typing an unloaded directory does not change where Save writes.
    await page.fill('#flow-editor-cwd', '/unloaded');
    await page.locator('#flow-editor-save').click();
    await page.waitForFunction(() => document.getElementById('flow-editor-result').textContent.startsWith('Saved.'));
    assert.equal(writes.find(w => w.method === 'PUT').cwd, '/claunch');
    await page.evaluate(() => setCurrentProject('other'));
    await page.waitForFunction(() => document.getElementById('flow-definition-title').textContent === 'other-flow');
    assert.equal(await page.inputValue('#flow-editor-cwd'), '/other');
    await tab('Procedures').click();
    assert.match(await page.locator('.flow-definition-empty').textContent(), /No procedures/);
    assert.equal(await page.locator('#flow-definition-content').isVisible(), false);
    await page.evaluate(() => setCurrentProject('claunch'));
    await page.waitForFunction(() => document.querySelectorAll('.flow-definition-item').length === 2);
    await page.getByRole('button', { name: /simulation.*v2/ }).click();
    await page.waitForFunction(() => document.getElementById('flow-editor-text').value.includes('name: simulation'));
    for (const width of [1600, 900, 390]) {
      await page.setViewportSize({ width, height: 1000 });
      const bounds = await page.locator('#flows-definitions').evaluate(e => ({ width: e.clientWidth, scroll: e.scrollWidth }));
      assert(bounds.scroll <= bounds.width + 1, `no horizontal overflow at ${width}: ${JSON.stringify(bounds)}`);
      if (process.env.CLAUNCH_SCRATCH) await page.screenshot({ path: path.join(process.env.CLAUNCH_SCRATCH, `definitions-${width}.png`), fullPage: true });
    }
    assert.equal(writes.filter(w => w.method === 'PUT').length, 1, 'only explicit legacy Save writes');
    assert(requests.includes('/claunch') && requests.includes('/other'));
    assert.deepEqual(errors, []);
    console.log('PASS definition categories, search, source, races, drafts, project routing, save and responsive layouts');
  } finally { await browser.close(); await new Promise(resolve => server.close(resolve)); }
})().catch(e => { console.error(e); process.exitCode = 1; });
