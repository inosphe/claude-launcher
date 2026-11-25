/* landing-wait.js: the header's ONE button-sized landing control, and the row
   under the bar that carries its detail (claunch-y3fxf.1, th-e4f8bf).

   What this pins:
   - the control says the short form on BOTH surfaces (screen and canvas tile)
     and keeps the whole sentence in `title`;
   - the detail is a row (`#term-landing-row`, `#mobile-landing-row`, or a
     `.tile-landing-row` inside a tile's header copy) and it is up only while
     the disclosure is open;
   - the row leads with the whole summary -- the compact control dropped it,
     and a touch device has no hover (th-08f517);
   - a press on a tile's control stops at the tile (it used to fall through to
     the tile header's forward path and set location.hash);
   - the bar no longer grows: no `landing-open` rule and no inline `<pre>`. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const root = path.resolve(__dirname, '../..');

function makeEl(tag) {
  const set = new Set();
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    children: [], dataset: {}, attrs: {}, listeners: {}, hidden: false, open: false,
    parentElement: null, id: "",
    classList: {
      add(...c) { c.forEach((x) => set.add(x)); },
      remove(...c) { c.forEach((x) => set.delete(x)); },
      toggle(c, v) { (v === undefined ? !set.has(c) : !!v) ? set.add(c) : set.delete(c); },
      contains(c) { return set.has(c); },
      [Symbol.iterator]() { return set[Symbol.iterator](); },
    },
    appendChild(c) { this.children.push(c); c.parentElement = this; return c; },
    replaceChildren(...cs) { this.children = []; cs.forEach((c) => this.appendChild(c)); },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    removeAttribute(k) { delete this.attrs[k]; },
    addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); },
    querySelector(sel) {
      const m = /^(?::scope\s*>\s*)?\.?([\w-]+)$/.exec(sel || "");
      if (!m) return null;
      const want = m[1];
      for (const c of this.children) {
        if (c.tagName.toLowerCase() === want || c.classList.contains(want)) return c;
      }
      return null;
    },
    closest(sel) {
      const m = /^\.([\w-]+)$/.exec(sel || "");
      let cur = this;
      while (cur) {
        if (m && cur.classList && cur.classList.contains(m[1])) return cur;
        cur = cur.parentElement;
      }
      return null;
    },
  };
  Object.defineProperty(el, "textContent", {
    get() { return this._text || ""; },
    set(v) { this._text = String(v); },
  });
  Object.defineProperty(el, "className", {
    get() { return [...set].join(" "); },
    set(v) { set.clear(); String(v).split(/\s+/).filter(Boolean).forEach((c) => set.add(c)); },
  });
  return el;
}

const ids = {};
const docListeners = {};
const documentStub = {
  createElement: (t) => makeEl(t),
  getElementById: (id) => ids[id] || null,
  addEventListener(t, fn) { (docListeners[t] = docListeners[t] || []).push(fn); },
  defaultView: { addEventListener() {} },
};
const win = {innerWidth: 1200, innerHeight: 800, setInterval() {}};
const ctx = {console, Date, currentName: 'w', railClockSkew: 0, cflow2RailCache: {},
  document: documentStub, window: win};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(root, 'src/claude_launcher/web/static/status-row.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(root, 'src/claude_launcher/web/static/landing-wait.js'), 'utf8'), ctx);
const ui = ctx.LandingWaitUi;
const StatusRow = ctx.StatusRow;
const now = Date.now() / 1000;
const v = {state: 'queued', message: '<img src=x onerror=alert(1)> 상황 설명', owner: 'leader',
  position: {index: 3, total: 7, provisional: false}, review_by: now + 600,
  expected_start: {earliest: now + 120, latest: now + 300}, updated_at: now,
  owner_state: 'running', issues: ['i1'], tip: 'abc'};

// describe(): the row's sentence and the button's label come from one value.
assert.match(ui.describe(v, now).summary, /3\/7.*2–5분/);
assert.equal(ui.describe(v, now).label, '대기 3/7', 'the button label is the short form');
assert.match(ui.describe(v, now + 601).summary, /예상 미정.*갱신 필요/);
assert.doesNotMatch(ui.describe({...v, state: 'preview', expected_start: null}, now).summary, /처리 시작 예상/);
assert.match(ui.describe({...v, owner_state: 'hold'}, now).summary, /소유 세션 중지/);
assert.match(ui.describe({...v, partial: true}, now).summary, /일부 등록.*예상 미정/);
assert.equal(ui.describe({...v, partial: true}, now).label, '부분 등록 3/7');

/* The session screen's three copies: the bar's own control (ids), the phone's
   control, and the row each opens. */
