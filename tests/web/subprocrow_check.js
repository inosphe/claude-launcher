/* The sub procedure line: one icon-sized button in the bar, the sentence on
   a row below it (claunch-y3fxf.1.3, th-e4f8bf m-1d260c87).

   The user's words: 「세션 헤더바에는 버튼 하나만 남기고 토글되는 '세션
   헤더바 아래 라인' 으로 변경해줘. 세션 헤더바의 width 공간은 최대한
   아껴서 사용해야해.」 The old chip carried `⤷ improv-work-v2 · inline` as
   its label, so the header's width tracked the procedure's name.

   What this check pins, and why each is a measurement:

     1. The bar's element is a `<button>` whose text is a glyph (at most two
        characters, the ⚠ of a fallback) — never the procedure name. A label
        coming back is the width regression this round ends.
     2. The stylesheet gives it a FIXED width and no `max-width`: with
        `max-width: 260px` the box grew with its label up to that cap.
     3. The press toggles `aria-expanded` and paints `#term-subproc-row`
        through status-row.js — the row carries the sentence the bar gave
        up. A press no longer opens the pane; the row's own action does.
     4. A canvas tile's copy gets the same row inside its header host
        (`.canvas-tile-head`), from the tile's own session's data.
     5. The row band's order is the round's decision (`d-row-order`: the
        cause reads first), so `#term-subproc-row` sits below
        `#term-landing-row`.

   The real subprocs.js runs in a vm (the same shape subprocs_check.js uses),
   so this check cannot agree with a hand-built copy. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, '../../src/claude_launcher/web/static');

class ClassList {
  constructor(el) { this.el = el; }
  _set() { return new Set(String(this.el.className || '').split(/\s+/).filter(Boolean)); }
  contains(c) { return this._set().has(c); }
  add(...cs) { const s = this._set(); for (const c of cs) s.add(c); this.el.className = [...s].join(' '); }
  remove(...cs) { const s = this._set(); for (const c of cs) s.delete(c); this.el.className = [...s].join(' '); }
  toggle(c, on) {
    const s = this._set();
    const want = on === undefined ? !s.has(c) : !!on;
    if (want) s.add(c); else s.delete(c);
    this.el.className = [...s].join(' ');
    return want;
  }
}

class Element {
  constructor(tag) {
    this.tag = tag; this.children = []; this.attributes = {}; this.dataset = {};
    this.textContent = ''; this.parentElement = null; this.className = ''; this.title = '';
    this.listeners = {}; this.classList = new ClassList(this);
  }
  appendChild(i) { if (i.parentElement) i.parentElement.children = i.parentElement.children.filter((c) => c !== i); i.parentElement = this; this.children.push(i); return i; }
  setAttribute(n, v) { this.attributes[n] = String(v); }
  getAttribute(n) { return Object.prototype.hasOwnProperty.call(this.attributes, n) ? this.attributes[n] : null; }
  querySelector(sel) {
    const cls = sel.replace(/^\./, '');
    const found = walk(this).slice(1).find((e) => e.classList && e.classList.contains(cls));
    return found || null;
  }
  addEventListener(kind, fn) { (this.listeners[kind] ||= []).push(fn); }
  fire(kind, ev = {}) {
    let stopped = false;
    for (const fn of this.listeners[kind] || []) {
      fn({ preventDefault() {}, stopPropagation() { stopped = true; }, ...ev });
    }
    return stopped;
  }
}

function walk(n, out = []) { out.push(n); for (const c of n.children || []) if (typeof c === 'object') walk(c, out); return out; }

// -- 1/2/5. the markup and the stylesheet ------------------------------------
const html = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8');
assert.match(html, /<button id="term-subproc"/,
  'the bar\'s sub procedure control must be a button -- a span needed its own keydown handler');
assert.doesNotMatch(html, /<span id="term-subproc"/, 'the old chip is gone');
assert.match(html, /id="term-subproc"[\s\S]{0,200}aria-controls="term-subproc-row"/,
  'the button must name the row it toggles');
assert.match(html, /id="term-subproc-row"/, 'the row the button toggles must exist');
{
  const iLanding = html.indexOf('id="term-landing-row"');
  const iSub = html.indexOf('id="term-subproc-row"');
  const iQueued = html.indexOf('id="term-queued"');
  assert.ok(iLanding > 0 && iSub > iLanding,
    'the sub procedure row sits below the landing row (d-row-order: the cause reads first, this is the least urgent row)');
  assert.ok(iQueued < 0 || iSub < iQueued, 'and above the queued band, with the other status rows');
}
{
  const css = fs.readFileSync(path.join(STATIC, 'style.css'), 'utf8')
    .replace(/\/\*[\s\S]*?\*\//g, '');
  const own = [...css.matchAll(/([^{}]*)\{([^{}]*)\}/g)]
    .map(([, sel, body]) => ({sel: sel.trim(), body}))
    .filter((r) => r.sel.split(',').map((x) => x.trim()).includes('.term-subproc'));
  assert.equal(own.length, 1, 'exactly one rule for .term-subproc itself, found ' + own.length);
  assert.match(own[0].body, /width:\s*\d+px/, 'the button has a FIXED width: got `' + own[0].body + '`');
  assert.match(own[0].body, /height:\s*\d+px/, 'and a fixed height -- it is one row item like the rest');
  assert.doesNotMatch(own[0].body, /max-width:\s*260px/,
    'the old 260px cap let the box grow with its label; the label is gone and the cap with it');
  assert.doesNotMatch(own[0].body, /text-overflow:\s*ellipsis/,
    'nothing is ellipsised in the bar any more -- there is no text to cut');
}

// The notice card is placed below the LAST status bar on screen
// (`noticeStripTop()` walks NOTICE_BARS). A row missing from that list starts
// under the header, while the card is placed under the header's bottom edge --
// so the card lands on top of the row (s7446-f, CHANGES REQUESTED @
// 9e6649901). Every row in the band is registered, and the assertion is the
// same shape landingwait_check.js uses for the fatal and landing rows.
{
  const appJs = fs.readFileSync(path.join(STATIC, 'app.js'), 'utf8');
  assert.match(appJs, /"#term-fatal-row", "#term-landing-row", "#term-subproc-row"/,
    'the sub procedure row must be in app.js NOTICE_BARS: an unregistered row starts under the header and the notice card is placed on top of it');
}

// -- 3/4. the real code: the screen and a tile -------------------------------
const screenBtn = new Element('button');
screenBtn.className = 'term-subproc hidden';
const screenRow = new Element('div');
screenRow.className = 'status-line status-line-neutral hidden';
const tileBtn = new Element('button');
tileBtn.className = 'term-subproc hidden';
const tileHead = new Element('div');
tileHead.className = 'canvas-tile-head';
const tile = new Element('div');
tile.dataset.session = 's2';
tile.appendChild(tileHead);
tileHead.appendChild(tileBtn);

const applied = new Map();
const hidden = [];
const opened = [];
const ctx = vm.createContext({
  document: {
    createElement: (t) => new Element(t),
    createTextNode: (s) => { const n = new Element('#text'); n.textContent = s; return n; },
    getElementById: (id) => (id === 'term-subproc' ? screenBtn
      : id === 'term-subproc-row' ? screenRow : null),
  },
  StatusRow: {
    apply(box, spec) { applied.set(box, spec); box.className = box.className.replace(/\bhidden\b/g, '').trim(); },
    hide(box) { hidden.push(box); box.className = (box.className + ' hidden').trim(); },
  },
  SessionHeader: {
    mounts: [{primed: false, root: tileHead, find: (n) => (n === 'term-subproc' ? tileBtn : null)}],
  },
  toggleSplitPane: (k) => opened.push(k),
  URL, console, JSON, queueMicrotask, localStorage: {getItem: () => null, setItem: () => {}},
});
vm.runInContext('var cflow2RailCache = {}; var currentName = "s1";', ctx);
vm.runInContext(fs.readFileSync(path.join(STATIC, 'subprocs.js'), 'utf8'), ctx);

const fell = {id: 'c2', procedure: 'improv-work-v2', label: 'work', mode: 'inline', by: 'agent',
  fallback: {cause: 'memory pressure'}};
const plain = {id: 'c3', procedure: 'improv-x-v2', label: 'round/item', mode: 'fork', by: 'agent',
  fork: {status: 'running', session: 's1-qf1'}};

// nothing to say -> hidden, row hidden, aria says closed
ctx.SubprocUi.header();
assert.ok(screenBtn.classList.contains('hidden'), 'no call -> the button is hidden');
assert.equal(screenBtn.getAttribute('aria-expanded'), 'false', 'and says so');

vm.runInContext('cflow2RailCache = ' + JSON.stringify({
  s1: {cwd: '/w', subprocs: [fell]},
  s2: {cwd: '/w', subprocs: [plain]},
}) + ';', ctx);
ctx.SubprocUi.header();

// 1. the bar carries a glyph, not the procedure's name
assert.ok(!screenBtn.classList.contains('hidden') && screenBtn.classList.contains('fallback'),
  'a fallback is amber on the button');
assert.ok(screenBtn.textContent.length <= 2, 'the bar\'s text is a glyph, got `' + screenBtn.textContent + '`');
assert.equal(screenBtn.textContent, '⤷⚠', 'the glyph, with the fallback marker');
assert.ok(!screenBtn.textContent.includes('improv-work-v2'),
  'the procedure name must NOT be in the bar -- that label is the width this round gives back');
assert.ok(screenBtn.title.includes('improv-work-v2') && screenBtn.title.includes('memory pressure'),
  'the button\'s title still says what it is and what fell back');

// 3. the press toggles the row, and the row is the sentence
assert.equal(applied.size, 0, 'a closed button paints no row');
const stopped = screenBtn.fire('click');
assert.equal(stopped, true, 'the press stops at the control (a tile copy must not reach the canvas forward path)');
assert.equal(screenBtn.getAttribute('aria-expanded'), 'true', 'the press opens');
const row = applied.get(screenRow);
assert.ok(row, 'pressing the button paints #term-subproc-row');
assert.ok(row.text.includes('sub procedure improv-work-v2 (call c2) from task work'),
  'the row carries the words the bar gave up: got `' + row.text + '`');
assert.ok(row.text.includes('mode: fork→inline'), 'and the mode, cause included');
assert.match(row.title, /fork failed, running inline: memory pressure/, 'the whole detail is the row\'s title');
assert.equal((row.actions || []).length, 1, 'the row offers the pane, which the button no longer opens');
assert.deepEqual(opened, [], 'the button itself does not open the pane any more');
row.actions[0].onClick();
assert.deepEqual(opened, ['subprocs'], 'the row\'s action does');

screenBtn.fire('click');
assert.equal(screenBtn.getAttribute('aria-expanded'), 'false', 'a second press closes');
assert.ok(hidden.includes(screenRow), 'and the row goes away');

// 4. a tile's copy: its own row inside the tile's header host, its own session
const tileRow = tileHead.querySelector('.tile-subproc-row');
assert.ok(tileRow, 'the tile\'s copy gets a row inside .canvas-tile-head');
assert.ok(tileRow.classList.contains('hidden'), 'the tile\'s row starts closed, like the screen\'s');
const tileStopped = tileBtn.fire('click');
assert.equal(tileStopped, true,
  'a tile button press stops at the control -- the tile header\'s forward path sets location.hash (th-e4f8bf m-9af756d3)');
assert.equal(tileBtn.getAttribute('aria-expanded'), 'true', 'the tile button toggles too');
assert.equal(tileRow.classList.contains('hidden'), false,
  'the tile\'s row is painted from the tile\'s OWN session data (s2), not the selected one');
const tileApplied = applied.get(tileRow);
assert.ok(tileApplied && tileApplied.text.includes('improv-x-v2'),
  'the tile row carries the tile session\'s procedure: got `' + (tileApplied && tileApplied.text) + '`');
assert.ok(!tileApplied.text.includes('improv-work-v2'), 'and not the selected session\'s');
assert.equal(tileBtn.textContent, '⤷', 'the tile\'s button is the same glyph, no label');

console.log('subproc row: one icon button in the bar, the sentence on the row it toggles');
