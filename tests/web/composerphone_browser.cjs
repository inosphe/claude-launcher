// The phone's one-row composer (claunch-8czp7.5). Below the compact
// breakpoint (820px) the composer is [＋][field][send]; ＋ opens a sheet that
// holds, grouped, the preset strip and the prompter row (프롬프트), Clipboard
// and Sync (입력줄), and the glossary and the two attach buttons (첨부·참조).
// Everything that opens is drawn over the terminal: while the sheet opens and
// closes, while the field grows to several lines, and while the note and the
// staged image chips show, the terminal box keeps its height, xterm keeps its
// rows and columns, and no resize is sent toward the session. Above the
// breakpoint the tools are back in their places and ＋ is not drawn.
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '../../src/claude_launcher/web/static');

// The composer is one row: the bar's row height plus its 8px padding top and
// bottom and its 1px top rule. 36px is the compact breakpoint's row
// (style.css), so the ceiling is 53px; one pixel of rounding is allowed.
const ONE_ROW_MAX = 36 + 17 + 1;
// The field's width at the narrowest phone measured (320px). The screenshot
// in the issue showed about 80px with every tool on the bar.
const FIELD_MIN = { 390: 240, 320: 170 };

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 700 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(() => { window.setInterval = () => 0; });
    await page.route('http://bar.test/**', async route => {
      const url = new URL(route.request().url());
      if (url.pathname.startsWith('/api/')) return route.fulfill({ json: {} });
      const name = url.pathname === '/' ? 'index.html' : url.pathname.replace('/static/', '');
      let content = fs.readFileSync(path.join(root, name));
      if (name === 'app.js') content = content.toString().replace(/^boot\(\);$/m, '');
      await route.fulfill({ body: content, contentType: name.endsWith('.js') ? 'text/javascript' : name.endsWith('.css') ? 'text/css' : 'text/html' });
    });
    await page.goto('http://bar.test/');

    // The column as the session page has it: the terminal over the composer,
    // with a preset and a prompter snippet to reach, and a live xterm whose
    // resizes are counted on both paths toward the PTY (the grid's own
    // resize, and a size request on the socket).
    await page.evaluate(() => {
      const host = document.createElement('div');
      document.body.appendChild(host);
      Object.assign(host.style, { position: 'fixed', inset: '0', display: 'flex', flexDirection: 'column' });
      const terminal = document.getElementById('terminal');
      terminal.classList.remove('hidden');
      Object.assign(terminal.style, { flex: '1', minHeight: '0' });
      host.append(terminal);
      for (const id of ['term-preset-buttons', 'term-prompter-row']) {
        const row = document.getElementById(id);
        row.classList.remove('hidden');
        const button = document.createElement('button');
        button.type = 'button'; button.className = 'term-btn';
        button.textContent = id; button.id = id + '-test';
        button.addEventListener('click', () => insertPromptPreset('snippet'));
        row.append(button);
      }
      host.append(document.getElementById('term-composer'));
      document.getElementById('term-input').classList.remove('hidden');
      railOpen = false;
      term = new Terminal({ fontSize });
      fitAddon = new FitAddon.FitAddon();
      term.loadAddon(fitAddon);
      term.open(terminal);
      window.__resizes = [];
      term.onResize(size => window.__resizes.push(['grid', size.cols, size.rows]));
      ws = { readyState: WebSocket.OPEN, send: frame => {
        if (String(frame).includes('"resize"')) window.__resizes.push(['socket', frame]);
      } };
      localFit();
      autogrowTermInput(document.getElementById('term-input-field'));
    });
    await page.waitForTimeout(200);

    const measure = () => page.evaluate(() => {
      const box = el => el.getBoundingClientRect();
      const form = document.getElementById('term-input');
      const composer = document.getElementById('term-composer');
      const field = document.getElementById('term-input-field');
      const sheet = document.getElementById('term-plus-sheet');
      const onBar = [...form.children].filter(el => {
        const r = box(el);
        return getComputedStyle(el).display !== 'none' && r.width > 0 && r.height > 0
          && el.tagName !== 'SECTION';
      }).map(el => el.id);
      return {
        terminalH: box(document.getElementById('terminal')).height,
        composerH: box(composer).height, composerTop: box(composer).top,
        barH: box(form).height,
        field: { w: box(field).width, h: box(field).height, top: box(field).top },
        cols: term.cols, rows: term.rows,
        resizes: window.__resizes.length,
        sheetOpen: getComputedStyle(sheet).display !== 'none',
        sheet: box(sheet),
        plusExpanded: document.getElementById('term-plus').getAttribute('aria-expanded'),
        onBar,
      };
    });
    const hit = id => page.locator('#' + id).evaluate(el => {
      const r = el.getBoundingClientRect();
      return r.width > 0 && el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
    });
    const same = (a, b, what) => {
      assert.equal(b.terminalH, a.terminalH, `${what}: terminal height ${a.terminalH} -> ${b.terminalH}`);
      assert.equal(b.composerH, a.composerH, `${what}: composer height ${a.composerH} -> ${b.composerH}`);
      assert.equal(b.cols, a.cols, `${what}: xterm cols ${a.cols} -> ${b.cols}`);
      assert.equal(b.rows, a.rows, `${what}: xterm rows ${a.rows} -> ${b.rows}`);
      assert.equal(b.resizes, a.resizes, `${what}: ${b.resizes - a.resizes} resize(s) toward the PTY`);
    };
    const settle = () => page.waitForTimeout(250);

    // At rest, at each phone width: one row, and on it only ＋, the field and send.
    for (const width of [390, 320]) {
      await page.setViewportSize({ width, height: 700 });
      await settle();
      const m = await measure();
      assert.ok(m.composerH <= ONE_ROW_MAX, `${width}px: composer ${m.composerH}px is more than one row`);
      assert.deepEqual(m.onBar, ['term-plus', 'term-input-field', 'term-input-send'], `${width}px: bar holds ${m.onBar}`);
      assert.ok(m.field.w >= FIELD_MIN[width], `${width}px: field ${m.field.w}px < ${FIELD_MIN[width]}px`);
      assert.equal(m.sheetOpen, false, `${width}px: sheet open at rest`);
    }
    await page.setViewportSize({ width: 390, height: 700 });
    await settle();
    await page.evaluate(() => { localFit(); });
    await settle();
    const rest = await measure();

    // ＋ opens the sheet over the terminal; every tool is reached there, in its group.
    await page.click('#term-plus');
    await settle();
    const open = await measure();
    assert.equal(open.sheetOpen, true, '＋ did not open the sheet');
    assert.equal(open.plusExpanded, 'true');
    assert.ok(open.sheet.bottom <= open.composerTop + 1, 'the sheet is not above the composer');
    same(rest, open, 'opening the sheet');
    const groups = {
      'term-preset-buttons-test': 'prompts', 'term-prompter-row-test': 'prompts',
      'term-clipboard-toggle': 'line', 'term-sync-toggle': 'line',
      'term-glossary-open': 'attach', 'term-image-pick': 'attach', 'term-file-pick': 'attach',
    };
    for (const [id, group] of Object.entries(groups)) {
      assert.equal(await page.locator('#' + id).evaluate(el => el.closest('[data-group]')?.dataset.group), group,
        `${id} is not in the ${group} group`);
      assert.equal(await hit(id), true, `${id} is not reachable in the sheet`);
    }

    // A tool used from the sheet does its job and closes the sheet.
    await page.click('#term-preset-buttons-test');
    await settle();
    assert.ok((await page.inputValue('#term-input-field')).includes('snippet'), 'the preset did not reach the field');
    const afterPreset = await measure();
    assert.equal(afterPreset.sheetOpen, false, 'the preset left the sheet open');
    same(rest, afterPreset, 'using a preset from the sheet');

    // Escape closes it and gives focus back to ＋; a press on the terminal closes it.
    await page.click('#term-plus');
    await page.keyboard.press('Escape');
    assert.equal((await measure()).sheetOpen, false, 'Escape left the sheet open');
    assert.equal(await page.evaluate(() => document.activeElement?.id), 'term-plus', 'Escape did not focus ＋');
    await page.click('#term-plus');
    await page.mouse.click(195, 100);
    await settle();
    const closed = await measure();
    assert.equal(closed.sheetOpen, false, 'a press on the terminal left the sheet open');
    assert.equal(closed.plusExpanded, 'false');
    same(rest, closed, 'opening and closing the sheet');

    // A field of several lines grows over the terminal, not into it.
    await page.click('#term-input-field');
    await page.evaluate(() => {
      const field = document.getElementById('term-input-field');
      field.value = Array.from({ length: 6 }, (_, i) => `line ${i}`).join('\n');
      field.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await settle();
    const tall = await measure();
    assert.ok(tall.field.h > 36 + 30, `the focused field did not grow: ${tall.field.h}px`);
    assert.ok(tall.field.top < tall.composerTop, 'the grown field does not reach over the terminal');
    same(rest, tall, 'growing the field');
    assert.equal(await hit('term-input-send'), true, 'send is covered while the field is grown');

    // The send note and the staged image chips also show over the terminal.
    await page.evaluate(() => {
      const note = document.getElementById('term-input-note');
      note.textContent = 'this session has ended — a line sent now is queued';
      note.classList.remove('hidden');
      const staged = document.getElementById('term-image-staged');
      staged.textContent = 'image.png';
      staged.classList.remove('hidden');
    });
    await page.focus('#term-plus');
    await page.evaluate(() => document.getElementById('term-plus').blur());
    await settle();
    same(rest, await measure(), 'showing the note and the staged images');
    await page.evaluate(() => {
      document.getElementById('term-input-note').classList.add('hidden');
      document.getElementById('term-image-staged').classList.add('hidden');
    });

    // Above the breakpoint: ＋ is not drawn, the sheet is shut, and every
    // tool is back where the markup puts it.
    await page.setViewportSize({ width: 1280, height: 700 });
    await settle();
    const desk = await page.evaluate(() => ({
      plus: getComputedStyle(document.getElementById('term-plus')).display,
      sheet: getComputedStyle(document.getElementById('term-plus-sheet')).display,
      composer: [...document.getElementById('term-composer').children].map(el => el.id).filter(Boolean),
      form: [...document.getElementById('term-input').children].map(el => el.id).filter(Boolean),
    }));
    assert.equal(desk.plus, 'none', 'the desktop bar draws ＋');
    assert.equal(desk.sheet, 'none', 'the desktop composer draws the sheet');
    assert.deepEqual(desk.composer, ['term-preset-buttons', 'term-prompter-row', 'term-image-staged', 'term-plus-sheet', 'term-input']);
    assert.deepEqual(desk.form.slice(0, 7), ['term-plus', 'term-clipboard-toggle', 'term-clipboard-menu',
      'term-sync-toggle', 'term-local-keep', 'term-input-field', 'term-glossary-open']);
    assert.deepEqual(desk.form.slice(7, 11), ['term-image-pick', 'term-image-file', 'term-file-pick', 'term-file-file']);
    // and back into the sheet on the way down again
    await page.setViewportSize({ width: 390, height: 700 });
    await settle();
    assert.deepEqual((await measure()).onBar, ['term-plus', 'term-input-field', 'term-input-send']);

    assert.deepEqual(errors, []);
    console.log('composerphone_browser: ok');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
