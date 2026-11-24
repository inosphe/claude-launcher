const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const root = path.resolve(__dirname, '../..');
const summary = {textContent: ''}, detail = {textContent: ''};
const flags = new Set();
const box = {dataset: {}, open: true,
  classList: {toggle(k, value) { value ? flags.add(k) : flags.delete(k); },
    contains(k) { return flags.has(k); }},
  querySelector(s) { return s === 'summary' ? summary : detail; }};
const win = {innerWidth: 1000, innerHeight: 700, handlers: {},
  setInterval() {},
  addEventListener(type, fn) { (this.handlers[type] = this.handlers[type] || []).push(fn); },
  dispatch(type) { for (const fn of this.handlers[type] || []) fn({}); }};
const ctx = vm.createContext({console, Date, currentName: 'w', railClockSkew: 0,
  cflow2RailCache: {},
  // Capture the listeners the module installs on the document so the tests
  // can dispatch the events a person would (a disclosure toggling open, a
  // press elsewhere on the page).
  document: {getElementById() { return box; },
    defaultView: win,
    handlers: {},
    addEventListener(type, fn) { (this.handlers[type] = this.handlers[type] || []).push(fn); },
    dispatch(type, target) {
      for (const fn of this.handlers[type] || []) fn({target});
    }},
  window: win});
vm.runInContext(fs.readFileSync(path.join(root, 'src/claude_launcher/web/static/landing-wait.js'), 'utf8'), ctx);
const ui = ctx.LandingWaitUi;
const now = Date.now() / 1000;
const v = {state: 'queued', message: '<img src=x onerror=alert(1)> 상황 설명', owner: 'leader',
  position: {index: 3, total: 7, provisional: false}, review_by: now + 600,
  expected_start: {earliest: now + 120, latest: now + 300}, updated_at: now,
  owner_state: 'running', issues: ['i1'], tip: 'abc'};
assert.match(ui.describe(v, now).summary, /3\/7.*2–5분/);
assert.match(ui.describe(v, now + 601).summary, /예상 미정.*갱신 필요/);
assert.doesNotMatch(ui.describe({...v, state: 'preview', expected_start: null}, now).summary, /처리 시작 예상/);
assert.match(ui.describe({...v, owner_state: 'hold'}, now).summary, /소유 세션 중지/);
assert.match(ui.describe({...v, partial: true}, now).summary, /일부 등록.*예상 미정/);
// Neither a gated flag nor an approval strip is needed to display progress.
ctx.cflow2RailCache.w = {gated: false, landing_wait: v};
ui.header();
assert.equal(flags.has('hidden'), false);
assert.match(summary.textContent, /착지 대기 3\/7/);
assert.match(detail.textContent, /<img src=x onerror=alert\(1\)>/);
assert.match(detail.textContent, /이슈: i1/);
ui.connection(false);
assert.match(summary.textContent, /연결 끊김/);
assert.doesNotMatch(summary.textContent, /처리 시작 예상/);
ui.connection(true);
ctx.currentName = 'other'; ui.header();
assert.equal(flags.has('hidden'), true);
assert.equal(box.open, false);

