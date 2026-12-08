// The 명세 import preview tables at a real layout (claunch-nau1i): with a
// 229-issue spec whose 선행 column is empty, no header or short-value cell
// breaks one letter per line, the key column cuts with an ellipsis and keeps
// the key in its tooltip, the title takes the width, the empty 선행 column
// stays narrow, the long table scrolls inside its box, and the planner
// block lists the spec's values beside the board epic's. No live daemon.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require(process.env.CLAUNCH_PLAYWRIGHT || 'playwright');
const { HARNESS_TIMEOUT, budgeted } = require('./harness_timeout.cjs');
const { safeListen } = require('./safe_listen.cjs');
const root = path.join(__dirname, '../../src/claude_launcher/web/static');
const server = http.createServer((req, res) => {
  if (req.url === '/') {
    res.setHeader('Content-Type', 'text/html; charset=utf-8');
    return res.end('<link rel="stylesheet" href="/style.css">'
      + '<div class="fl-modal-back fl-spec-back"><div class="fl-modal fl-spec-modal" style="width:1100px">'
      + '<div class="spec-host" id="host"></div></div></div>');
  }
  if (!['/style.css', '/spec-page.js', '/theme.js'].includes(req.url)) { res.statusCode = 404; return res.end(); }
  res.setHeader('Content-Type', req.url.endsWith('.js') ? 'application/javascript; charset=utf-8' : 'text/css; charset=utf-8');
  res.end(fs.readFileSync(path.join(root, req.url)));
});
// The first rows (wave 0) have no 선행; a later one waits on 40 others, a
// list long enough to take the table's width when nothing bounds it.
const key = i => `frame.${(0x28a7476fa6ecfd60n + BigInt(i)).toString(16)}`;
const tasks = Array.from({ length: 229 }, (_, i) => ({
  wave: i < 200 ? 0 : 1, key: key(i), type: 'task', priority: 0,
  title: `계속하기로 격자·퀵슬롯 배치까지 저장 시점 그대로 복원 ${i}`, parent: 'milestone',
  blocked_by: i < 200 ? [] : Array.from({ length: 40 }, (_, j) => key(j)),
  assignee: '', review: '', gated_by: [],
}));
const answer = {
  errors: [],
  spec: { name: 'sz-m1', title: '', mesh: 'spec-sz-m1', mesh_mode: 'new', leader_mode: 'own',
    candidates: [], workspace: 'sz', agents: 0, issues: 229, board_dir: '/w/sz', board_error: '',
    workspaces: ['sz'] },
  preview: { sessions: [], tasks, contracts: [], decisions: [] },
  planner: {
    spec: { format: 2, kind: 'gds6', server: 'http://planner.local:8080', workspace: 'sz', project: 'p',
      milestone: 'm1', repo: 'org/sz', base_branch: 'main', integration_branch: 'int/m1',
      excluded_globs: ['docs/**', '*.md'] },
    epic: 'sz-abc',
    board: { format: 2, kind: 'gds6', server: 'http://old-planner:8080', workspace: 'sz', project: 'p',
      milestone: 'm1', repo: 'org/sz', base_branch: 'main', integration_branch: 'int/m1',
      excluded_globs: ['docs/**', '*.md'] },
    board_error: '',
  },
};
(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true,
    ...(process.env.CLAUNCH_CHROMIUM ? { executablePath: process.env.CLAUNCH_CHROMIUM } : {}) }));
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    await page.evaluate(a => {
      window.api = async () => ({ ok: true, status: 200, json: async () => a });
      window.confirm = () => false;
    }, answer);
    await page.addScriptTag({ url: '/theme.js' });
    await page.addScriptTag({ url: '/spec-page.js' });
    await page.evaluate(() => {
      SpecPage.open(document.getElementById('host'));
      const area = document.querySelector('[aria-label="명세 YAML"]');
      area.value = 'spec: 1\nname: sz-m1\n'; area.oninput();
      [...document.querySelectorAll('button')].find(b => b.textContent === '검증').click();
    });
    await page.waitForSelector('.spec-preview', { timeout: HARNESS_TIMEOUT });
    const tasksTable = page.locator('.spec-preview .spec-scroll').nth(2).locator('table');
    const m = await tasksTable.evaluate(t => {
      const lh = parseFloat(getComputedStyle(t).fontSize) * 1.9;
      const head = [...t.rows[0].cells].map(c => ({ text: c.textContent, w: c.getBoundingClientRect().width,
        h: c.getBoundingClientRect().height }));
      const row = [...t.rows[1].cells];
      const key = row[1];
      return { lh, head, rowH: row.map(c => c.getBoundingClientRect().height),
        keyTitle: key.title,
        box: { sh: t.parentNode.scrollHeight, ch: t.parentNode.clientHeight } };
    });
    for (const h of m.head) assert(h.h < m.lh * 1.5, `header ${h.text} stays on one line (${h.h}px)`);
    const w = name => m.head.find(h => h.text === name).w;
    for (const name of ['단계', 'key', 'type', 'P', '부모', '선행', '담당', '리뷰', '결정 대기']) {
      assert(w('제목') > w(name), `제목 (${w('제목')}px) is wider than ${name} (${w(name)}px)`);
    }
    assert(w('선행') < 400, `the 선행 column is bounded (${w('선행')}px)`);
    assert(w('key') > 60, `key keeps a readable width (${w('key')}px)`);
    for (const [i, name] of ['단계', 'key', 'type', 'P'].entries()) {
      assert(m.rowH[i] < m.lh * 1.5, `${name} cell is one line (${m.rowH[i]}px)`);
    }
    assert(m.rowH[5] < m.lh * 1.5, `부모 'milestone' is one line (${m.rowH[5]}px)`);
    assert.equal(m.keyTitle, tasks[0].key, 'the key is whole in its tooltip');
    assert(m.box.sh > m.box.ch, 'the 229-row table scrolls inside its box');
    // The session table's headers keep to one line too.
    const sessionHeads = await page.locator('.spec-preview .spec-scroll').nth(1).locator('th')
      .evaluateAll(ths => ths.map(th => th.getBoundingClientRect().height));
    for (const h of sessionHeads) assert(h < m.lh * 1.5, `session header one line (${h}px)`);
    // Planner: the spec's values beside the board epic's; one differs, absent ones say so.
    const planner = await page.locator('.spec-planner').evaluate(box => ({
      head: box.querySelector('h3').textContent,
      rows: [...box.querySelectorAll('tr')].slice(1).map(r => [...r.cells].map(c => c.textContent)),
      diff: [...box.querySelectorAll('tr.spec-diff')].map(r => r.cells[0].textContent),
    }));
    assert.equal(planner.head, 'planner — 보드 에픽 sz-abc과 다른 값 1개');
    assert.deepEqual(planner.diff, ['server']);
    const row = k => planner.rows.find(r => r[0] === k);
    assert.deepEqual(row('server'), ['server', 'http://planner.local:8080', 'http://old-planner:8080', '다름']);
    assert.deepEqual(row('candidate_test'), ['candidate_test', '기록 없음', '기록 없음', '같음']);
    assert.deepEqual(row('excluded_globs'), ['excluded_globs', 'docs/**, *.md', 'docs/**, *.md', '같음']);
    // The sticky header paints the modal's own background in both themes
    // (the light theme is derived from the dark one by theme.js), and its
    // text stays readable on it.
    const header = async () => tasksTable.evaluate(t => {
      const lum = c => {
        const [r, g, b] = c.match(/[\d.]+/g).slice(0, 3).map(v => {
          v = Number(v) / 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
        });
        return 0.2126 * r + 0.7152 * g + 0.0722 * b;
      };
      const th = getComputedStyle(t.rows[0].cells[4]);
      const modal = getComputedStyle(t.closest('.fl-modal')).backgroundColor;
      const [hi, lo] = [lum(th.backgroundColor), lum(th.color)].sort((a, b) => b - a);
      return { bg: th.backgroundColor, modal, contrast: (hi + 0.05) / (lo + 0.05), bgLum: lum(th.backgroundColor) };
    });
    for (const theme of ['dark', 'light']) {
      await page.evaluate(th => window.claunchTheme.set(th), theme);
      const h = await header();
      assert.equal(h.bg, h.modal, `${theme}: the sticky header has the modal's background`);
      assert(h.contrast >= 4.5, `${theme}: header text contrast ${h.contrast.toFixed(2)}`);
      assert(theme === 'light' ? h.bgLum > 0.5 : h.bgLum < 0.1, `${theme}: header background ${h.bg}`);
      if (process.env.SPEC_PREVIEW_SHOT) {
        await tasksTable.evaluate(t => { t.parentNode.scrollTop = 600; });
        await page.locator('.spec-preview .spec-scroll').nth(2)
          .screenshot({ path: `${process.env.SPEC_PREVIEW_SHOT}-${theme}.png` });
      }
    }
    console.log('browser spec preview: one-line headers and short cells, key ellipsis+tooltip, title widest, 선행 bounded, scroll box, planner diff, sticky header in dark and light passed');
  } finally { await browser.close(); server.close(); }
})().catch(error => { console.error(error); server.close(); process.exitCode = 1; });
