/* status-row.js: one renderer for the session's one-line statuses.

   The person asked for this shape (th-e4f8bf m-22f3a048): every simple status
   line drawn by the same code, with the close button shared, changing only
   the colour and the kind. This harness pins the contract the six callers
   will lean on: the tone decides the class and the role, `dismiss` decides
   the way out, an action press is never a dismissal, and one box keeps one
   timer however often it is repainted. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const root = path.resolve(__dirname, '../..');

/* A tiny element model: enough of the DOM for status-row.js to draw into,
   and for this harness to press what it drew. */
function makeEl(tag) {
  const set = new Set();
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    children: [], dataset: {}, attrs: {}, listeners: {}, hidden: false,
    parentElement: null,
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
      const m = /^(?::scope\s*>\s*)?\.([\w-]+)$/.exec(sel || "");
      if (!m) return null;
      return this.children.find((c) => c.classList.contains(m[1])) || null;
    },
    fire(type, target) {
      for (const fn of this.listeners[type] || []) fn({ target: target || this, stopPropagation() {} });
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
/* setTimeout/clearTimeout are captured so the ttl can be driven by hand: a
   real two-second wait in a harness is a flake, not a measurement. */
let timers = [], nextId = 1;
const sandbox = {
  console, Date, setTimeout(fn, ms) { timers.push({ id: nextId, fn, ms }); return nextId++; },
  clearTimeout(id) { timers = timers.filter((t) => t.id !== id); },
  document: { createElement: (t) => makeEl(t) },
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(root, 'src/claude_launcher/web/static/status-row.js'), 'utf8'), sandbox);
const StatusRow = sandbox.StatusRow;
assert.ok(StatusRow && typeof StatusRow.apply === "function", 'status-row.js exposes StatusRow.apply');

function box() { return makeEl("div"); }

// 1. tone -> class and role. The caller's tone is the ONLY source of colour;
//    kind may add a class but must not override it.
let b = box();
StatusRow.apply(b, {kind: "notice", tone: "warn", text: "메모리 압박", dismiss: "none"});
assert.ok(b.classList.contains("status-line"), "every line carries the base class");
assert.ok(b.classList.contains("status-line-warn"), "the tone names the colour class");
assert.ok(b.classList.contains("kind-notice"), "the kind is kept for the icon/role");
assert.equal(b.getAttribute("role"), "status", "a non-error line announces as a status");
assert.equal(b.querySelector(".status-text").textContent, "메모리 압박",
  "the text is in the text part");

// 2. error is the one tone that interrupts, and it replaces the tone class
//    rather than piling up (a line repainted from warn to error keeps one).
StatusRow.apply(b, {kind: "fatal", tone: "error", text: "run start failed"});
assert.equal(b.getAttribute("role"), "alert", "an error line is an alert");
assert.ok(b.classList.contains("status-line-error"));
assert.ok(!b.classList.contains("status-line-warn"), "the previous tone class is gone");
assert.ok(!b.classList.contains("kind-notice"), "the previous kind class is gone");

// 3. title: the whole sentence where the line is ellipsised; dropped when the
//    caller stops passing one.
StatusRow.apply(b, {tone: "info", text: "짧게", title: "짧게 · 그리고 잘린 나머지"});
assert.equal(b.getAttribute("title"), "짧게 · 그리고 잘린 나머지");
StatusRow.apply(b, {tone: "info", text: "짧게"});
assert.equal(b.getAttribute("title"), null, "a line without a title has none");

// 4. dismiss: "click". A press on the text takes the line down; a press on an
//    action does not (the action is the reader's answer, not a dismissal).
let acted = 0;
b = box();
StatusRow.apply(b, {tone: "warn", text: "닫을 수 있는 줄", dismiss: "click",
  actions: [{label: "고치기", onClick: () => { acted += 1; }}]});
assert.ok(b.classList.contains("status-clickable"), "a clickable line says so in CSS");
b.fire("click", b.querySelector(".status-text"));
assert.ok(b.classList.contains("hidden"), "a press on the line hides it");
assert.equal(acted, 0, "the line's own press is not the action");
b = box();
StatusRow.apply(b, {tone: "warn", text: "닫을 수 있는 줄", dismiss: "click",
  actions: [{label: "고치기", onClick: () => { acted += 1; }}]});
b.children.find((c) => c.classList.contains("status-actions")).children[0].fire("click");
assert.equal(acted, 1, "the action press reaches its handler");
assert.ok(!b.classList.contains("hidden"), "an action press leaves the line up");

// 5. dismiss: "button" draws the ×, hides, and runs the caller's hook -- the
//    fatal row resolves the daemon record this way.
let dismissed = 0;
b = box();
StatusRow.apply(b, {kind: "fatal", tone: "error", text: "fatal: ...", dismiss: "button",
  onDismiss: () => { dismissed += 1; }});
