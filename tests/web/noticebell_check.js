/* The phone bar's colours say what the button does (claunch-flugu).

   `#mobile-top .m-act` is the bar's DESTRUCTIVE chip colour -- kill's red.
   Every control that carries `m-act` wears it, and the notice bell carried
   it too, from the day the notification history gained a phone button: the
   markup said `class="m-act notice-bell"`, `#mobile-top .m-act` (1,1,0)
   beat `.notice-bell`'s `background: none` (0,1,0), and opening the
   notification history was painted like ending the session. Measured
   before the fix: #m-notice-bell computed background rgb(139, 46, 46) in
   the dark theme and rgb(209, 116, 116) in the light one.

   The count badge had a second, independent defect: theme.js inverts every
   colour literal at lightness 1 - L, so the amber badge (#d29922 fill,
   #0d1117 text) came out of the light theme as #dda42d on #dde3ec --
   measured 1.73:1, below any readable floor.

   This check is the landing gate's measurement: the browser harness that
   would show either defect runs only after landing. It reads the real
   markup and the real sheets, and holds four facts:

   1. the bell is NOT an `m-act` (so the destructive rule cannot reach it);
   2. the bar styles the bell itself, so it keeps a tap target;
   3. the count's colours are declared in a `data-theme-own` sheet that
      theme.js leaves alone, with both palettes written out;
   4. the count's light pair is readable (a contrast computation, not a
      literal compare). */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.join(__dirname, '../../src/claude_launcher/web/static');
const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
const css = fs.readFileSync(path.join(ROOT, 'style.css'), 'utf8');

/* The bell's tag, from index.html. */
const bellTag = (html.match(/<button[^>]*id="m-notice-bell"[^>]*>/) || [])[0];
assert.ok(bellTag, 'index.html must carry #m-notice-bell');
const bellClass = (bellTag.match(/class="([^"]*)"/) || [])[1] || '';

assert.ok(bellClass.split(/\s+/).includes('notice-bell'),
  `#m-notice-bell must wear .notice-bell (got class="${bellClass}")`);
assert.ok(!bellClass.split(/\s+/).includes('m-act'),
  `#m-notice-bell must not wear .m-act -- that is the bar's destructive colour, ` +
  `kill's red (style.css "#mobile-top .m-act"); got class="${bellClass}"`);

/* The bar still gives the bell a box of its own. Without one it would fall
   back to `.notice-bell`'s rail padding (2px 5px), which is not a thumb's
   target on a phone. */
assert.match(css, /#mobile-top #m-notice-bell\s*\{[^}]*display:\s*inline-flex/,
  'the bar must style #m-notice-bell as its own box (a tap target, not the rail row)');

/* The link chip kept its `m-act` class -- app.js adds it -- and lost the
   same fight: its amber `reconnecting` and dusky `lost` fills both rendered
   as kill's red, so a word that says "try again" came in the colour that
   says "ending this session". The bar must restate the chip's own pair at
   bar weight, and both must come after the `.m-act` block. */
for (const state of ['reconnecting', 'lost']) {
  const own = css.match(new RegExp(`#mobile-top \\.link-chip\\.${state}\\s*\\{([^}]*)\\}`));
  assert.ok(own, `the bar must restate .link-chip.${state} (the .m-act fill overrides it otherwise)`);
  assert.match(own[1], /background:/, `.link-chip.${state} must set its own background`);
}
const mActAt = css.indexOf('#mobile-top .m-act {');
const reconnectingAt = css.indexOf('#mobile-top .link-chip.reconnecting {');
assert.ok(mActAt >= 0 && reconnectingAt > mActAt,
  'the link chip states must follow the .m-act rule: equal specificity, later wins');

/* The bar's narrow-width steps are CONTAINER queries, never viewport ones.
   tools/check_breakpoints.py holds the shell to three viewport steps and
   refuses any other `max-width` in a `@media`; the phone bar's own width is
   the quantity that matters (a split screen narrows it without changing the
   viewport), so its steps live in a named container. The breakpoint gate
   would refuse a `@media` step, but only after landing; this is the same
   fact checked where the bar is written. */
