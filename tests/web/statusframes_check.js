/* The four multi-line status strips draw through one frame
   (claunch-y3fxf.1.2, th-e4f8bf m-22f3a048).

   The user's words: 「이런 단순 상황 표시 UI는 전부 개별적으로 만들지 말고
   추상화하자. 닫기 버튼등도 공통으로 하고 색상과 kind 정도면 바꿔서 그리면
   될 것 같은데.」 Round 1 built status-row.js and moved the one-line rows
   (landing, fatal, notice, sub procedure) onto `StatusRow.apply`. This round
   takes the four that draw MORE than one line: #term-queued (a banner with a
   fold-out list and a "deliver now" press), #term-window (grant rows with
   verdict buttons and a load line), #term-timers (one chip per countdown)
   and #term-cflow (a question and its answer buttons).

   Those four keep their own body and their own `#term-*` layout -- the issue
   says 「동작은 그대로 두고 렌더 경로만 바꾼다」, and taking their children
   away would be a layout change. What they now share is the furniture:
   `StatusRow.frame(box, {kind, tone, title, dismiss, role})` owns the kind
   class, the role the tone implies, the hidden toggle and the press-to-close
   wiring. `StatusRow.hide(box)` takes one down.

   This check pins, and why each is a measurement:

     1. The frame contract against the real status-row.js in a vm: kind
        class, hidden, role from the tone, `role: "keep"` leaving a declared
        landmark alone, the title, and a press closing it when `dismiss:
        "click"`. It also pins the two things `frame` must NOT do -- add the
        one-line `.status-line` layout, or touch children -- because those are
        exactly the regressions a "move it onto the component" round makes.
     2. Each of the four renderers reaches the frame (`statusFrame(box, {...})`
        with its own kind) and hides through it (`statusFrameHide`). A renderer
        that hand-writes `classList.add("hidden")` again has left the shared
        path, and nothing else would notice.
     3. The four boxes stay in `app.js` NOTICE_BARS. The notice card is placed
        below the last bar on screen; a strip that drops out of that list
        starts under the header and the card lands on top of it (the same rule
        subprocrow_check.js measures for the row band).
     4. The strips keep their own palette: the frame is called without
        `palette: true` there, so #term-window's blue and #term-queued's amber
        keep coming from their own rules.
*/
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, '../../src/claude_launcher/web/static');

// -- the element stub the real status-row.js runs against -------------------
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
  /* The real DOMTokenList is iterable and status-row.js paints by filtering
     it (`[...box.classList]`); a stub without this throws on the first
     frame() and the check would be measuring the stub. */
  [Symbol.iterator]() { return this._set()[Symbol.iterator](); }
}

class Element {
  constructor(tag) {
    this.tag = tag; this.children = []; this.attributes = {}; this.dataset = {}; this.className = '';
    this.listeners = {};
    Object.defineProperty(this, 'classList', { value: new ClassList(this), enumerable: true });
  }
  appendChild(i) { this.children.push(i); return i; }
  setAttribute(n, v) { this.attributes[n] = String(v); }
  getAttribute(n) { return Object.prototype.hasOwnProperty.call(this.attributes, n) ? this.attributes[n] : null; }
  removeAttribute(n) { delete this.attributes[n]; }
  addEventListener(kind, fn) { (this.listeners[kind] ||= []).push(fn); }
  fire(kind, ev = {}) {
    let stopped = false;
    for (const fn of this.listeners[kind] || []) {
      fn({ preventDefault() {}, stopPropagation() { stopped = true; }, target: this, ...ev });
    }
    return stopped;
  }
}

const ctx = vm.createContext({
  document: {
    createElement: (t) => new Element(t),
    createTextNode: (s) => { const n = new Element('#text'); n.textContent = s; return n; },
  },
  setTimeout: (fn, ms) => ({ fn, ms }),   // the frame installs no timer; keep it inert if it ever does
  clearTimeout: () => {},
  WeakMap, JSON, String, Number, Object, Array, console,
});
vm.runInContext(fs.readFileSync(path.join(STATIC, 'status-row.js'), 'utf8'), ctx);
const { StatusRow } = ctx;
assert.ok(StatusRow && typeof StatusRow.frame === 'function',
  'status-row.js must export frame(): the four multi-line strips draw through it');

