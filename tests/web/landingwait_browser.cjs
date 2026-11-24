/* Real header geometry, keyboard disclosure, and phone layout. */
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
    const mobile = html.match(/<details id="mobile-landing"[\s\S]*?<\/details>/)[0];
    await page.setContent(`<div id="layout">${headerMarkup(html)}${mobile}<main id="content">content</main></div>`);
    await page.addStyleTag({path: path.join(ROOT, 'style.css')});
    // The page's #layout is a full-height flex row (style.css), so every child
    // is viewport-tall and a height reading says nothing. This harness reads
    // the bar's own height: the header stacked over the content is the
    // arrangement whose second line the open detail takes (claunch-pens8).
    await page.addStyleTag({content: "#layout { display: block; height: auto; }"});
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
    assert.match(await chip.locator('summary').innerText(), /착지 대기 2\/4.*처리 시작 예상/);
    const barClosed = await page.locator('#term-header').boundingBox();
    await chip.locator('summary').focus();
    await page.keyboard.press('Enter');
    assert.equal(await chip.locator('pre').isVisible(), true);
    assert.match(await chip.locator('pre').innerText(), /<img src=x onerror=alert\(1\)>/);
    assert.equal(await chip.locator('img').count(), 0);
    // The detail opens INSIDE the header bar (claunch-pens8). Before that
    // change the <pre> was `position: absolute` -- a panel painted over the
    // content below the bar -- so the bar's height never moved and the
    // panel's box sat entirely below the bar's bottom edge. Both readings
    // are the difference this measures, and each alone would miss a
    // regression that kept the panel inside the box by pinning it over it.
    assert.equal(await page.locator('#term-header').evaluate(el => el.classList.contains('landing-open')),
      true, 'opening the disclosure must mark the header row as taken');
    const barOpen = await page.locator('#term-header').boundingBox();
    assert.ok(barOpen.height > barClosed.height + 8,
      `the open detail must grow the header bar (closed ${barClosed.height}px, open ${barOpen.height}px)`);
    const panelBox = await chip.locator('pre').boundingBox();
    assert.ok(panelBox.y >= barOpen.y - 0.5 && panelBox.y + panelBox.height <= barOpen.y + barOpen.height + 0.5,
      'the open detail must be drawn inside the header bar, not over the terminal');
    // Closing puts the bar back where it was: the row is the disclosure's,
    // not a one-way growth.
    await page.keyboard.press('Enter');
    const barShut = await page.locator('#term-header').boundingBox();
    assert.ok(Math.abs(barShut.height - barClosed.height) <= 1,
      `closing the detail must give the height back (closed ${barClosed.height}px, after ${barShut.height}px)`);
    // A narrow bar, where the row has to give something up: the open row is a
    // line of the header, not a row item, so the other controls must not lose
    // room to it. Without the fitter's exclusion the strip's full width is
    // counted as a row item, every control is squeezed to a glyph and the
    // menu fills (measured 13 -> 24 controls in the menu on that mutation).
    await page.evaluate(() => { document.getElementById('layout').style.width = '760px'; });
    await page.waitForTimeout(200);
    const crowd = () => page.evaluate(() => ({
      over: document.querySelectorAll('#term-header .toolbar-overflow').length,
      glyphs: document.querySelectorAll('#term-header [data-toolbar-glyph]').length,
    }));
    const shutNarrow = await crowd();
    await page.evaluate(() => { document.getElementById('term-landing').open = true; });
    await page.waitForTimeout(300);
    const openNarrow = await crowd();
    assert.ok(openNarrow.over <= shutNarrow.over,
      `the open row must not push more controls into the menu (${shutNarrow.over} -> ${openNarrow.over})`);
    assert.ok(openNarrow.glyphs <= shutNarrow.glyphs,
      `the open row must not iconify more controls (${shutNarrow.glyphs} -> ${openNarrow.glyphs})`);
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
    assert.equal(await phone.locator('pre').isVisible(), true);
    const panel = await phone.boundingBox();
    const content = await page.locator('#content').boundingBox();
    assert.ok(content.y >= panel.y + panel.height, 'phone progress must reserve layout space');
    await page.evaluate(() => { LandingWaitUi.connection(false); });
    assert.match(await phone.locator('summary').innerText(), /연결 끊김/);
    assert.doesNotMatch(await phone.locator('summary').innerText(), /처리 시작 예상/);
    await page.evaluate(() => { currentName = 'other'; LandingWaitUi.header(); });
    assert.equal(await phone.isVisible(), false);
    assert.deepEqual(errors, []);
    console.log('landing wait: desktop toolbar, keyboard, phone, text safety and offline passed');
  } finally {
    await browser.close();
  }
})().catch(e => {console.error(e); process.exitCode = 1;});
