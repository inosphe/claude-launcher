/* A gds6 page link card in the threads pane (thread_link_card, claunch-qssy1).

   The daemon keeps the workspace and a hash route in `data.link_card` and
   attaches `links` (the screen at every public address it is set with) on
   the read. What this harness pins is the pane's side:

     fields   -- the card draws its title, workspace and fields as text.
     one      -- one address: an 열기 link to it and no address list.
     many     -- two or more: a list of the addresses; choosing one moves the
                 link and is kept in localStorage; a kept name is chosen on
                 the next draw.
     safe     -- the link opens in a new tab with rel=noopener; a link that is
                 not http(s) is not used, and a card without links says why.
     body     -- the card stands in place of the body's text form.
     recheck  -- 다시 확인 (claunch-qssy1.2) posts the card's link-recheck;
                 a 200 redraws the card from the answer with a note, and the
                 button stays off for the daemon's gap (or its retry_after);
                 a refusal says why and keeps the card.

   The daemon side is measured in tests/test_thread_link_cards.py.
*/
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

class Node {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.dataset = {};
    this.listeners = {};
    this._text = '';
    this._classes = new Set();
    this.attrs = {};
    this.style = {
      _v: {},
      setProperty(k, v) { this._v[k] = v; },
      removeProperty(k) { delete this._v[k]; },
      getPropertyValue(k) { return this._v[k] || ''; },
    };
    this.classList = {
      add: (c) => { for (const x of String(c).split(/\s+/).filter(Boolean)) this._classes.add(x); },
      remove: (c) => { this._classes.delete(c); },
      contains: (c) => this._classes.has(c),
      toggle: (c, on) => {
        const want = on === undefined ? !this._classes.has(c) : !!on;
        want ? this._classes.add(c) : this._classes.delete(c);
        return want;
      },
    };
  }
  get className() { return [...this._classes].join(' '); }
  set className(v) { this._classes = new Set(String(v || '').split(/\s+/).filter(Boolean)); }
  get lastChild() { return this.children[this.children.length - 1] || null; }
  get firstChild() { return this.children[0] || null; }
  append(...nodes) { for (const n of nodes) { n.parent = this; this.children.push(n); } }
  appendChild(n) { n.parent = this; this.children.push(n); return n; }
  replaceChildren(...nodes) { this.children = nodes; for (const n of nodes) n.parent = this; }
  replaceWith(n) {
    const p = this.parent;
    if (!p) return;
    p.children[p.children.indexOf(this)] = n;
    n.parent = p;
  }
  remove() {
    this._removed = true;
    const p = this.parent;
    if (p && p.children) p.children = p.children.filter(c => c !== this);
  }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k.startsWith('data-')) this.dataset[k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = String(v);
  }
  set href(v) { this.attrs.href = String(v); }
  get href() { return this.attrs.href || ''; }
  getAttribute(k) { return this.attrs[k] === undefined ? null : this.attrs[k]; }
  closest(sel) {
    if (sel === 'a[href]' && this.tagName === 'A' && this.attrs.href) return this;
    return this.parent && this.parent.closest ? this.parent.closest(sel) : null;
  }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  all(pred, out = []) {
    for (const c of this.children) { if (pred(c)) out.push(c); c.all(pred, out); }
    return out;
  }
  byClass(cls) { return this.all(c => c.className.split(' ').includes(cls)); }
  querySelectorAll(sel) { return this.byClass(sel.replace(/^\./, '')); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const host = new Node('div');
// The daemon records a card's new status in place and moves the thread's
// updated_at, not its last_seq (claunch-f2vpy): `stamp` and `firstState` are
// what the fake daemon answers now.
let stamp = '2026-12-18T10:00:00+00:00';
let firstState = undefined;
let rev = 'r1';
const trow = (id, session) => ({
  id, session, title: `title ${id}`, status: 'open', updated_at: stamp,
  last_seq: 4, agent_read: 4, user_read: 4, user_unread: 0, agent_unread: 0,
  open_asks: 0, open_ask_seq: null, open_ask_id: null, messages: 4, excerpt: 'x', last: null,
});
const msg = (seq, id, thread, body, extra = {}) =>
  ({seq, id, thread, body, author: 'agent', at: '2026-12-18T10:00:00+00:00', kind: 'message', ...extra});

const tid = 'th-0000b1';
const route = '#/frames/f1?tab=delivery&decision=impl.44b7';
const base = {workspace: 'shelter-zero', path: route, title: '결정 하나', question: '앞점 연장?',
              recommendation: 'extend-front-point', scope_id: 'sc-1', scope_title: '전투', decision: 'impl.44b7'};
const two = [{name: 'LAN', url: 'https://yusanghyun-d06:8443/t/gds6/w/shelter-zero/plane/' + route},
             {name: 'relay', url: 'https://relay.example/t/gds6/w/shelter-zero/plane/' + route}];
const textForm = '**[gds6 링크] 결정 하나**\n- 질문: 앞점 연장?';
const stored = {};
// The recheck's answers, and the timers the card sets: held (not run) while
// `holdTimers` is on, so the button's wait can be read and then run.
const rechecks = [];
let recheckAnswer = null;
let holdTimers = false;
const timers = [];

const ctx = vm.createContext({
  document: { hidden: false, addEventListener: () => {}, createElement: t => new Node(t) },
  localStorage: { getItem: (k) => (k in stored ? stored[k] : null), setItem: (k, v) => { stored[k] = String(v); },
                  removeItem: (k) => { delete stored[k]; } },
  URL, URLSearchParams, Date, Math, Number, String, JSON, Object, Array, Set, Map, Promise,
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout: (fn, ms) => { if (holdTimers) { timers.push({fn, ms}); return 0; } if (fn) fn(); return 0; },
  CustomEvent: class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } },
  dispatchEvent: () => true,
  api: async (url, opts = {}) => {
    const u = String(url);
    if (u.endsWith('/link-recheck')) {
      rechecks.push([opts.method, u]);
      const [status, doc] = recheckAnswer;
      return {ok: status === 200, status, json: async () => doc};
    }
    if (u.startsWith('/api/threads?')) {
      return {ok: true, status: 200, json: async () => ({
        session: 's1', threads: [trow(tid, 's1')], guest_threads: [], asks: [],
        open: 1, agent_seq: 4, hold: null, rev,
      })};
    }
    return {ok: true, status: 200, json: async () => ({
      thread: trow(tid, 's1'),
      messages: [
        msg(1, 'm-00000021', tid, '리드\n\n' + textForm,
            {data: {link_card: {...base, lead: '리드', links: [two[0]], state: firstState}}}),
        msg(2, 'm-00000022', tid, textForm,
            {data: {link_card: {...base, links: two, state: {status: 'answered', answer: {option: 'extend-front-point'}}}}}),
        msg(3, 'm-00000023', tid, textForm,
            {data: {link_card: {...base, links: [], why: '공개 주소가 없다'}}}),
        msg(4, 'm-00000024', tid, textForm,
            {data: {link_card: {...base, links: [{name: 'bad', url: 'javascript:alert(1)'}]}}}),
      ],
      has_older: false, agent_seq: 4, hold: null,
    })};
  },
});
ctx.globalThis = ctx;
ctx.mdInto = (el, text) => { el.append(Object.assign(new Node('span'), {_text: String(text || '')})); };
const source = fs.readFileSync(
  path.join(__dirname, '../../src/claude_launcher/web/static/threads-pane.js'), 'utf8');
