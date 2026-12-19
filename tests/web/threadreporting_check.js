/* Thread reporting mode's two controls (claunch-4bm7l): the Packs pane's
   line (real packs-pane.js) and the detail panel's toggle (app.js
   sessThreadReporting, sliced). Both act only through ThreadReporting.set --
   the pane's own send (POST {pack: thread-reporting}) and drop (DELETE
   ?pack=thread-reporting) -- and both read the daemon's one state field,
   `thread_reporting` {on, why}. A change made in either is announced and the
   other reads again, so they always agree, in both directions. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const STATIC = path.join(__dirname, '../../src/claude_launcher/web/static');
const app = fs.readFileSync(path.join(STATIC, 'app.js'), 'utf8');
function slice(from, to) {
  const a = app.indexOf(from);
  const b = app.indexOf(to, a + 1);
  if (a < 0 || b < 0 || b <= a) throw new Error(`cannot slice ${from} .. ${to}`);
  return app.slice(a, b);
}

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.attributes = {}; this.dataset = {}; this.textContent = ''; this.parent = null; this.handlers = {}; this.className = ''; }
  append(...items) { for (const i of items) { if (typeof i === 'object') i.parent = this; this.children.push(i); } }
  appendChild(c) { this.append(c); return c; }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(kind, fn) { (this.handlers[kind] ||= []).push(fn); }
  contains(other) { for (let n = other; n; n = n.parent) if (n === this) return true; return false; }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this); this.parent = null; }
}
function walk(n, out = []) { out.push(n); for (const c of n.children || []) if (typeof c === 'object') walk(c, out); return out; }
function text(n) { return walk(n).map(e => e.textContent).join(' '); }
function find(root, pred) { return walk(root).find(pred); }
const flush = async () => { for (let i = 0; i < 4; i++) await new Promise(r => setTimeout(r, 0)); };

/* The daemon, as far as these controls see it: one record of the state. */
let given = true;          // the opening carried the pack
let held = false;
let off = false;
function state() {
  if (held) return {on: true, why: 'sent'};
  if (given) return off ? {on: false, why: 'off'} : {on: true, why: 'opening'};
  return {on: false, why: 'absent'};
}
const calls = [];
async function api(raw, opts = {}) {
  const url = new URL(raw, 'http://test');
  const method = opts.method || 'GET', body = opts.body ? JSON.parse(opts.body) : null;
  calls.push({path: url.pathname, pack: url.searchParams.get('pack'), method, body});
  let result;
  if (url.pathname === '/api/sessions/w1/rebrief') result = {block: 'brief'};
  else if (url.pathname === '/api/sessions/w1/packs' && method === 'GET') {
    const available = given ? [] : [{id: 'thread-reporting', kind: 'sent', source: 'package', lines: 30,
                                      text_id: 'ttt', ...(held ? {held: {text_id: 'ttt'}} : {})}];
    result = {session: 'w1', given: [], available, sent: [], thread_reporting: state()};
  } else if (url.pathname === '/api/sessions/w1/packs' && method === 'POST') {
    assert.strictEqual(body.pack, 'thread-reporting');
    if (given) off = false; else held = true;
    result = {ok: true, pack: body.pack, delivered: true, thread_reporting: state()};
  } else if (url.pathname === '/api/sessions/w1/packs' && method === 'DELETE') {
    assert.strictEqual(url.searchParams.get('pack'), 'thread-reporting');
    held = false; if (given) off = true;
    result = {ok: true, dropped: true, thread_reporting: state()};
  } else return {ok: false, status: 404, json: async () => ({error: 'no route'})};
  return {ok: true, json: async () => result};
}