function screenCopy(id, rowId) {
  const box = makeEl("details");
  box.id = id;
  box.classList.add("term-landing");   // the markup's class (index.html)
  const summary = makeEl("summary");
  box.appendChild(summary);
  const row = makeEl("div");
  row.className = "status-line hidden";
  ids[rowId] = row;
  ids[id] = box;
  return {box, summary, row};
}
const screen = screenCopy('term-landing', 'term-landing-row');
const phone = screenCopy('mobile-landing', 'mobile-landing-row');

ctx.cflow2RailCache.w = {gated: false, landing_wait: v};
ui.header();
assert.equal(screen.box.classList.contains("hidden"), false);
assert.equal(screen.summary.textContent, '대기 3/7', 'the screen control shows the short label too');
assert.match(screen.summary.getAttribute("title"), /착지 대기 3\/7/, 'the whole sentence stays on the control');
assert.ok(screen.row.classList.contains("hidden"), 'the detail row is down while the control is closed');
assert.equal(phone.summary.textContent, '대기 3/7', 'the phone control reads the same');

// Opening the disclosure shows the row: the whole sentence leads, because the
// compact control no longer says it inline.
screen.box.open = true;
docListeners.toggle[0]({target: screen.box});
assert.equal(screen.row.classList.contains("hidden"), false, 'an open control stands its row up');
assert.match(screen.row.querySelector(".status-text").textContent, /^착지 대기 3\/7/,
  'the row leads with the whole summary');
assert.match(screen.row.querySelector(".status-text").textContent, /<img src=x onerror=alert\(1\)>/,
  'the message follows on the same line');
assert.match(screen.row.getAttribute("title"), /이슈: i1/, 'the rest of the detail is the row title');

// Closing it takes the row down again -- the second press is the removal.
screen.box.open = false;
docListeners.toggle[0]({target: screen.box});
assert.ok(screen.row.classList.contains("hidden"), 'closing the control hides the row');

// The warning suffixes are part of the summary, so the row carries them too.
ctx.cflow2RailCache.w = {landing_wait: {...v, owner_state: 'hold'}};
screen.box.open = true;
ui.header();
docListeners.toggle[0]({target: screen.box});
assert.match(screen.row.querySelector(".status-text").textContent, /소유 세션 중지/,
  'an owner-stopped request says so in the row');
ctx.cflow2RailCache.w = {landing_wait: {...v, review_by: now - 1}};
ui.header();
docListeners.toggle[0]({target: screen.box});
assert.match(screen.row.querySelector(".status-text").textContent, /갱신 필요/, 'a stale request says so');
ui.connection(false);
assert.match(screen.row.querySelector(".status-text").textContent, /연결 끊김/);
ui.connection(true);
assert.doesNotMatch(screen.row.querySelector(".status-text").textContent, /연결 끊김/);

// A session switch collapses the control and drops the row with it.
ctx.cflow2RailCache.other = {landing_wait: v};
ctx.currentName = 'other';
ui.header();
assert.equal(screen.box.open, false, 'the control collapses on a session switch');
assert.ok(screen.row.classList.contains("hidden"), 'the row goes with it');
assert.equal(screen.summary.textContent, '대기 3/7');
ctx.currentName = 'w';
ui.header();

// A canvas tile mounts its own copy (session-header.js, `data-sh` names) and
// gets its own row inside the tile's header host.
function tileMount(owner, {primed = false} = {}) {
  const host = makeEl("div");
  host.className = "canvas-tile-head";
  const box = makeEl("details");
  box.classList.add("term-landing");   // the template's class, anonymised copy
  box.dataset.sh = "term-landing";
  const summary = makeEl("summary");
  box.appendChild(summary);
  host.appendChild(box);
  const tile = makeEl("div");
  tile.dataset.session = owner;
  tile.appendChild(host);
  return {mount: {primed, root: host,
      find(name) { return name === "term-landing" ? box : null; }},
    host, box, summary, tile};
}
const a = tileMount('a'), b = tileMount('b'), screenMount = tileMount('w', {primed: true});
ctx.cflow2RailCache.a = {landing_wait: v};
ctx.SessionHeader = {mounts: [screenMount.mount, a.mount, b.mount]};
ui.header();
assert.equal(a.summary.textContent, '대기 3/7', 'a tile control says the short form');
assert.match(a.summary.getAttribute("title"), /착지 대기 3\/7/);
const tileRow = a.host.querySelector(".tile-landing-row");
assert.ok(tileRow, 'a tile gets its own row inside its header copy');
assert.ok(tileRow.classList.contains("hidden"), 'and it is down while the control is closed');
a.box.open = true;
docListeners.toggle[0]({target: a.box});
assert.equal(tileRow.classList.contains("hidden"), false, 'an open tile control stands the tile row up');
assert.match(tileRow.querySelector(".status-text").textContent, /^착지 대기 3\/7/);
assert.match(tileRow.querySelector(".status-text").textContent, /<img src=x onerror=alert\(1\)>/);

