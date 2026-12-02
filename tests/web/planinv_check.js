const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

/* Just enough of the DOM to hold a focus: focus()/blur() move
   document.activeElement, a redraw detaches what was in it (and with it the
   focus, as the browser does), and focusout bubbles up to the pane root,
   which is where plan-pane.js listens for it. */
class Element {
  constructor(tag, doc) {
    this.tag = tag; this.doc = doc || null;
    this.children = []; this.attributes = {}; this.textContent = ''; this.value = '';
    this.parent = null; this.scrollTop = 0; this.listeners = {};
  }
  get tagName() { return this.tag.toUpperCase(); }
  get parentNode() { return this.parent; }
  append(...items) { for (const i of items) { if (typeof i === 'object') i.parent = this; this.children.push(i); } }
  appendChild(c) { this.append(c); return c; }
  replaceChildren(...items) {
    const hadFocus = this.doc && this.doc.activeElement && this.contains(this.doc.activeElement);
    this.children = []; this.scrollTop = 0;
    if (hadFocus) this.doc.activeElement = null;
    this.append(...items);
  }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
  contains(other) { for (let n = other; n; n = n.parent) if (n === this) return true; return false; }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this); this.parent = null; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  focus() { if (this.doc) this.doc.activeElement = this; }
  scrollIntoView() { this.scrolled = (this.scrolled || 0) + 1; }
  blur() {
    if (this.doc && this.doc.activeElement === this) this.doc.activeElement = null;
    this.dispatch('focusout');
  }
  dispatch(type) { for (let n = this; n; n = n.parent) (n.listeners[type] || []).forEach(fn => fn({type, target: this})); }
}


/* Real plan-pane.js, invariant and stance sections (claunch-sq0g4.2). The
   fake request answers the way plan/store.py does for the user's side: a
   ruling sets `result` (revise sets `revision_requested` and clears it, and
   turns an obvious item into a judgment one with `class_was`), a stance
   click sets the level and `by: user`. Checked: what each state draws and
   which rulings are offered, a revise without a note sends nothing, the
   bodies posted, a ruling taken back after it was given, the `by` chip, a
   sealed round drawn without controls, and a plan without either section
   drawn as before. */
const calls = [];
let rev = 10;
const inv = (id, title, cls, extra = {}) => ({id, kind: 'invariant', title, detail: '', class: cls, rev: 1, result: null, ...extra});
let plan;
function reset() {
  plan = {
    session: 's1', revision: 3, title: 'Ship X', goal: '', issue: 'claunch-x', steps: [], closure: [],
    invariants: [
      inv('i1', 'no schema change', 'obvious', {state: 'adopted'}),
      inv('i2', 'keep the API stable', 'judgment', {detail: 'callers outside', state: 'pending'}),
      inv('i3', 'ship behind a flag', 'judgment', {class_was: 'obvious', state: 'revision_requested',
        revision_requested: {note: 'say which flag', at: 'x'}}),
      inv('i4', 'tests stay green', 'judgment', {state: 'agree', result: {ruling: 'agree', note: '', by: 'user', at: 'x'}}),
      inv('i5', 'touch the daemon', 'judgment', {state: 'exclude', result: {ruling: 'exclude', note: '', by: 'user', at: 'x'}}),
    ],
    stance: {
      risk: {level: 'standard', why: 'one file', by: 'session', rev: 2, at: 'x'},
      exploration: {level: 'aggressive', why: 'unknown corner', by: 'user', rev: 5, at: 'x'},
      refactor: {level: 'conservative', why: 'keep the diff small', by: 'session', rev: 1, at: 'x'},
    },
    summary: {steps: 0, done: 0, current: null, closable: false, waiting: 2,
              blockers: [{id: 'i2', kind: 'invariant', title: 'keep the API stable', why: 'judgment needed', who: 'user'},
                         {id: 'i3', kind: 'invariant', title: 'ship behind a flag', why: 'revision requested', who: 'user'}]},
  };
}
reset();
const sealed = () => ({...plan, sealed: true, run: 'r1', round: 1, key: 'r1/1', closed_at: 'x'});
let viewSealed = false;