const close = b.querySelector(".status-actions").children[0];
assert.equal(close.textContent, "×", "the shared close control is a ×");
close.fire("click");
assert.equal(dismissed, 1, "the caller's dismiss hook runs");
assert.ok(b.classList.contains("hidden"), "the × hides the line");

// 6. ttl: "click" keeps the timer (the line closes by itself too); a repaint
//    clears the previous one so the older ttl cannot take a newer line down,
//    and a press clears it as well -- a timer left armed would take down the
//    NEXT line that lands in the same box.
b = box();
timers = [];
StatusRow.apply(b, {tone: "info", text: "알림", dismiss: "click", ttl: 60});
assert.equal(timers.length, 1, "a clickable line with a ttl schedules one timer");
b.fire("click", b.querySelector(".status-text"));
assert.equal(timers.length, 0, "a press clears the ttl it was racing");
b = box();
timers = [];
StatusRow.apply(b, {tone: "info", text: "알림", dismiss: "click", ttl: 60});
StatusRow.apply(b, {tone: "info", text: "새 알림", dismiss: "click", ttl: 60});
assert.equal(timers.length, 1, "the repaint replaced the timer instead of adding one");
timers[0].fn();
assert.ok(b.classList.contains("hidden"), "the ttl closes the line");
// "none" schedules nothing: the caller closes it.
b = box();
timers = [];
StatusRow.apply(b, {tone: "neutral", text: "상시 줄", dismiss: "none"});
assert.equal(timers.length, 0, "a caller-closed line has no timer");

// 7. empty text hides rather than drawing an empty line -- a renderer with
//    nothing to say calls apply with "" and gets the hidden state.
b = box();
StatusRow.apply(b, {tone: "info", text: ""});
assert.ok(b.classList.contains("hidden"), "no text means no line");
StatusRow.hide(b);
assert.ok(b.classList.contains("hidden"));

// 8. the host's own classes survive: a notice bar keeps `term-notice` (its
//    placement), which is what lets one component draw an overlay and a row.
b = makeEl("div");
b.className = "term-notice";
StatusRow.apply(b, {kind: "notice", tone: "warn", text: "세션 생성 fallback: …", dismiss: "click"});
assert.ok(b.classList.contains("term-notice"), "the host class is kept");
assert.ok(b.classList.contains("status-line-warn"));

// 9. index.html loads it, and the row elements the session screen needs are
//    in the page (the band under the header), not inside the header template.
const html = fs.readFileSync(path.join(root, 'src/claude_launcher/web/static/index.html'), 'utf8');
assert.match(html, /<script src="static\/status-row\.js"><\/script>/,
  'index.html loads status-row.js');
assert.match(html, /<div id="term-fatal-row" class="status-line[^"]*hidden"><\/div>/,
  'the fatal row exists under the header');
assert.match(html, /<div id="term-landing-row" class="status-line[^"]*hidden"><\/div>/,
  'the landing detail row exists under the header');
// The header itself carries no inline block any more (th-e4f8bf): the
// landing disclosure holds a summary and nothing else.
const landing = html.match(/<details id="term-landing"[\s\S]*?<\/details>/);
assert.ok(landing, '#term-landing is still a disclosure');
assert.doesNotMatch(landing[0], /<pre>/, 'no inline <pre> panel inside the header');
assert.match(landing[0], /aria-controls="term-landing-row"/, 'the control names the row it opens');

// 10. The one caller this round moves: the terminal notice bar. It must go
//     through the component with the press-to-close dismissal and keep the
//     whole sentence the daemon cut on `title`; and the fatal badge must put
//     the error sentence into its row, sharing one resolver with the badge's
//     own ×.
const app = fs.readFileSync(path.join(root, 'src/claude_launcher/web/static/app.js'), 'utf8');
const notice = app.match(/function showTermNotice\(msg\) \{[\s\S]*?\n\}/);
assert.ok(notice, 'showTermNotice is still one function');
assert.match(notice[0], /StatusRow\.apply\(bar, \{/, 'the notice bar is drawn by the component');
assert.match(notice[0], /dismiss: "click"/, 'a press on the notice closes it');
assert.match(notice[0], /title: text/, 'the whole sentence stays on the title');
const fatal = app.match(/function renderTermFatal\(\) \{[\s\S]*?\n\}/);
assert.ok(fatal, 'renderTermFatal is still one function');
assert.match(fatal[0], /StatusRow\.apply\(row, \{\n\s*kind: "fatal"/,
  'the fatal row is drawn by the component as a fatal kind');
assert.match(fatal[0], /rec\.message/, 'the row carries the error sentence, not only the badge');
assert.match(app, /async function resolveStartFailure\(rec\)/,
  'one resolver serves the badge and the row');

console.log('status row: tone, role, title, click/button/auto dismissal, actions and host classes passed');
