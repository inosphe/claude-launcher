/* Real header geometry, keyboard disclosure, and phone layout. */
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const { chromium } = require('playwright');
const { headerMarkup, indexHtml, ROOT } = require('./header_fixture.cjs');

(async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1100, height: 800}});
    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));
    const html = indexHtml();
    const mobile = html.match(/<details id="mobile-landing"[\s\S]*?<\/details>/)[0];
    await page.setContent(`<div id="layout">${headerMarkup(html)}${mobile}<main id="content">content</main></div>`);
    await page.addStyleTag({path: path.join(ROOT, 'style.css')});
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
    await chip.locator('summary').focus();
    await page.keyboard.press('Enter');
    assert.equal(await chip.locator('pre').isVisible(), true);
    assert.match(await chip.locator('pre').innerText(), /<img src=x onerror=alert\(1\)>/);
    assert.equal(await chip.locator('img').count(), 0);
    if (process.env.CLAUNCH_TEST_DIR) {
      fs.mkdirSync(process.env.CLAUNCH_TEST_DIR, {recursive: true});
      await page.screenshot({path: path.join(process.env.CLAUNCH_TEST_DIR, 'landing-wait-desktop.png')});
    }
    await page.setViewportSize({width: 390, height: 800});
    const phone = page.locator('#mobile-landing');
    assert.equal(await phone.isVisible(), true);
    await phone.locator('summary').click();
    assert.equal(await phone.locator('pre').isVisible(), true);
    const panel = await phone.boundingBox();
    const content = await page.locator('#content').boundingBox();
    assert.ok(content.y >= panel.y + panel.height, 'phone progress must reserve layout space');
    if (process.env.CLAUNCH_TEST_DIR) {
      await page.screenshot({path: path.join(process.env.CLAUNCH_TEST_DIR, 'landing-wait-phone.png')});
    }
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