function stateOf(n) {
  if (n.result && n.result.ruling) return n.result.ruling;
  if (n.revision_requested) return 'revision_requested';
  return n.class === 'judgment' ? 'pending' : 'adopted';
}
async function request(raw, method = 'GET', body) {
  calls.push({path: raw, method, body});
  const url = new URL(raw, 'http://test');
  if (url.pathname === '/api/plan/rounds') return {current: {round: 1}, rounds: viewSealed ? [{key: 'r1/1', round: 1}] : []};
  if (url.pathname === '/api/plan/joint') throw Object.assign(Error('no joint'), {status: 404});
  if (url.pathname === '/api/plan') {
    if (url.searchParams.get('round')) return {session: 's1', plan: sealed()};
    return {session: 's1', plan};
  }
  let m = url.pathname.match(/^\/api\/plan\/node\/([^/]+)\/decide$/);
  if (m) {
    const n = plan.invariants.find(x => x.id === m[1]);
    assert.strictEqual(body.rev, n.rev, `stale rev for ${n.id}`);
    if (body.ruling === 'revise') {
      assert(body.note, 'a revise carries a note');
      n.result = null; n.revision_requested = {note: body.note, at: 'x'};
      if (n.class !== 'judgment') { n.class_was = n.class; n.class = 'judgment'; n.rev += 1; }
    } else {
      delete n.revision_requested; n.result = {ruling: body.ruling, note: body.note, by: 'user', at: 'x'};
    }
    n.state = stateOf(n);
    plan.summary.waiting = plan.invariants.filter(x => ['pending', 'revision_requested'].includes(x.state)).length;
    return {node: n};
  }
  m = url.pathname.match(/^\/api\/plan\/stance\/([^/]+)$/);
  if (m) {
    const a = plan.stance[m[1]];
    assert.strictEqual(body.rev, a.rev, `stale rev for ${m[1]}`);
    a.level = body.level; a.by = 'user'; a.rev += 1;
    if (body.note) a.note = body.note; else delete a.note;   // the store drops the note on an empty one
    return {node: a};
  }
  throw new Error('unexpected ' + raw);
}

const doc = {createElement: tag => new Element(tag, doc), activeElement: null};
const ctx = vm.createContext({
  document: doc, api: async () => { throw new Error('the pane must use the injected request'); },
  URL, console, JSON, Object, setTimeout: () => 1, clearTimeout: () => {},
});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../../src/claude_launcher/web/static/plan-pane.js'), 'utf8'), ctx);

const all = (node) => typeof node === 'string' ? [node] : [node, ...(node.children || []).flatMap(c => all(c))];
const text = (host) => all(host).map(n => typeof n === 'string' ? n : n.textContent).join('\n');
const elements = (host) => all(host).filter(n => typeof n === 'object');
const byKey = (host, key) => elements(host).find(n => n.getAttribute('data-plan-key') === key);
const keysOf = (host, prefix) => elements(host).map(n => n.getAttribute('data-plan-key')).filter(k => k && k.startsWith(prefix));
const li = (host, id) => elements(host).find(n => n.tag === 'li' && (n.className || '').includes('plan-invariant')
  && all(n).some(c => typeof c === 'object' && c.className === 'plan-id' && c.textContent === id));
const chips = (el) => all(el).filter(n => typeof n === 'object' && (n.className || '').includes('plan-chip')).map(n => n.textContent);
const posts = () => JSON.parse(JSON.stringify(calls.filter(c => c.method === 'POST')));
async function settle() { for (let i = 0; i < 10; i++) await new Promise(resolve => setImmediate(resolve)); }