const bus = new EventTarget();
let refreshes = 0;
const ctx = vm.createContext({
  document: {createElement: tag => new Element(tag), createTextNode: t => { const n = new Element('#text'); n.textContent = t; return n; }},
  api, URL, console, CustomEvent, confirm: () => true,
  addEventListener: bus.addEventListener.bind(bus),
  removeEventListener: bus.removeEventListener.bind(bus),
  dispatchEvent: bus.dispatchEvent.bind(bus),
  refreshSessions: async () => { refreshes++; },
});
vm.runInContext(fs.readFileSync(path.join(STATIC, 'packs-pane.js'), 'utf8'), ctx);
vm.runInContext([
  slice('function el(tag, cls, text) {', '/* `node`, with the values'),
  slice('function sessThreadReporting(s) {', '/* ---- temporary instructions'),
].join('\n') + '\nglobalThis.sessThreadReporting = sessThreadReporting;', ctx);

/* The detail panel draws from the row the poll brings; the poll is modelled
   by reading the state again on every refreshSessions. */
function panel() { return ctx.sessThreadReporting({name: 'w1', thread_reporting: state()}); }
function paneLine(host) { return find(host, e => e.className === 'packs-line' && e.dataset.reporting); }
function paneButton(host) { return find(host, e => e.tag === 'button' && /turn (on|off)/.test(e.textContent)); }
function panelButton(box) { return find(box, e => e.tag === 'button'); }

(async () => {
  const target = new Element('div');
  ctx.PacksPane.mount(target, 'w1');
  await flush();
  const host = target.children[0];

  // Both start from the same state: the opening's pack, on.
  assert.strictEqual(paneLine(host).dataset.reporting, 'on');
  assert.ok(text(paneLine(host)).includes('the opening carried the pack'));
  let box = panel();
  assert.strictEqual(box.dataset.reporting, 'on');
  assert.strictEqual(panelButton(box).textContent, 'Turn off');

  // Panel off -> the pane's DELETE; the pane reads again and shows off.
  const before = refreshes;
  await panelButton(box).handlers.click[0]();
  await flush();
  assert.ok(calls.some(c => c.method === 'DELETE' && c.pack === 'thread-reporting'));
  assert.strictEqual(paneLine(host).dataset.reporting, 'off');
  assert.ok(text(paneLine(host)).includes("the opening's pack was turned off"));
  assert.ok(refreshes > before, 'the panel re-reads the rows');
  box = panel();
  assert.strictEqual(box.dataset.reporting, 'off');
  assert.strictEqual(panelButton(box).textContent, 'Turn on');

  // Pane on -> the same POST send; the panel re-reads and shows on.
  const r2 = refreshes;
  await paneButton(host).onclick();
  await flush();
  const post = calls.filter(c => c.method === 'POST').at(-1);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(post.body)), {pack: 'thread-reporting'});
  assert.strictEqual(paneLine(host).dataset.reporting, 'on');
  assert.ok(refreshes > r2, 'the pane announced the change');
  assert.strictEqual(panel().dataset.reporting, 'on');

  // A session without the pack: panel on sends and holds it; the pane follows.
  given = false; off = false; held = false;
  ctx.PacksPane.unmount();
  const t2 = new Element('div');
  ctx.PacksPane.mount(t2, 'w1');
  await flush();
  const h2 = t2.children[0];
  assert.strictEqual(paneLine(h2).dataset.reporting, 'off');
  assert.ok(text(paneLine(h2)).includes('does not have the pack'));
  box = panel();
  await panelButton(box).handlers.click[0]();
  await flush();
  assert.strictEqual(held, true);
  assert.strictEqual(paneLine(h2).dataset.reporting, 'on');
  assert.ok(text(paneLine(h2)).includes('sent and is held'));
  assert.strictEqual(panel().dataset.reporting, 'on');

  // The pane's generic per-pack send also announces a change, so the panel
  // does not wait for the next poll when that pack is the thread-reporting one.
  const r3 = refreshes;
  const row = find(h2, e => e.tag === 'li' && e.dataset.pack === 'thread-reporting');
  assert.ok(row, 'the pack is listed in the pane');
  await find(row, e => e.tag === 'button' && e.textContent === 'drop').onclick();
  await flush();
  assert.ok(refreshes > r3, 'a generic drop is announced');
  assert.strictEqual(held, false);
  assert.strictEqual(panel().dataset.reporting, 'off');

  ctx.PacksPane.unmount();
  console.log('threadreporting_check ok');
})().catch(e => { console.error(e); process.exit(1); });