vm.runInContext(source, ctx);
const pane = ctx.ThreadsPane;
const tick = () => new Promise(r => setImmediate(r));
const settle = async () => { for (let i = 0; i < 8; i++) await tick(); };

(async () => {
  pane.mount(host, 's1', {api: ctx.api});
  await settle();
  const bubble = (mid) => host.byClass('th-msg').find(b => b.dataset.mid === mid);

  // fields
  const one = bubble('m-00000021');
  const card = one.byClass('th-link')[0];
  assert.ok(card, 'the link card is drawn');
  assert.strictEqual(card.byClass('th-link-title')[0].textContent, '결정 하나');
  assert.strictEqual(card.byClass('th-link-where')[0].textContent, 'gds6 shelter-zero');
  assert.strictEqual(card.byClass('th-link-question')[0].textContent, '앞점 연장?');
  assert.strictEqual(card.byClass('th-link-recommendation')[0].textContent, 'extend-front-point');
  assert.strictEqual(card.byClass('th-link-scope')[0].textContent, 'sc-1 전투');
  assert.strictEqual(card.byClass('th-link-path')[0].textContent, '/w/shelter-zero/plane/' + route);

  // one: a link, no list
  const open1 = card.byClass('th-link-open')[0];
  assert.strictEqual(open1.tagName, 'A');
  assert.strictEqual(open1.href, two[0].url, `the link is the daemon's (got ${open1.href})`);
  assert.strictEqual(open1.target, '_blank');
  assert.ok(String(open1.rel).split(' ').includes('noopener'), 'opened with rel=noopener');
  assert.strictEqual(card.byClass('th-link-addr').length, 0, 'one address draws no list');

  // body: the lead only
  const text = one.byClass('th-msg-body').map(b => b.textContent).join('');
  assert.ok(text.includes('리드') && !text.includes('[gds6 링크]'), `only the lead is drawn (got ${text})`);
  assert.strictEqual(bubble('m-00000022').byClass('th-msg-body').length, 0, 'no lead, no body');

  // many: a list; a choice moves the link and is kept
  const many = bubble('m-00000022').byClass('th-link')[0];
  const select = many.byClass('th-link-addr')[0];
  assert.ok(select, 'two addresses draw a list');
  assert.deepStrictEqual(select.children.map(o => o.textContent), ['LAN', 'relay']);
  const open2 = many.byClass('th-link-open')[0];
  assert.strictEqual(open2.href, two[0].url, 'the first address is chosen by default');
  select.value = '1';
  select.listeners.change.forEach(fn => fn());
  assert.strictEqual(open2.href, two[1].url, 'the choice moves the link');
  assert.strictEqual(stored['claunch.threads.linkAddress'], 'relay', 'the choice is kept by name');
  assert.strictEqual(many.byClass('th-link-state')[0].textContent, '답함: extend-front-point');

  // safe: no links -> why; a non-http link is not used
  const none = bubble('m-00000023').byClass('th-link')[0];
  assert.strictEqual(none.byClass('th-link-open')[0].href, '', 'no link without an address');
  assert.strictEqual(none.byClass('th-link-why')[0].textContent, '공개 주소가 없다');
  const bad = bubble('m-00000024').byClass('th-link')[0];
  assert.strictEqual(bad.byClass('th-link-open')[0].href, '', 'a javascript: link is not used');

  // a kept choice is used on the next draw
  const host2 = new Node('div');
  pane.mount(host2, 's1', {api: ctx.api});
  await settle();
  const again = host2.byClass('th-msg').find(b => b.dataset.mid === 'm-00000022').byClass('th-link')[0];
  assert.strictEqual(again.byClass('th-link-open')[0].href, two[1].url, 'the kept address is chosen');
  assert.strictEqual(again.byClass('th-link-addr')[0].value, '1');

  // in place (claunch-f2vpy): the daemon records 'answered' on the first card
  // and moves updated_at only; the open pane reads the thread again and the
  // badge changes without a reload.
  const badge = () => host2.byClass('th-msg').find(b => b.dataset.mid === 'm-00000021')
    .byClass('th-link')[0].byClass('th-link-state');
  assert.strictEqual(badge().length, 0, 'a card with no state shows no badge');
  firstState = {status: 'answered', answer: {option: 'extend-front-point'}};
  stamp = '2026-12-18T10:05:00+00:00';
  rev = 'r2';
  pane.refresh();
  await settle();
  assert.strictEqual(badge().length, 1, 'the re-read draws the badge');
  assert.strictEqual(badge()[0].textContent, '답함: extend-front-point');

  // recheck (claunch-qssy1.2)
  holdTimers = true;
  const linkOf2 = () => host2.byClass('th-msg').find(b => b.dataset.mid === 'm-00000022').byClass('th-link')[0];
  const press = async () => {
    const b = linkOf2().byClass('th-link-recheck')[0];
    b.listeners.click.forEach(fn => fn());
    await settle();
  };
  assert.strictEqual(linkOf2().byClass('th-link-recheck')[0].textContent, '다시 확인');
  assert.strictEqual(linkOf2().byClass('th-link-recheck')[0].tagName, 'BUTTON');
  recheckAnswer = [200, {result: 'changed', checked_at: '2026-12-18T10:06:07.123Z',
                         card: {...base, links: two, state: {status: 'gone', reason: '닫힌 결정'}}}];
  await press();
  assert.deepStrictEqual(rechecks, [['POST', `/api/threads/${tid}/messages/m-00000022/link-recheck`]]);
  assert.strictEqual(linkOf2().byClass('th-link-state')[0].textContent, '사라짐: 닫힌 결정',
                     'the card is redrawn from the answer');
  assert.strictEqual(linkOf2().byClass('th-link-note')[0].textContent, '상태가 바뀌었습니다 10:06:07');
  assert.strictEqual(linkOf2().byClass('th-link-recheck')[0].disabled, true, 'off for the gap');
  assert.deepStrictEqual(timers.map(t => t.ms), [10000]);
  timers.splice(0).forEach(t => t.fn());
  assert.strictEqual(linkOf2().byClass('th-link-recheck')[0].disabled, false, 'on again after the gap');

  recheckAnswer = [200, {result: 'unchanged', checked_at: '2026-12-18T10:07:00Z',
                         card: {...base, links: two, state: {status: 'gone', reason: '닫힌 결정'}}}];
  await press();
  assert.strictEqual(linkOf2().byClass('th-link-note')[0].textContent, '변화 없음 10:07:00');
  timers.splice(0).forEach(t => t.fn());

  recheckAnswer = [429, {error: '이 카드는 7초 뒤에 다시 확인할 수 있다', retry_after: 7}];
  await press();
  const note = linkOf2().byClass('th-link-note')[0];
  assert.strictEqual(note.textContent, '확인하지 못했습니다: 이 카드는 7초 뒤에 다시 확인할 수 있다');
  assert.ok(note.classList.contains('th-link-note-err'));
  assert.strictEqual(linkOf2().byClass('th-link-state')[0].textContent, '사라짐: 닫힌 결정', 'a refusal keeps the card');
  assert.strictEqual(linkOf2().byClass('th-link-recheck')[0].disabled, true);
  assert.deepStrictEqual(timers.map(t => t.ms), [7000], 'the wait is the daemon\'s retry_after');
  timers.splice(0).forEach(t => t.fn());
  assert.strictEqual(linkOf2().byClass('th-link-recheck')[0].disabled, false);

  recheckAnswer = [503, {error: 'gds6 서버 목록을 읽는 중이다: 잠시 뒤 다시 확인한다'}];
  await press();
  assert.strictEqual(linkOf2().byClass('th-link-note')[0].textContent,
                     '확인하지 못했습니다: gds6 서버 목록을 읽는 중이다: 잠시 뒤 다시 확인한다');
  assert.strictEqual(rechecks.length, 4);
  holdTimers = false;

  console.log('threadslinkcard_check ok');
})().catch((e) => { console.error(e); process.exit(1); });