// -- 1. the frame contract --------------------------------------------------
{
  const box = new Element('div');
  box.className = 'hidden';
  box.setAttribute('role', 'status');
  const child = new Element('span');
  box.appendChild(child);

  StatusRow.frame(box, {kind: 'timer', tone: 'warn', title: 'the whole sentence'});
  assert.ok(box.classList.contains('kind-timer'), 'the frame wears the caller\'s kind class');
  assert.ok(!box.classList.contains('hidden'), 'and takes the strip up');
  assert.ok(!box.classList.contains('status-line'),
    'frame must NOT add the one-line .status-line layout -- these strips are laid out by their own #term-* rules');
  assert.ok(!box.classList.contains('status-line-warn'),
    'and no shared tone colour unless the caller asks for the palette (they paint themselves)');
  assert.equal(box.getAttribute('role'), 'status', 'a warn strip is a status, not an interruption');
  assert.equal(box.getAttribute('title'), 'the whole sentence', 'the title reaches the element');
  assert.deepEqual(box.children, [child],
    'frame must not touch children: the caller keeps its chips, rows and lists');

  // the tone decides the role: an error interrupts
  StatusRow.frame(box, {kind: 'window', tone: 'error'});
  assert.equal(box.getAttribute('role'), 'alert', 'an error strip is the alert role');
  assert.equal(box.getAttribute('title'), null, 'and a frame with no title clears the old one');
  assert.ok(!box.classList.contains('kind-timer') && box.classList.contains('kind-window'),
    'a repaint swaps the kind class instead of stacking them');

  // `role: "keep"` leaves a declared landmark alone (the cflow strip is a region)
  const region = new Element('div');
  region.className = 'hidden';
  region.setAttribute('role', 'region');
  StatusRow.frame(region, {kind: 'gate', tone: 'warn', role: 'keep'});
  assert.equal(region.getAttribute('role'), 'region',
    'role:keep must leave the labelled region #term-cflow declares -- replacing it drops a landmark');

  // palette: true is opt-in, and the tone then colours
  const pal = new Element('div');
  StatusRow.frame(pal, {kind: 'queued', tone: 'warn', palette: true});
  assert.ok(pal.classList.contains('status-line-warn'),
    'a caller that asks for the palette gets the shared tone colour');

  // dismiss: "click" closes the strip through the shared wiring
  const clicky = new Element('div');
  clicky.className = 'hidden';
  let closed = 0;
  StatusRow.frame(clicky, {kind: 'queued', dismiss: 'click', onDismiss: () => { closed += 1; }});
  assert.ok(clicky.classList.contains('status-clickable'), 'a press-to-close strip says so');
  clicky.fire('click');
  assert.ok(clicky.classList.contains('hidden'), 'and the press hides it');
  assert.equal(closed, 1, 'and tells the caller');

  Date.now = Date.now;   // no timers were installed by frame; nothing to unwind
}

// -- 2/3/4. the four call sites --------------------------------------------
const appJs = fs.readFileSync(path.join(STATIC, 'app.js'), 'utf8');

/* The renderer's own body: from its `function <name>(` to the next top-level
   `function `. A fixed span leaked into the next renderer and reported that
   one's `classList.add("hidden")` as this one's (measured, then fixed). */
function bodyOf(name) {
  const at = appJs.indexOf(`function ${name}(`);
  assert.ok(at > 0, `app.js must still define ${name}()`);
  const rest = appJs.slice(at + 1);
  const next = rest.indexOf('\nfunction ');
  return next < 0 ? rest : rest.slice(0, next);
}

const SITES = [
  ['renderTermQueued', 'queued'],
  ['renderTermWindow', 'window'],
  ['renderTermTimers', 'timer'],
  ['renderTermCflow', 'gate'],
];
for (const [fn, kind] of SITES) {
  const body = bodyOf(fn);
  assert.match(body, new RegExp(`StatusRow\\.frame\\(box, [\\s\\S]{0,220}?kind: "${kind}"`),
    `${fn} must draw through StatusRow.frame with kind "${kind}" -- that call is the whole point of this round`);
  assert.match(body, /StatusRow\.hide\(box\)/,
    `${fn} must take its strip down through StatusRow.hide, not by hand`);
  /* The guard is not decoration: a page can still be running an older cached
     status-row.js, and these four harnesses (queued_check, termwindow_check,
     termtimers_check, termcflow_check) slice each renderer out of app.js and
     run it with no StatusRow at all. Without the `typeof` check both would
     throw, and the behaviour they measure would stop being measurable.
     They are written inline rather than as one helper because a helper would
     have to be added to each slicing harness's dependency list -- and then
     those harnesses would no longer run against the base commit, which is the
     "옮기기 전 green, 옮긴 뒤 green" evidence this round owes. */
  assert.match(body, /typeof StatusRow\.frame === "function"/,
    `${fn} must guard the frame call (an older cached status-row.js has no frame())`);
  assert.match(body, /typeof StatusRow\.hide === "function"/,
    `${fn} must guard the hide call the same way`);
}

// The notice card is placed below the LAST bar on screen; a strip missing
// from this list starts under the header and the card covers it.
assert.match(appJs, /"#term-queued", "#term-window", "#term-timers", "#term-procs",\s*\n?\s*"#term-cflow"/,
  'all four strips must stay in NOTICE_BARS (a strip that drops out is drawn under the notice card)');

// 4. each strip keeps its own palette: no `palette: true` on these calls.
for (const [fn] of SITES) {
  assert.doesNotMatch(bodyOf(fn), /palette: true/,
    `${fn} paints itself today (#term-* rules, .tt-due, .tw-over, .focus-hold); asking for the shared palette would recolour it`);
}

console.log('status frames: four multi-line strips draw through one frame, each keeping its own body');
