/* The Settings description text in a real browser, from the message catalog
   (claunch-2ybw3.13).

   What is checked:
   - with nothing kept in this browser, every Settings tab shows its
     description text in Korean (one catalog entry per tab, the Search
     settings card included), and the header's Language picker reads ko;
   - choosing English redraws the open tab with the English text, keeps the
     choice in localStorage, and a reload still shows English;
   - a key the catalog lacks falls back to the call site's original, then to
     the key; an entry with no text for the chosen language shows its en;
   - a browser that refuses the language key's storage reads ko, and a
     choice made there still switches the open page;
   - the page raised nothing.

   The picker is driven by setting its value and dispatching change: on this
   machine's headless Chromium requestAnimationFrame does not fire (measured
   2026-11-22, cause unknown), and Playwright's selectOption waits on frames. */
const { chromium } = require('playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const { HARNESS_TIMEOUT, budgeted } = require('./harness_timeout.cjs');
const root = path.resolve(__dirname, '../../src/claude_launcher/web/static');

// The catalog as node reads it: the texts the page must show.
const L10N = require('./i18n_en.cjs');
const text = (key, lang) => L10N.CATALOG[key][lang];
// The part of a text before its first placeholder: what a page shows for it
// whatever the placeholder was filled with.
const head = (key, lang) => text(key, lang).split('{')[0].trim();

// One description per tab: [section, catalog key].
const TABS = [
  ['', 'settings.ptyHostSettingCard.when-on-session-terminals'],
  ['', 'settings.search.intro'],
  ['profiles', 'settings.profilesPanel.a-profile-is-one'],
  ['providers', 'settings.providersPanel.a-provider-is-a'],
  ['beads', 'settings.beadsConnectionPanel.intro'],
  ['install', 'settings.installPanel.preview-changes-before-installing'],
  ['vscode', 'settings.vscodePanel.one-code-server-per'],
];

async function serve(page) {
  await page.addInitScript(() => { window.setInterval = () => 0; });
  await page.route('http://settingsi18n.test/**', async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.startsWith('/api/')) return route.fulfill({ json: {} });
    const name = url.pathname === '/' ? 'index.html' : url.pathname.replace('/static/', '');
    let content;
    try {
      content = fs.readFileSync(path.join(root, name));
    } catch {
      return route.fulfill({ status: 404, body: '' });
    }
    if (name === 'app.js') content = content.toString().replace(/^boot\(\);$/m, '');
    await route.fulfill({
      body: content,
      contentType: name.endsWith('.js') ? 'text/javascript'
        : name.endsWith('.css') ? 'text/css' : 'text/html',
    });
  });
}

// Open Settings on one section and answer its visible text.
async function settingsText(page, section) {
  return page.evaluate((s) => {
    api = async () => ({ ok: true, status: 200, json: async () => ({}) });
    wsOpen = true;
    wsSection = s;
    showView('settings');
    renderWorkspaces();
    return document.getElementById('ws-view').innerText;
  }, section);
}

async function pickLanguage(page, lang) {
  await page.evaluate((l) => {
    const pick = document.getElementById('settings-lang');
    pick.value = l;
    pick.dispatchEvent(new Event('change'));
  }, lang);
}

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(HARNESS_TIMEOUT);
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));
    await serve(page);
    await page.goto('http://settingsi18n.test/');
    await page.evaluate(() => { try { localStorage.clear(); } catch { /* */ } });

    // Korean by default, on every tab.
    for (const [section, key] of TABS) {
      const shown = await settingsText(page, section);
      assert(shown.includes(head(key, 'ko')), `ko on '${section || 'general'}': ${key}`);
      assert(!shown.includes(head(key, 'en')), `no en on '${section || 'general'}': ${key}`);
    }
    assert.equal(await page.locator('#settings-lang').inputValue(), 'ko');

    // English: the open tab redraws, the choice is kept, a reload keeps it.
    await settingsText(page, '');
    await pickLanguage(page, 'en');
    const general = await page.evaluate(() => document.getElementById('ws-view').innerText);
    assert(general.includes(head(TABS[0][1], 'en')), 'the open tab redrew in English');
    assert(!general.includes(head(TABS[0][1], 'ko')), 'no Korean left on the open tab');
    assert.equal(await page.evaluate(() => localStorage.getItem('claunch.uiLang')), 'en');
    await page.reload();
    for (const [section, key] of TABS) {
      const shown = await settingsText(page, section);
      assert(shown.includes(head(key, 'en')), `en after reload on '${section || 'general'}': ${key}`);
    }
    assert.equal(await page.locator('#settings-lang').inputValue(), 'en');

    // Fallbacks.
    const fallbacks = await page.evaluate(() => {
      L10N.setLang('ko');
      L10N.CATALOG['test.only-en'] = { en: 'English only' };
      return [tx('test.missing', null, 'the original'), tx('test.missing'),
        tx('test.only-en'), tx('test.missing', { n: 3 }, 'n = {n}')];
    });
    assert.deepEqual(fallbacks, ['the original', 'test.missing', 'English only', 'n = 3']);
    assert.deepEqual(errors, [], 'the page raised nothing');

    // A browser that refuses storage: ko, and a choice lasts for the page.
    const locked = await browser.newPage({ viewport: { width: 1280, height: 900 } });
    locked.setDefaultTimeout(HARNESS_TIMEOUT);
    const lockedErrors = [];
    locked.on('pageerror', (e) => lockedErrors.push(e.message));
    // Only the language key refuses: app.js's own storage reads are not this
    // catalog's to guard, and a page whose app.js stops loading would not
    // test the catalog at all.
    await locked.addInitScript(() => {
      const get = Storage.prototype.getItem;
      const set = Storage.prototype.setItem;
      Storage.prototype.getItem = function (k) {
        if (k === 'claunch.uiLang') throw new Error('denied');
        return get.call(this, k);
      };
      Storage.prototype.setItem = function (k, v) {
        if (k === 'claunch.uiLang') throw new Error('denied');
        return set.call(this, k, v);
      };
    });
    await serve(locked);
    await locked.goto('http://settingsi18n.test/');
    const lockedKo = await settingsText(locked, '');
    assert(lockedKo.includes(head(TABS[0][1], 'ko')), 'refused storage reads ko');
    await pickLanguage(locked, 'en');
    const lockedEn = await locked.evaluate(() => document.getElementById('ws-view').innerText);
    assert(lockedEn.includes(head(TABS[0][1], 'en')), 'a choice without storage still switches');
    assert.deepEqual(lockedErrors, [], 'refused storage raised nothing');

    console.log('ok settingsi18n_browser');
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exit(1); });