// A canvas tile mounts its own copy of the header (canvas-page.js), which
// carries `data-sh` names instead of ids (session-header.js). The landing
// line has to reach that copy too, for the tile's OWN session, and the
// screen's copy (the primed mount) is left to the id path above.
function tileMount(owner, { primed = false } = {}) {
  const tileSummary = {textContent: '', rect: {top: 100, bottom: 118, left: 40}},
    tileDetail = {textContent: '', style: {}, rect: {height: 300, width: 400}};
  // The compact control carries the whole summary on its `title` attribute.
  tileSummary.setAttribute = (k, val) => { tileSummary[k] = val; };
  tileSummary.getBoundingClientRect = () => tileSummary.rect;
  tileDetail.getBoundingClientRect = () => tileDetail.rect;
  const tileFlags = new Set(), box2 = {paints: 0};
  const tileBox = {dataset: {sh: "term-landing"}, open: true,
    classList: {toggle(k, value) { box2.paints += 1; value ? tileFlags.add(k) : tileFlags.delete(k); },
      contains(k) { return tileFlags.has(k); }},
    querySelector(s) { return s === 'summary' ? tileSummary : tileDetail; },
    contains(el) { return el === tileBox || el === tileSummary || el === tileDetail; }};
  const tile = {dataset: {session: owner}, parentElement: null};
  const mountRoot = {dataset: {}, parentElement: tile};   // anonymised copy: no session of its own
  const calls = [];
  return {mount: {primed, root: mountRoot,
      find(name) { calls.push(name); return name === 'term-landing' ? tileBox : null; }},
    tile, mountRoot, tileBox, tileSummary, tileDetail, tileFlags, calls};
}
const a = tileMount('a'), b = tileMount('b'), screen = tileMount('w', {primed: true});
ctx.cflow2RailCache.a = {landing_wait: v};   // b has no landing_wait at all
ctx.SessionHeader = {mounts: [screen.mount, a.mount, b.mount]};
ui.header();
// The tile's own session's value, not the selected one's. A tile gets the
// COMPACT form (claunch-y3fxf): a short state word and the position, sized for
// a button -- no message text, no ETA sentence. The full line would grow with
// the message and push the tile's toolbar buttons aside.
assert.equal(a.tileSummary.textContent, '대기 3/7');
assert.doesNotMatch(a.tileSummary.textContent, /<img/);
assert.ok(a.tileSummary.textContent.length <= 24, 'the tile label stays button-sized');
// The whole summary is still reachable without opening the panel.
assert.match(a.tileSummary.title, /착지 대기 3\/7/);
assert.match(a.tileDetail.textContent, /<img src=x onerror=alert\(1\)>/);
assert.equal(a.tileFlags.has('hidden'), false);
// A tile whose session has no request is the hidden line, not the selected
// session's line.
assert.equal(b.tileFlags.has('hidden'), true);
assert.equal(b.tileSummary.textContent, '');
// A long message must not lengthen the label -- this is the regression the
// fixed-size control exists for (the tile in the report showed 80 characters
// of message after the summary).
ctx.cflow2RailCache.a = {landing_wait: {...v, message: 'M'.repeat(400)}};
ui.header();
assert.equal(a.tileSummary.textContent, '대기 3/7', 'a longer message does not widen the label');
assert.ok(a.tileSummary.textContent.length <= 24);
assert.match(a.tileDetail.textContent, /M{400}/, 'the message itself is in the expand view');
// The control shows only the short label, so the panel carries the rest of the
// line the screen copy still shows inline -- the ETA above all (th-08f517): the
// compact label drops it, `title` needs a hover, and a touch device has none.
assert.match(a.tileDetail.textContent, /처리 시작 예상 \d+–\d+분/,
  'the panel carries the ETA the compact label drops');
assert.match(a.tileDetail.textContent, /^착지 대기 3\/7/, 'the whole summary leads the panel');
// The warning suffixes are part of that line too, so they must survive the
// compact form: the panel is where they are read on a tile.
ctx.cflow2RailCache.a = {landing_wait: {...v, owner_state: 'hold'}};
ui.header();
assert.match(a.tileDetail.textContent, /소유 세션 중지/, 'the panel carries the owner-stopped suffix');
ctx.cflow2RailCache.a = {landing_wait: {...v, review_by: now - 1}};
ui.header();
assert.match(a.tileDetail.textContent, /갱신 필요/, 'the panel carries the stale suffix');
ui.connection(false);
assert.match(a.tileDetail.textContent, /연결 끊김/, 'the panel carries the disconnected suffix');
ui.connection(true);
assert.doesNotMatch(a.tileDetail.textContent, /연결 끊김/);
// The screen's copy keeps the full sentence: it has the width and the
// landing-open second row.
ctx.currentName = 'w'; ui.header();
assert.match(summary.textContent, /착지 대기 3\/7/, 'the screen copy keeps the full sentence');
assert.match(summary.textContent, /<img src=x onerror=alert\(1\)>/, 'the screen line still carries the message');
ctx.currentName = 'other';
// The primed mount is the screen's copy: its ids were already filled and the
// copy path must not touch it.
assert.deepEqual(screen.calls, []);
// A tile whose session changed since the last paint drops to that session's
// line and collapses: the tile's panel belongs to the tile, so a stale open
// state does not survive the change (the screen copy resets the same way on a
// session switch).
a.tile.dataset.session = 'b'; a.tileBox.open = true;
ui.header();
assert.equal(a.tileBox.open, false);
assert.equal(a.tileBox.dataset.session, 'b');
assert.equal(a.tileFlags.has('hidden'), true);
// Unchanged tile: the signature stops a second paint (one paint is two class
// toggles: hidden and landing-warning).
const paints = a.tileBox.paints;
ui.header();
assert.equal(a.tileBox.paints, paints, 'an unchanged tile is not repainted');