(async () => {
  const host = new Element('div');
  ctx.PlanPane.mount(host, 's1', {request}); await settle();
  const t = text(host);
  assert(t.includes('불변식 (내 판정 대기 2건)'), 'the section says how many wait');
  assert(t.includes('적극성'));
  // every state's words, and the class chip says where it came from
  assert.deepStrictEqual(chips(li(host, 'i1')), ['채택됨', '자명']);
  assert.deepStrictEqual(chips(li(host, 'i2')), ['판단 대기', '판단 필요']);
  assert.deepStrictEqual(chips(li(host, 'i3')), ['수정 요청 중', '판단 필요 (자명에서 전환)']);
  assert.deepStrictEqual(chips(li(host, 'i4')), ['동의함', '판단 필요']);
  assert.deepStrictEqual(chips(li(host, 'i5')), ['제외함', '판단 필요']);
  assert(text(li(host, 'i2')).includes('callers outside'), 'the grounds are drawn');
  assert(text(li(host, 'i3')).includes('수정 요청 중 — 세션이 문장을 고치면 다시 판정합니다 — say which flag'));
  assert(text(li(host, 'i4')).includes('판정: 동의'));
  assert(li(host, 'i5').className.includes('plan-inv-exclude'));
  // the rulings offered per state: an obvious item can be revised or excluded,
  // a settled one can be taken back, one under revision waits for the session
  const offered = (id) => keysOf(li(host, id), 'inv:').map(k => k.split(':')[2]);
  assert.deepStrictEqual(offered('i1'), ['revise', 'exclude']);
  assert.deepStrictEqual(offered('i2'), ['agree', 'revise', 'exclude']);
  assert.deepStrictEqual(offered('i3'), ['agree', 'exclude']);
  assert.deepStrictEqual(offered('i4'), ['revise', 'exclude']);
  assert.deepStrictEqual(offered('i5'), ['agree', 'revise']);
  assert.strictEqual(byKey(host, 'inv:i4:exclude').textContent, '제외로 바꾸기');
  assert.strictEqual(byKey(host, 'inv:i5:agree').textContent, '동의로 바꾸기');

  // stance: three axes, who set each, the level in force
  const stanceItems = elements(host).filter(n => n.tag === 'li' && (n.className || '').includes('plan-stance'));
  assert.strictEqual(stanceItems.length, 3);
  assert.deepStrictEqual(chips(stanceItems[0]), ['세션 제안']);
  assert.deepStrictEqual(chips(stanceItems[1]), ['사용자 변경']);
  assert(text(stanceItems[0]).includes('리스크 감수') && text(stanceItems[1]).includes('기존 설계 탐색·테스트 깊이')
         && text(stanceItems[2]).includes('리팩토링 범위'));
  // what each level does: a title on all nine buttons, and the level in force
  // is spelled out under its row (claunch-sq0g4.2 rework)
  const titles = new Set();
  for (const axis of ['risk', 'exploration', 'refactor']) {
    for (const lv of ['conservative', 'standard', 'aggressive']) {
      const tt = byKey(host, `level:${axis}:${lv}`).getAttribute('title') || '';
      assert(tt.length > 20, `${axis}/${lv} has a description`);
      titles.add(tt.replace(/ \(지금 수준입니다.*$/, ''));
    }
  }
  assert.strictEqual(titles.size, 9, 'the nine descriptions differ');
  assert(byKey(host, 'level:risk:standard').getAttribute('title').startsWith('현행 절차입니다.'));
  const helps = elements(host).filter(n => (n.className || '').includes('plan-stance-help'));
  assert.strictEqual(helps.length, 3, 'one line per axis for the level in force');
  assert(text(stanceItems[1]).includes('호출자·관련 모듈·기존 테스트를 읽고'), 'aggressive exploration is explained');
  assert.strictEqual(byKey(host, 'level:risk:standard').getAttribute('aria-pressed'), 'true');
  assert.strictEqual(byKey(host, 'level:risk:aggressive').getAttribute('aria-pressed'), null);

  // a revise without a note sends nothing and says why
  const before = posts().length;
  byKey(host, 'inv:i2:revise').onclick(); await settle();
  assert.strictEqual(posts().length, before);
  assert(text(host).includes('수정 요청에는 의견이 필요합니다'));
  // ...with one, the body names the node's rev, the ruling and the note
  const box = elements(host).find(n => n.getAttribute('data-plan-key') === 'note:i2');
  box.value = 'name the callers'; box.oninput();
  byKey(host, 'inv:i2:revise').onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0],
    {path: '/api/plan/node/i2/decide', method: 'POST', body: {session: 's1', note: 'name the callers', rev: 1, ruling: 'revise'}});
  assert.deepStrictEqual(chips(li(host, 'i2')), ['수정 요청 중', '판단 필요']);
  assert(text(host).includes('불변식 (내 판정 대기 2건)'));

  // an obvious item the user asks to revise turns into a judgment item
  const nb = elements(host).find(n => n.getAttribute('data-plan-key') === 'note:i1');
  nb.value = 'say which table'; nb.oninput();
  byKey(host, 'inv:i1:revise').onclick(); await settle();
  assert.deepStrictEqual(chips(li(host, 'i1')), ['수정 요청 중', '판단 필요 (자명에서 전환)']);
  assert(text(host).includes('불변식 (내 판정 대기 3건)'), 'the converted item waits on the user');

  // agree, then take the ruling back
  byKey(host, 'inv:i3:agree').onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0].body, {session: 's1', note: '', rev: 1, ruling: 'agree'});
  assert.deepStrictEqual(chips(li(host, 'i3')), ['동의함', '판단 필요 (자명에서 전환)']);
  assert(text(host).includes('불변식 (내 판정 대기 2건)'));
  byKey(host, 'inv:i3:exclude').onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0].body, {session: 's1', note: '', rev: 1, ruling: 'exclude'});
  assert.deepStrictEqual(chips(li(host, 'i3'))[0], '제외함');

  // a stance click: the body names the axis' rev and the level; the row now
  // says the user set it, and the same level again confirms it
  byKey(host, 'level:risk:aggressive').onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0],
    {path: '/api/plan/stance/risk', method: 'POST', body: {session: 's1', note: '', rev: 2, level: 'aggressive'}});
  assert.deepStrictEqual(chips(elements(host).find(n => (n.className || '').includes('plan-stance-risk'))), ['사용자 변경']);
  assert.strictEqual(byKey(host, 'level:risk:aggressive').getAttribute('aria-pressed'), 'true');
  assert(text(host).includes('「적극」로 바꿔 세션에 전달했습니다'));
  byKey(host, 'level:risk:aggressive').onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0].body, {session: 's1', note: '', rev: 3, level: 'aggressive'});
  assert(text(host).includes('「적극」을 확정해 세션에 전달했습니다'));

  // the memo box (claunch-sq0g4.4): a change sends what was typed, a change
  // with nothing typed sends no memo, and pressing the level already shown
  // with nothing typed sends the stored note back so the store keeps it
  const typeIn = (key, v) => { const t = byKey(host, key); t.value = v; t.oninput(); };
  typeIn('note:stance:refactor', 'diff stays small');
  byKey(host, 'level:refactor:standard').onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0],
    {path: '/api/plan/stance/refactor', method: 'POST', body: {session: 's1', note: 'diff stays small', rev: 1, level: 'standard'}});
  assert.strictEqual(plan.stance.refactor.note, 'diff stays small');
  assert.strictEqual(byKey(host, 'note:stance:refactor').value, '', 'the box empties once the memo is sent');
  byKey(host, 'level:refactor:standard').onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0].body, {session: 's1', note: 'diff stays small', rev: 2, level: 'standard'},
    'a confirm click with nothing typed sends the stored note back');
  assert.strictEqual(plan.stance.refactor.note, 'diff stays small');
  byKey(host, 'level:refactor:aggressive').onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0].body, {session: 's1', note: '', rev: 3, level: 'aggressive'},
    'a change with nothing typed carries no memo');
  assert.strictEqual(plan.stance.refactor.note, undefined);

  // a sealed round: both sections drawn, no control
  viewSealed = true; plan.revision += 1;   // the round row draws with the next changed plan
  ctx.PlanPane._view().open(); await settle();
  const sealedBtn = elements(host).find(n => n.tag === 'button' && /^round:r1\/1$/.test(n.getAttribute('data-plan-key') || ''));
  sealedBtn.onclick(); await settle();
  assert(text(host).includes('읽기 전용'));
  assert(text(host).includes('불변식') && text(host).includes('적극성'));
  assert.strictEqual(keysOf(host, 'inv:').length, 0, 'no ruling button in a sealed round');
  assert.strictEqual(keysOf(host, 'level:').length, 0, 'no level button in a sealed round');
  assert.strictEqual(keysOf(host, 'note:stance:').length, 0, 'no memo box in a sealed round');
  ctx.PlanPane.unmount();

  // a plan without either section draws as before
  reset(); delete plan.invariants; delete plan.stance; viewSealed = false;
  const bare = new Element('div');
  ctx.PlanPane.mount(bare, 's1', {request}); await settle();
  assert(!text(bare).includes('불변식') && !text(bare).includes('적극성'));
  ctx.PlanPane.unmount();
  console.log('ok');
})().catch(error => { console.error(error); process.exit(1); });