const barStart = css.indexOf('#mobile-top {');
const barEnd = css.indexOf('#mobile-top #m-resume');
const barRules = css.slice(barStart, barEnd > barStart ? barEnd : undefined);
assert.match(barRules, /@container phonebar \(max-width: \d+px\)/,
  "the bar narrows by a container query on its own box (container-name: phonebar)");
assert.match(barRules, /#mobile-top \{[^}]*container-name:\s*phonebar/,
  '#mobile-top must declare itself the phonebar container');
for (const m of barRules.matchAll(/@media[^{]*\((?:max|min)-width: (\d+)px\)/g)) {
  assert.ok(['600', '601', '820', '821', '1100', '1101'].includes(m[1]),
    `the phone bar's own rule may only use the shell's viewport steps, not ${m[1]}px`);
}

/* The count's two palettes live in a sheet theme.js does not invert. */
function themeOwnSheets(src) {
  const out = [];
  const tag = /<style([^>]*)>([\s\S]*?)<\/style>/g;
  let m;
  while ((m = tag.exec(src)) !== null) if (/\bdata-theme-own\b/.test(m[1])) out.push(m[2]);
  return out;
}
const own = themeOwnSheets(html);
assert.ok(own.length >= 1, 'index.html must carry a <style data-theme-own> sheet for the count');

const ownText = own.join('\n');
function rule(sel) {
  const esc = sel.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const m = ownText.match(new RegExp(`(?:^|\\n)\\s*${esc}\\s*\\{([^}]*)\\}`));
  return m && m[1];
}
const plain = rule('.notice-bell-count');
const unread = rule('.notice-bell.unread .notice-bell-count');
const lightPlain = rule('[data-theme="light"] .notice-bell-count');
assert.ok(plain, 'the own sheet must declare .notice-bell-count (the dark palette)');
assert.ok(lightPlain, 'the own sheet must declare the light pair for .notice-bell-count');
assert.ok(unread, 'the own sheet must declare the unread (blue) count');
assert.match(ownText, /\[data-theme="light"\] \.notice-bell\.unread \.notice-bell-count\s*\{/,
  'the own sheet must declare the light unread (blue) count');

/* Source order is what makes the own sheet win: its rules and style.css's
   have equal specificity for `.notice-bell-count`, so the later one takes
   the light page. */
const linkAt = html.indexOf('href="static/style.css"');
const ownAt = html.search(/<style[^>]*data-theme-own[^>]*>/);
assert.ok(linkAt >= 0 && ownAt > linkAt,
  'the data-theme-own sheet must come after style.css in index.html (same specificity, ' +
  'later wins)');

/* The light pair is readable -- computed, so a future recolour is judged by
   its contrast rather than by matching a literal. */
function colorOf(decls, prop) {
  const m = decls.match(new RegExp(`(?:^|;)\\s*${prop}:\\s*([^;]+)`));
  return m ? m[1].trim() : null;
}
function rgb(text) {
  const h = /^#([0-9a-f]{6})$/i.exec(text || '');
  if (h) return [0, 2, 4].map((i) => parseInt(h[1].slice(i, i + 2), 16));
  const t = /^rgba?\(([^)]*)\)$/i.exec(text || '');
  if (t) return t[1].split(/[\s,/]+/).slice(0, 3).map(Number);
  return null;
}
function lum(c) {
  const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
  return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]);
}
function contrast(a, b) {
  const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p);
  return (x + 0.05) / (y + 0.05);
}
for (const [label, decls] of [['light', lightPlain]]) {
  const fg = rgb(colorOf(decls, 'color'));
  const bg = rgb(colorOf(decls, 'background'));
  assert.ok(fg && bg, `${label} count declares a colour and a background: ${JSON.stringify({fg, bg})}`);
  const c = contrast(fg, bg);
  assert.ok(c >= 4.5,
    `${label} count contrast is ${c.toFixed(2)}:1, under 4.5:1 (fg=${colorOf(decls, 'color')}, ` +
    `bg=${colorOf(decls, 'background')}) -- text this small is not large text`);
}

console.log(`noticebell_check: ok (light count ${contrast(
  rgb(colorOf(lightPlain, 'color')), rgb(colorOf(lightPlain, 'background'))).toFixed(2)}:1)`);
