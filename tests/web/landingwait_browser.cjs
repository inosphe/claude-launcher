/* Real header geometry, the disclosure, the row under the bar, and the phone.

   The header keeps one button-sized control and the detail is a row BELOW the
   bar (claunch-y3fxf.1, th-e4f8bf): this measures that the bar's height does
   not move when the control opens, that the row stands up with the whole
   sentence and the message, that closing takes it away, and that the phone's
   row pushes the content down rather than covering it. */
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { headerMarkup, indexHtml, ROOT } = require('./header_fixture.cjs');

(async () => {
  const browser = budgeted(await chromium.launch({headless: true}));
  try {
    const page = await browser.newPage({viewport: {width: 1100, height: 800}});
    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));
    const html = indexHtml();
    const pick = (re) => { const m = html.match(re); return m ? m[0] : ""; };
    const mobile = pick(/<details id="mobile-landing"[\s\S]*?<\/details>/);
    const mobileRow = pick(/<div id="mobile-landing-row"[^>]*><\/div>/);
    const rows = pick(/<div id="term-fatal-row"[^>]*><\/div>/) + pick(/<div id="term-landing-row"[^>]*><\/div>/);
    assert.ok(rows.includes("term-landing-row"), 'the landing row is in the page');
    await page.setContent(
      `<div id="layout">${headerMarkup(html)}${rows}${mobile}${mobileRow}<main id="content">content</main></div>`);
    await page.addStyleTag({path: path.join(ROOT, 'style.css')});
    // The page's #layout is a full-height flex row (style.css), so every child
    // is viewport-tall and a height reading says nothing. This harness reads
    // the bar's own height, stacked over the content.
    await page.addStyleTag({content: "#layout { display: block; height: auto; }"});
    await page.addScriptTag({path: path.join(ROOT, 'status-row.js')});
    await page.addScriptTag({path: path.join(ROOT, 'landing-wait.js')});
    await page.evaluate(() => {
      document.getElementById('term-header').classList.remove('hidden');
      globalThis.currentName = 'worker';
      globalThis.railClockSkew = 0;
      const now = Date.now() / 1000;
      globalThis.cflow2RailCache = {worker: {gated: false, landing_wait: {
        state: 'queued', message: '<img src=x onerror=alert(1)> 배치 처리 후 시작',
        owner: 'leader', owner_state: 'running', issues: ['c-1'], tip: 'abcdef',
        position: {index: 2, total: 4}, review_by: now + 600,
        expected_start: {earliest: now + 120, latest: now + 300},
      }}};
      LandingWaitUi.header();
    });
    await page.addScriptTag({path: path.join(ROOT, 'toolbar.js')});
    await page.waitForTimeout(100);
    const chip = page.locator('#term-landing');
    assert.equal(await chip.isVisible(), true, 'toolbar must retain landing progress');
    // The control is button-sized and says the short form; the whole sentence
    // is on its title and in the row it opens.
    assert.equal((await chip.locator('summary').innerText()).trim(), '대기 2/4');
    assert.match(await chip.locator('summary').getAttribute('title'), /착지 대기 2\/4.*처리 시작 예상/);
    const controlBox = await chip.locator('summary').boundingBox();
    assert.ok(controlBox.width <= 90 && controlBox.height <= 24,
      `the control stays button-sized (${controlBox.width}x${controlBox.height})`);
    const barClosed = await page.locator('#term-header').boundingBox();
    assert.equal(await page.locator('#term-landing-row').isVisible(), false,
      'the row is down while the control is closed');
    await chip.locator('summary').focus();
    await page.keyboard.press('Enter');
    const row = page.locator('#term-landing-row');
    await row.waitFor({state: 'visible'});
    const rowText = await row.innerText();
    assert.match(rowText, /착지 대기 2\/4/, 'the row leads with the whole summary the control dropped');
    assert.match(rowText, /처리 시작 예상 \d+–\d+분/, 'the ETA is read in the row, not in a hover');
    assert.match(rowText, /<img src=x onerror=alert\(1\)>/, 'the message follows on the same line');
    assert.equal(await row.locator('img').count(), 0, 'the message stays text');
    assert.match(await row.getAttribute('title'), /이슈: c-1/, 'the rest of the detail is the row title');
    // The bar does NOT grow: the detail has its own row below it now, and the
    // `landing-open` second row (claunch-pens8) is what this replaces.
    const barOpen = await page.locator('#term-header').boundingBox();
    assert.ok(Math.abs(barOpen.height - barClosed.height) <= 1,
      `opening the control must not grow the bar (closed ${barClosed.height}px, open ${barOpen.height}px)`);
    // The second press is the removal.
    await page.keyboard.press('Enter');
    await row.waitFor({state: 'hidden'});
    // A control with nothing to show stays hidden, and opening it shows no row.
    await page.evaluate(() => { currentName = 'nobody'; LandingWaitUi.header(); });
    assert.equal(await page.evaluate(() => document.getElementById('term-landing').classList.contains('hidden')),
      true, 'no landing data leaves the control hidden');
    await page.evaluate(() => { document.getElementById('term-landing').open = true; });
    await page.waitForTimeout(150);
    assert.equal(await row.isVisible(), false, 'a hidden control opens nothing');
    await page.evaluate(() => {
      document.getElementById('term-landing').open = false;
      currentName = 'worker';
      LandingWaitUi.header();
    });
    await page.waitForTimeout(100);
    // A narrow bar: the control is one item and the row is not in the bar at
    // all, so the strip stays put and the other controls keep their room.
    await page.evaluate(() => { document.getElementById('layout').style.width = '760px'; });
    await page.waitForTimeout(200);
    const crowd = () => page.evaluate(() => ({
      over: document.querySelectorAll('#term-header .toolbar-overflow').length,
      glyphs: document.querySelectorAll('#term-header [data-toolbar-glyph]').length,
    }));
    const shutNarrow = await crowd();
    await page.evaluate(() => { document.getElementById('term-landing').open = true; });
    await page.waitForTimeout(150);
    const openNarrow = await crowd();
    assert.equal(openNarrow.over, shutNarrow.over,
      `the open row must not push controls into the menu (${shutNarrow.over} -> ${openNarrow.over})`);
    assert.equal(openNarrow.glyphs, shutNarrow.glyphs,
      `the open row must not iconify controls (${shutNarrow.glyphs} -> ${openNarrow.glyphs})`);
    assert.equal(await page.evaluate(
      () => document.getElementById('term-landing-strip').classList.contains('toolbar-overflow')),
      false, 'the landing strip stays on the bar');
    await page.evaluate(() => {
      document.getElementById('term-landing').open = false;
      document.getElementById('layout').style.width = '';
    });
    await page.waitForTimeout(200);
    await page.setViewportSize({width: 390, height: 800});
    const phone = page.locator('#mobile-landing');
    assert.equal(await phone.isVisible(), true);
    await phone.locator('summary').click();
    const phoneRow = page.locator('#mobile-landing-row');
    await phoneRow.waitFor({state: 'visible'});
    const panel = await phoneRow.boundingBox();
    const content = await page.locator('#content').boundingBox();
    assert.ok(content.y >= panel.y + panel.height - 1, 'phone progress must reserve layout space');
    await page.evaluate(() => { LandingWaitUi.connection(false); });
    assert.match(await phoneRow.innerText(), /연결 끊김/);
    assert.doesNotMatch(await phoneRow.innerText(), /처리 시작 예상 \d/);
    assert.equal((await phone.locator('summary').innerText()).trim(), '대기 2/4',
      'the phone control says the same short form');
    await page.evaluate(() => { currentName = 'other'; LandingWaitUi.header(); });
    assert.equal(await phone.isVisible(), false);
    assert.deepEqual(errors, []);
    console.log('landing wait: button-sized control, row under the bar, no growth, phone, text safety passed');
  } finally {
    await browser.close();
  }
})().catch(e => {console.error(e); process.exitCode = 1;});