// The tile's panel must not be clipped by its window (`.float-win` has
// `overflow: hidden`): it is fixed to the viewport and clamped into it when
// the disclosure opens. A summary near the bottom of a 700px viewport puts
// the 300px panel ABOVE the line rather than off the bottom of the page.
ctx.SessionHeader = {mounts: [a.mount]};
a.tile.dataset.session = 'a'; a.tileBox.open = true;
a.tileSummary.rect = {top: 650, bottom: 668, left: 40};
ctx.document.dispatch('toggle', a.tileBox);
assert.equal(a.tileDetail.style.top, '344px', 'panel flips above the summary near the viewport bottom');
assert.equal(a.tileDetail.style.left, '40px');
// A summary with room below keeps the panel below it, and the panel never
// starts off the right edge.
a.tileSummary.rect = {top: 100, bottom: 118, left: 900};
ctx.document.dispatch('toggle', a.tileBox);
assert.equal(a.tileDetail.style.top, '124px');
assert.equal(a.tileDetail.style.left, '592px', 'panel clamped to the right edge (1000 - 400 - 8)');
// The stylesheet carries the escape rule the placement above relies on.
const css = fs.readFileSync(path.join(root, 'src/claude_launcher/web/static/style.css'), 'utf8');
assert.match(css, /\.canvas-tile-head \.term-landing pre \{[^}]*position: fixed/);
// ... and the fixed-size rule that keeps the label from reflowing the tile
// header (claunch-y3fxf): fixed width and height, single line, ellipsis.
const tileSummaryCss = css.match(/\.canvas-tile-head \.term-landing summary \{[^}]*\}/);
assert.ok(tileSummaryCss, 'the tile summary has its own rule');
assert.match(tileSummaryCss[0], /width:\s*\d+px/);
assert.match(tileSummaryCss[0], /height:\s*\d+px/);
assert.match(tileSummaryCss[0], /white-space:\s*nowrap/);
assert.match(tileSummaryCss[0], /text-overflow:\s*ellipsis/);
assert.match(tileSummaryCss[0], /overflow:\s*hidden/);
// A press outside the panel closes it (a panel left open while the tile is
// dragged would float over the wrong tile); a press on the line itself does
// not.
ctx.document.dispatch('pointerdown', {});
assert.equal(a.tileBox.open, false, 'a press elsewhere closes the tile panel');
// A window resize re-places an open panel: its size is viewport-relative and
// the poll's signature compare would skip it (the line's text did not change).
a.tileBox.open = true;
ctx.document.dispatch('toggle', a.tileBox);
assert.equal(a.tileDetail.style.top, '124px');
ctx.window.innerHeight = 300;      // the panel no longer fits below the line
ctx.window.dispatch('resize');
assert.equal(a.tileDetail.style.top, '8px', 'a shrunk viewport re-clamps the open panel');
// A page with no SessionHeader (a reduced harness) still fills the ids and
// does not throw.
delete ctx.SessionHeader;
ctx.currentName = 'w';
ui.header();
assert.match(summary.textContent, /착지 대기 3\/7/);
// Real page wiring: selection and rail refresh both update the header.
const app = fs.readFileSync(path.join(root, 'src/claude_launcher/web/static/app.js'), 'utf8');
assert.ok((app.match(/LandingWaitUi\?\.header\(\)/g) || []).length >= 2);
console.log('landing wait: ordering, expiry, lifecycle, offline, text-only details, session switch and tile copies passed');