// A tile whose session has no request is the hidden control, not the selected
// session's line -- and it owns no row.
assert.ok(b.box.classList.contains("hidden"), "a tile without a request stays hidden");
assert.equal(b.summary.textContent, '');

// A press on a tile's control is the tile's: the capture listener stops it
// before the tile header's forward path (which set location.hash) sees it.
// This models the real propagation order -- capture first, then the tile
// header's bubble listener -- and counts the one thing that used to happen:
// the forward that sets location.hash. If the press is not stopped the
// header's listener runs and the count moves.
let forwardedHash = 0;
const tileHeaderForward = (e) => { if (!e.stopped) forwardedHash += 1; };
const press = {target: a.summary, stopped: false, stopPropagation() { this.stopped = true; }};
docListeners.click[0](press);
tileHeaderForward(press);
assert.equal(press.stopped, true, 'a tile control press stops at the tile');
assert.equal(forwardedHash, 0, 'location.hash is never set by a tile control press');
// The screen's own control is left alone: the screen has no forward path.
// Its press does reach a bubble listener if one were installed, which is what
// makes the tile assertion above bite rather than pass for want of a listener.
const screenPress = {target: screen.summary, stopped: false, stopPropagation() { this.stopped = true; }};
docListeners.click[0](screenPress);
assert.equal(screenPress.stopped, false, 'the screen control press is not swallowed');
tileHeaderForward(screenPress);
assert.equal(forwardedHash, 1,
  'the forward path runs for an unstoppable press -- the tile count of 0 is a measurement');

// The primed mount IS the screen's copy; the tile walk must not touch it.
ui.header();
assert.equal(screenMount.summary.textContent, '', 'the primed copy is filled by the id path only');

// The bar does not grow any more: the class the old expansion hung on is gone
// from the stylesheet, and the fixed-size control is what both surfaces use.
const css = fs.readFileSync(path.join(root, 'src/claude_launcher/web/static/style.css'), 'utf8');
assert.doesNotMatch(css, /landing-open/, 'no rule grows the header for the landing detail');
const control = css.match(/\.term-landing summary \{[^}]*\}/);
assert.ok(control, 'the landing control has its own rule');
assert.match(control[0], /width:\s*\d+px/);
assert.match(control[0], /height:\s*\d+px/);
assert.match(control[0], /white-space:\s*nowrap/);
assert.match(control[0], /text-overflow:\s*ellipsis/);
assert.match(control[0], /overflow:\s*hidden/);
assert.doesNotMatch(css, /\.canvas-tile-head \.term-landing pre/, 'no tile panel to place any more');

// index.html: the control's aria-controls names the row, and no inline block
// lives inside the header.
const html = fs.readFileSync(path.join(root, 'src/claude_launcher/web/static/index.html'), 'utf8');
assert.match(html, /aria-controls="term-landing-row"/);
assert.match(html, /id="mobile-landing-row"/, 'the phone has a row too');
assert.doesNotMatch(html, /<details id="mobile-landing"[\s\S]{0,200}<pre>/, 'no phone panel either');

// Real page wiring: selection and rail refresh both update the header, and the
// new rows are in the header's bar list so a notice card never covers them.
const app = fs.readFileSync(path.join(root, 'src/claude_launcher/web/static/app.js'), 'utf8');
assert.ok((app.match(/LandingWaitUi\?\.header\(\)/g) || []).length >= 2);
assert.match(app, /"#term-fatal-row", "#term-landing-row"/, 'both rows are notice bars');
console.log('landing wait: control label, detail row, toggles, warnings, tiles and the no-growth bar passed');
