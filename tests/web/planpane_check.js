/* Real plan-pane.js (claunch-7jzp8): the step tree and its decision cards
   (effect, risk, recommendation), the closure section and the closable line,
   the decide bodies naming the node's rev and the note, a 409 reloading the
   reworded node, and the feedback box. The joint view (claunch-7jzp8.1):
   the toggle, the related sessions' lines, and a nested pane deciding on
   the other session's plan. The plan is drawn as a tree in #/plan's shape
   (claunch-7jzp8.5.2): step branches with a status mark, a decision forking
   into option branches (recommended, then chosen and unchosen), its own
   steps under it, the closure items as branches of their heading. The 5 s
   poll (claunch-nerp0): a field being typed in is not redrawn, a control
   the user was on gets the focus back by its data-plan-key, and the pane's
   scroll position comes back. Rounds (claunch-r3j1o.1): the round row,
   a sealed round drawn read-only, the carried item's round chip. */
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

const calls = [];
const OPTS = [{label: 'A', effect: 'fast', risk: 'untested', recommended: true}, {label: 'B', effect: 'safe', risk: 'slow'}];
let plan = {
  session: 's1', revision: 3, title: 'Ship X', goal: 'X in one round', issue: 'claunch-x',
  steps: [
    {id: 's1', kind: 'step', title: 'read code', detail: '', status: 'done', rev: 1, result: null},
    {id: 'd1', kind: 'decision', title: 'storage', detail: 'where to keep it', options: OPTS, rev: 2, result: null,
     children: [{id: 's2', kind: 'step', title: 'write store', detail: '', status: 'doing', rev: 1, result: null, children: []}]},
  ],
  closure: [
    {id: 'v1', kind: 'verify', title: 'open the pane by hand', detail: 'press ☰ plan', rev: 1, result: null},
    {id: 'f1', kind: 'followup', title: 'joint tree', detail: '', status: 'open', rev: 1, result: null},
  ],
  summary: {steps: 2, done: 1, current: 'write store', closable: false, waiting: 3,
            blockers: [{id: 'd1', title: 'storage', why: 'decision not taken', who: 'user'},
                       {id: 's2', title: 'write store', why: 'step doing', who: 'session'}]},
};
let conflictOn = null;
let jointGroup = null;
const plan2 = {
  session: 's2', revision: 1, title: 'Child Y', goal: '', issue: 'claunch-x.1',
  steps: [{id: 'd9', kind: 'decision', title: 'cache?', detail: '', options: OPTS, rev: 4, result: null, children: []}],
  closure: [], summary: {steps: 0, done: 0, current: null, closable: false, waiting: 1,
                         blockers: [{id: 'd9', title: 'cache?', why: 'decision not taken', who: 'user'}]},
};
let changes = 0;
let roundsDoc = null;
const sealedPlan = {
  session: 's1', revision: 7, title: 'Round one', goal: '', issue: 'claunch-x', run: 'r1', round: 1, sealed: true,
  closed_at: '2026-11-03T00:00:00+00:00', key: 'r1/1',
  steps: [{id: 'd1', kind: 'decision', title: 'storage', detail: '', options: OPTS, rev: 1,
           result: {choice: 'B', note: '', at: 'x'}, children: []}],
  closure: [{id: 'v1', kind: 'verify', title: 'old check', detail: '', rev: 1, result: null}],
  summary: {steps: 0, done: 0, current: null, closable: false, waiting: 1,
            blockers: [{id: 'v1', title: 'old check', why: 'not checked yet', who: 'user'}]},
};

async function request(raw, method = 'GET', body, opts) {
  calls.push({path: raw, method, body, opts});
  const url = new URL(raw, 'http://test');
  if (url.pathname === '/api/plan/rounds') {
    if (!roundsDoc) throw Object.assign(Error('no rounds'), {status: 404});
    return roundsDoc;
  }
  if (url.pathname === '/api/plan' && url.searchParams.get('round')) {
    return {session: 's1', round: url.searchParams.get('round'),
            plan: url.searchParams.get('round') === 'r1/1' ? sealedPlan : null};
  }
  if (url.pathname === '/api/plan') {
    const who = url.searchParams.get('session');
    return {session: who, plan: who === 's2' ? plan2 : plan};
  }
  if (url.pathname === '/api/plan/joint') {
    if (!jointGroup) throw Object.assign(Error('no joint'), {status: 404});
    return {session: url.searchParams.get('session'), group: jointGroup};
  }
  if (url.pathname === '/api/plan/feedback') return {delivered: true};
  const m = url.pathname.match(/^\/api\/plan\/node\/([^/]+)\/decide$/);
  if (m) {
    const doc = body.session === 's2' ? plan2 : plan;
    const node = [...doc.steps, ...doc.closure].find(n => n.id === m[1]);
    if (conflictOn === node.id) {
      conflictOn = null; node.rev += 1; node.title = 'storage, reworded'; delete node.rediscussed;
      throw Object.assign(Error(`node ${node.id} is at rev ${node.rev}`), {status: 409, body: {current: plan}});
    }
    assert.strictEqual(body.rev, node.rev, `stale rev for ${node.id}`);
    if (body.choice === '결정 불가 - 재논의 요망') {
      // the store's own choice (claunch-fiv0g): no result, the decision stays
      // open and waiting, and the request rides the node
      node.result = null; node.rediscussed = {note: body.note, at: 'x'};
      return {node};
    }
    node.result = {choice: body.choice, verdict: body.verdict, action: body.action, note: body.note};
    return {node};
  }
  throw new Error('unexpected ' + raw);
}

const doc = {createElement: tag => new Element(tag, doc), activeElement: null};
const timers = [];
const ctx = vm.createContext({
  document: doc,
  api: async () => { throw new Error('the pane must use the injected request'); },
  URL, console, JSON, Object,
  setTimeout: (fn) => { timers.push(fn); return timers.length; }, clearTimeout: () => {},
});
const runTimers = () => { for (const fn of timers.splice(0)) fn(); };
vm.runInContext(fs.readFileSync(path.join(__dirname, '../../src/claude_launcher/web/static/plan-pane.js'), 'utf8'), ctx);

/* A plain string where a browser makes a text node: the pane's markdown
   fallback appends its body text that way (claunch-ok72g.2), so the walk
   carries strings instead of dropping them. */
const all = (node) => typeof node === 'string' ? [node]
  : [node, ...(node.children || []).flatMap(c => all(c))];
const text = (host) => all(host).map(n => typeof n === 'string' ? n : n.textContent).join('\n');
/* The same with the separator folded: a line the pane draws in two nodes (an
   option's label, then the value the renderer would have drawn) is one line
   to the reader. */
const flatText = (host) => text(host).replace(/\s+/g, ' ');
const elements = (host) => all(host).filter(n => typeof n === 'object');
const buttons = (host, label) => elements(host).filter(n => n.tag === 'button' && n.textContent === label);
const input = (host, label) => elements(host).filter(n => n.attributes['aria-label'] === label);
async function settle() { for (let i = 0; i < 10; i++) await new Promise(resolve => setImmediate(resolve)); }
const posts = () => JSON.parse(JSON.stringify(calls.filter(c => c.method === 'POST')));

(async () => {
  const host = new Element('div');
  ctx.PlanPane.mount(host, 's1', {request, onChange: () => { changes++; }}); await settle();
  const t = flatText(host);
  for (const want of ['Ship X', 'X in one round', '단계 1/2 완료 · 지금: write store', '닫을 수 없음: 내 결정 대기 1건 · 세션 작업 남음 1건',
                      '결정 필요', '기대 효과: fast', '리스크: untested', '권장', '진행 중', '사람 확인', '후속 후보', '종료 조건'])
    assert(t.includes(want), `missing ${want}`);
  // the nested step is drawn under the decision
  const d1 = all(host).find(n => n.tag === 'li' && n.className.includes('plan-decision'));
  assert(text(d1).includes('write store'));
  // the tree: the steps hang from the plan, the decision forks into its options, then its own steps
  assert.strictEqual(d1.className, 'ptree-node ptree-decision ptree-undecided plan-item plan-decision');
  assert.strictEqual(d1.parent.className, 'ptree ptree-steps');
  // every item names its node id (th-437508), between the mark and the title
  assert.deepStrictEqual(d1.children[0].children.map(c => c.textContent), ['◆', 'd1', 'storage', '결정 필요']);
  const optionClasses = () => all(host).find(n => n.tag === 'li' && n.className.includes('plan-decision'))
    .children.find(c => c.className === 'ptree plan-options-tree').children.map(c => c.className);
  assert.deepStrictEqual(optionClasses(), ['ptree-node ptree-option ptree-recommended', 'ptree-node ptree-option']);
  const sub = d1.children.find(c => c.className === 'ptree ptree-steps');
  assert.strictEqual(sub.children[0].className, 'ptree-node ptree-step ptree-st-doing plan-item plan-step');
  assert.deepStrictEqual(sub.children[0].children[0].children.map(c => c.textContent), ['◐', 's2', 'write store', '진행 중']);
  // A pressed id goes on the clipboard (claunch-f13k7) through app.js's
  // copyToBrowserClipboard, and a notice says so; the press does not reach
  // the row under it. Without app.js the press copies nothing and throws nothing.
  {
    const chip = elements(d1.children[0]).find(n => n.className === 'plan-id');
    assert.strictEqual(chip.getAttribute('title'), '클릭하면 id를 복사합니다');
    assert.strictEqual(await chip.onclick({stopPropagation() {}}), false, 'no app.js: nothing copied');
    const copied = [], notices = [];
    let stopped = 0, cleared = 0, answer = true;
    ctx.copyToBrowserClipboard = async (t) => { copied.push(t); return answer; };
    ctx.notify = (title, body, opts) => { notices.push([title, body, opts.key]); };
    ctx.getSelection = () => ({removeAllRanges() { cleared++; }});
    assert.strictEqual(await chip.onclick({stopPropagation() { stopped++; }}), true);
    assert.deepStrictEqual(copied, ['d1']);
    assert.deepStrictEqual(notices, [['plan id 복사됨', 'd1', 'plan-id-copy']]);
    assert.strictEqual(stopped, 1); assert.strictEqual(cleared, 1);
    answer = false;
    assert.strictEqual(await chip.onclick(), false);
    assert.strictEqual(notices[1][0], '복사 실패'); assert.strictEqual(cleared, 1, 'a failed copy keeps the selection');
    delete ctx.copyToBrowserClipboard; delete ctx.notify; delete ctx.getSelection;
  }
  const closures = all(host).find(n => n.className === 'ptree ptree-closures');
  assert.deepStrictEqual(closures.children.map(c => c.className),
    ['ptree-node ptree-closure ptree-st-todo plan-item plan-verify', 'ptree-node ptree-closure ptree-st-todo plan-item plan-followup']);

  // Pick B with a note: the body names the node's rev and the note.
  const note = input(host, '선택에 붙일 메모 (선택 사항)')[0];
  note.value = 'safer'; note.oninput();
  buttons(host, '이 안 선택')[1].onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0],
    {path: '/api/plan/node/d1/decide', method: 'POST', body: {session: 's1', note: 'safer', rev: 2, choice: 'B'}});
  assert.strictEqual(changes, 1);
  assert(text(host).includes('선택: B — safer'));
  assert.deepStrictEqual(optionClasses(), ['ptree-node ptree-option ptree-unchosen ptree-recommended',
                                           'ptree-node ptree-option ptree-chosen']);
  assert(text(host).includes('선택됨'));

  // The store's 「결정 불가 - 재논의 요망」 (claunch-fiv0g): a button under the
  // options, offering the choice even after a pick (it sets that pick aside).
  // The plan here carries no server descriptor, so the pane's own label is drawn.
  assert.strictEqual(buttons(host, '결정 불가 - 재논의 요망').length, 1);
  buttons(host, '결정 불가 - 재논의 요망')[0].onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0], {path: '/api/plan/node/d1/decide', method: 'POST',
    body: {session: 's1', note: '', rev: 2, choice: '결정 불가 - 재논의 요망'}});
  assert(text(host).includes('재논의 요망 — 세션이 이 결정을 다시 설계하는 중입니다'));
  assert(text(host).includes('재논의 요청됨'));
  assert.strictEqual(buttons(host, '결정 불가 - 재논의 요망').length, 0, 'one request at a time');
  assert.deepStrictEqual(optionClasses(), ['ptree-node ptree-option ptree-recommended', 'ptree-node ptree-option'],
    'the pick was set aside with the request');
  // The session's rewrite brings the button back; a server-supplied label and
  // description are used as sent (the request itself is dropped, as a rewrite does).
  delete plan.steps[1].rediscussed;
  plan.steps[1].rediscuss = {label: '다시 논의해 주세요', description: '서버가 준 설명'};
  ctx.PlanPane._view().open(); await settle();
  assert.strictEqual(buttons(host, '다시 논의해 주세요').length, 1);
  assert(text(host).includes('서버가 준 설명'));
  delete plan.steps[1].rediscuss;

  // A 409: the session reworded the node; the pane reloads and says so.
  plan.steps[1].result = null;
  ctx.PlanPane._view().open(); await settle();
  conflictOn = 'd1';
  buttons(host, '이 안 선택')[0].onclick(); await settle();
  assert(text(host).includes('세션이 이 항목을 고쳤습니다'));
  assert(text(host).includes('storage, reworded'));

  // A verify item and a followup.
  buttons(host, '통과')[0].onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0].body, {session: 's1', note: '', rev: 1, verdict: 'passed'});
  buttons(host, '이슈로 넘김')[0].onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0].body, {session: 's1', note: '', rev: 1, action: 'issue'});
  assert(text(host).includes('확인: 통과') && text(host).includes('처분: 이슈로 넘김'));

  // Feedback goes out; an empty box sends nothing.
  const before = posts().length;
  buttons(host, '의견 보내기')[0].onclick(); await settle();
  assert.strictEqual(posts().length, before);
  const fb = input(host, '계획에 대한 의견')[0];
  fb.value = 'split d1'; fb.oninput();
  buttons(host, '의견 보내기')[0].onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0], {path: '/api/plan/feedback', method: 'POST', body: {session: 's1', text: 'split d1'}});

  // Joint view: a toggle, the related sessions' lines, a nested pane on s2's plan.
  assert(!text(host).includes('연관 세션 함께 보기'));
  jointGroup = {root: 's1', sessions: 2, waiting: 4, closable: false, members: [
    {session: 's1', parent: null, via: null, depth: 0, has_plan: true, title: 'Ship X', steps: 2, done: 1, current: 'write store', waiting: 3, closable: false},
    {session: 's2', parent: 's1', via: 'spawn', depth: 1, has_plan: true, title: 'Child Y', steps: 0, done: 0, waiting: 1, closable: false},
  ]};
  ctx.PlanPane._view().open(); await settle();
  assert(text(host).includes('연관 세션 2개 · 내 결정 대기 4건'));
  buttons(host, '연관 세션 함께 보기')[0].onclick(); await settle();
  let jt = text(host);
  for (const want of ['자식 세션', 'Child Y', '단계 0/0 완료 · 내 결정 대기 1건 · 닫을 수 없음', '이 세션만 보기'])
    assert(jt.includes(want), `joint missing ${want}`);
  assert.strictEqual(buttons(host, '계획 펼치기').length, 1);          // not for the session itself
  buttons(host, '계획 펼치기')[0].onclick(); await settle();
  assert(text(host).includes('cache?'));
  assert(calls.some(c => c.path === '/api/plan?session=s2'));
  assert(!calls.some(c => c.path === '/api/plan/joint?session=s2'));   // a nested pane reads no joint tree
  buttons(host, '이 안 선택')[0].onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0],
    {path: '/api/plan/node/d9/decide', method: 'POST', body: {session: 's2', note: '', rev: 4, choice: 'A'}});
  buttons(host, '접기')[0].onclick(); await settle();
  assert(!text(host).includes('cache?'));
  buttons(host, '이 세션만 보기')[0].onclick(); await settle();
  assert(text(host).includes('종료 조건'));
  jointGroup = null;

  // The 5 s poll does not take the focus (claunch-nerp0).
  plan = {
    session: 's1', revision: 1, title: 'Ship X', goal: '', issue: 'claunch-x',
    steps: [{id: 'd1', kind: 'decision', title: 'storage', detail: '', options: OPTS, rev: 1, result: null, children: []}],
    closure: [{id: 'f1', kind: 'followup', title: 'follow it up', detail: '', status: 'open', rev: 1, result: null}],
    summary: {steps: 0, done: 0, current: null, closable: false, waiting: 1, blockers: []},
  };
  ctx.PlanPane._view().open(); await settle();
  const noteLabel = '선택에 붙일 메모 (선택 사항)';
  const typed = input(host, noteLabel)[0];
  typed.focus();
  assert.strictEqual(doc.activeElement, typed, 'the fake DOM holds the focus');
  typed.value = 'half typed'; typed.oninput();
  plan = {...plan, title: 'Ship X, retitled'};       // the session moved on
  ctx.PlanPane._view().open(); await settle();
  assert.strictEqual(input(host, noteLabel)[0], typed, 'a field being typed in is not redrawn');
  assert.strictEqual(doc.activeElement, typed, 'and it keeps the focus');
  assert(!text(host).includes('Ship X, retitled'), 'the poll waited for the field to be left');
  assert.strictEqual(ctx.PlanPane._view()._state().notes.d1, 'half typed');

  // Leaving the field draws what the poll held back, and the note stays.
  timers.length = 0;
  typed.blur(); runTimers();
  assert(text(host).includes('Ship X, retitled'), 'the held-back poll draws on blur');
  assert.strictEqual(input(host, noteLabel)[0].value, 'half typed', 'the typed note survives the redraw');

  // A control keeps the focus across a redraw: the element is new, the focus
  // is on it because the redraw found it by its data-plan-key.
  const choose = buttons(host, '이 안 선택')[0];
  assert.strictEqual(choose.getAttribute('data-plan-key'), 'opt:d1:A');
  choose.focus();
  plan = {...plan, revision: 2};
  ctx.PlanPane._view().open(); await settle();
  const newChoose = buttons(host, '이 안 선택')[0];
  assert.notStrictEqual(newChoose, choose, 'the poll redrew the button');
  assert.strictEqual(doc.activeElement, newChoose, 'the redrawn control has the focus');

  // The pane's scroll position comes back too.
  doc.activeElement = null;
  host.scrollTop = 240;
  plan = {...plan, revision: 3};
  ctx.PlanPane._view().open(); await settle();
  assert.strictEqual(host.scrollTop, 240, 'the scroll position is put back');

  // A poll with the same plan leaves the DOM alone (th-437508): a text
  // selection being dragged spans these very nodes.
  const kept = buttons(host, '이 안 선택')[0];
  ctx.PlanPane._view().open(); await settle();
  assert.strictEqual(buttons(host, '이 안 선택')[0], kept, 'an unchanged poll does not redraw');
  // ...and a changed one waits while the user holds a selection in the pane.
  doc.getSelection = () => ({isCollapsed: false, rangeCount: 1, anchorNode: kept});
  plan = {...plan, title: 'Ship X, while selecting'};
  ctx.PlanPane._view().open(); await settle();
  assert(!text(host).includes('Ship X, while selecting'), 'a selection holds the redraw back');
  doc.getSelection = () => ({isCollapsed: true, rangeCount: 0, anchorNode: null});
  timers.length = 0;
  kept.dispatch('mouseup'); runTimers();
  assert(text(host).includes('Ship X, while selecting'), 'letting the selection go draws it');
  delete doc.getSelection;

  // 보류 (claunch-jw1v2 D), a reopened check, a followup the session closed
  // itself and a note (th-62379d).
  plan = {...plan, revision: 9, closure: [
    {id: 'v2', kind: 'verify', title: 'live run', detail: '', rev: 3, result: null,
     previous: {verdict: 'passed'}, reopened: {reason: 'the pane code changed'}},
    {id: 'f2', kind: 'followup', title: 'filed as claunch-y', detail: '', status: 'done', rev: 1, result: null},
    {id: 'n1', kind: 'note', title: 'could also cache X', detail: 'later', rev: 1, result: null},
  ]};
  ctx.PlanPane._view().open(); await settle();
  let ct = text(host);
  assert(ct.includes('세션이 다시 확인을 요청했습니다: the pane code changed'));
  assert(ct.includes('세션이 처리함'));
  assert(ct.includes('참고 (최종 확인용 · 게이트 없음)') && ct.includes('could also cache X'));
  const notes = all(host).find(n => n.className === 'ptree ptree-notes');
  const gated = all(host).find(n => n.className === 'ptree ptree-closures');
  assert.strictEqual(all(gated).filter(n => n.tag === 'button' && n.textContent === '여기서 진행').length, 0,
                     'a followup the session closed has nothing to decide');
  assert.strictEqual(notes.children.length, 1);
  // claunch-i0whx: a note offers the two optional picks, never 버림.
  const noteButtons = all(notes).filter(n => n.tag === 'button').map(n => n.textContent);
  assert.deepStrictEqual(noteButtons, ['여기서 진행', '이슈로 넘김'], 'a note offers here / issue only');
  all(notes).find(n => n.tag === 'button' && n.textContent === '이슈로 넘김').onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0].body, {session: 's1', note: '', rev: 1, action: 'issue'});
  assert(text(host).includes('처분: 이슈로 넘김'), 'the note shows the pick');
  buttons(host, '보류')[0].onclick(); await settle();
  assert.deepStrictEqual(posts().slice(-1)[0].body, {session: 's1', note: '', rev: 3, verdict: 'deferred'});
  assert(text(host).includes('확인: 보류'));

  // claunch-vmcg7: the session's default pick, a ruled-out option, and the
  // nodes under an option (the chosen one open, the other faded).
  plan = {...plan, revision: 10, closure: [], steps: [
    {id: 'h1', kind: 'decision', title: 'layout', detail: '', rev: 1,
     options: [{label: 'A', effect: 'fast', risk: 'untested', recommended: true, default: true},
               {label: 'B', effect: 'safe', risk: 'slow'},
               {label: 'C', effect: 'cheap', risk: 'brittle', rejected: 'no **backup** `path`'}],
     result: {choice: 'A', by: 'agent', note: ''},
     children: [
       {id: 'h2', kind: 'decision', title: 'index on A', under: 'A', detail: '', rev: 1, result: null,
        options: OPTS, children: []},
       {id: 'h3', kind: 'decision', title: 'migrate on B', under: 'B', detail: '', rev: 1, result: null,
        options: OPTS, children: []},
       {id: 'h4', kind: 'step', title: 'write it', status: 'todo', detail: '', rev: 1, children: []},
     ]}]};
  ctx.PlanPane._view().open(); await settle();
  const h1 = all(host).find(n => n.tag === 'li' && n.className.includes('plan-decision'));
  assert.deepStrictEqual(h1.children[0].children.map(c => c.textContent), ['◆', 'h1', 'layout', '자동 선택됨']);
  const hopts = h1.children.find(c => c.className === 'ptree plan-options-tree').children;
  assert.deepStrictEqual(hopts.map(c => c.className), ['ptree-node ptree-option ptree-chosen ptree-recommended',
    'ptree-node ptree-option ptree-unchosen', 'ptree-node ptree-option ptree-unchosen ptree-rejected']);
  // The fallback appends the value as a text node after the label (what a
  // browser draws as one line), so the line is asked of the folded text.
  assert(flatText(hopts[2]).includes('배제 이유: no **backup** `path`') && text(hopts[2]).includes('배제'));
  // Without the renderer the rejected line is the label plus the value as it
  // came, markers and all (claunch-pd2ng).
  const plainRejected = elements(hopts[2]).filter(n => n.className === 'plan-rejected');
  assert.strictEqual(plainRejected.length, 1, 'the rejected line was drawn');
  assert.strictEqual(plainRejected[0].textContent, '배제 이유: ', 'the label is the line\'s own text');
  assert.deepStrictEqual(plainRejected[0].children, ['no **backup** `path`'],
                         'the value is the text, markers and all');
  assert.strictEqual(buttons(hopts[2], '이 안 선택').length, 0, 'a ruled-out option cannot be picked');
  assert.strictEqual(buttons(hopts[1], '이 안 선택').length, 1, 'the user may still change the default');
  assert(text(hopts[0]).includes('index on A') && !text(hopts[0]).includes('migrate on B'));
  assert(text(hopts[1]).includes('migrate on B') && text(hopts[1]).includes('선택되지 않은 안의 하위 항목'));
  const h3 = all(hopts[1]).find(n => n.tag === 'li' && n.className.includes('plan-decision'));
  assert(h3.className.includes('ptree-inactive'));
  assert(text(h3).includes('대기 (상위 안 미선택)'));
  assert.strictEqual(buttons(h3, '이 안 선택').length, 0, 'an inactive branch takes no choice yet');
  assert.strictEqual(input(h3, '선택에 붙일 메모 (선택 사항)').length, 0);
  // the common child hangs from the decision itself, outside every option
  assert(!hopts.some(o => text(o).includes('write it')) && text(h1).includes('write it'));
  assert(text(host).includes('자동 선택됨 · 다른 안을 고르면 세션에 전달됩니다'));

  // Closable, and a session without a plan.
  plan.summary = {...plan.summary, closable: true, blockers: [], waiting: 0};
  ctx.PlanPane._view().open(); await settle();
  assert(text(host).includes('닫아도 됨'));
  // Rounds: no row while nothing is sealed; then a row, a carried chip, and a
  // sealed round drawn without any control.
  assert.strictEqual(buttons(host, '1회차').length, 0);
  roundsDoc = {session: 's1', current: {run: 'r1', round: 2, key: 'r1/2'},
               rounds: [{run: 'r1', round: 1, key: 'r1/1', title: 'Round one'}]};
  plan.closure = [...plan.closure, {id: 'v0', kind: 'verify', title: 'carried check', detail: '', rev: 1,
                                    result: null, from: {run: 'r1', round: 1}}];
  ctx.PlanPane._view().open(); await settle();
  assert.strictEqual(buttons(host, '현재 (2회차)').length, 1);
  assert(text(host).includes('1회차에서 넘어옴'));
  const postsBefore = posts().length;
  buttons(host, '1회차')[0].onclick(); await settle();
  const sealedText = text(host);
  assert(sealedText.includes('Round one') && sealedText.includes('읽기 전용') && sealedText.includes('선택: B'),
         'the sealed round is drawn');
  for (const label of ['이 안 선택', '통과', '실패', '의견 보내기'])
    assert.strictEqual(buttons(host, label).length, 0, `a sealed round has no ${label} button`);
  assert.strictEqual(input(host, '계획에 대한 의견').length, 0);
  assert(calls.some(c => c.path.includes('round=r1%2F1')), 'the pane read the sealed round');
  assert.strictEqual(posts().length, postsBefore);
  buttons(host, '현재 (2회차)')[0].onclick(); await settle();
  assert(!text(host).includes('읽기 전용') && buttons(host, '통과').length > 0, 'back on the current plan');
  roundsDoc = null;

  plan = null;
  ctx.PlanPane._view().open(); await settle();
  assert(text(host).includes('아직 계획을 쓰지 않았습니다'));
  ctx.PlanPane.unmount();
  assert.strictEqual(host.children.length, 0);
  /* ---- with the page's markdown renderer (claunch-pd2ng) ------------- */
  // planInline draws an option's line through app.js mdInline when the page
  // has it. The renderer is sliced out of app.js itself, so a grammar rule or
  // a helper name that moves there cannot leave this green against a copy
  // nobody runs. The rejected reason used to be one string joined with +, so
  // its markers stayed letters; it takes the same road as effect and risk now.
  const appSrc = fs.readFileSync(path.join(__dirname, '../../src/claude_launcher/web/static/app.js'), 'utf8');
  function slice(name) {
    const start = appSrc.indexOf(`function ${name}(`);
    if (start < 0) throw new Error('missing ' + name);
    const body = appSrc.indexOf(') {', start) + 2;
    let depth = 0;
    for (let j = body; j < appSrc.length; j++) {
      if (appSrc[j] === '{') depth++;
      else if (appSrc[j] === '}') { depth--; if (!depth) return appSrc.slice(start, j + 1); }
    }
    throw new Error('unbalanced ' + name);
  }
  function sliceTo(decl, end) {
    const start = appSrc.indexOf(decl);
    if (start < 0) throw new Error('missing ' + decl);
    const stop = appSrc.indexOf(end, start);
    if (stop < 0) throw new Error('unterminated ' + decl);
    return appSrc.slice(start, stop + end.length);
  }
  const doc3 = {createElement: tag => new Element(tag, doc3),
                createTextNode: value => { const n = new Element('#text', doc3); n.textContent = String(value); return n; },
                activeElement: null};
  const host3 = new Element('div', doc3);
  const plan3 = {session: 's1', revision: 1, title: 'M', goal: '', issue: null,
                 summary: {steps: 1, done: 0, current: 'layout', closable: false, waiting: 1, blockers: []},
                 closure: [], steps: [
    {id: 'r1', kind: 'decision', title: 'layout', detail: '', rev: 1,
     options: [{label: 'A', effect: 'fast', risk: 'untested', recommended: true},
               {label: 'C', effect: 'cheap', risk: 'brittle',
                rejected: 'no **backup** `path`, see <img src=x onerror=alert(2)>\nand no rollback'}],
     result: null, children: []}]};
  const request3 = async (raw) => {
    const url = new URL(raw, 'http://test');
    if (url.pathname === '/api/plan/rounds') throw Object.assign(Error('no rounds'), {status: 404});
    if (url.pathname === '/api/plan') return {session: 's1', plan: plan3};
    if (url.pathname === '/api/plan/joint') throw Object.assign(Error('no joint'), {status: 404});
    throw new Error('unexpected ' + raw);
  };
  const ctx3 = vm.createContext({
    document: doc3, api: async () => { throw new Error('the pane must use the injected request'); },
    URL, console, JSON, Object, String, Math, Promise, Set,
    setTimeout: () => 0, clearTimeout: () => {},
  });
  vm.runInContext(`
    ${slice('el')}
    ${sliceTo('const MD_BULLET', ';')}
    ${sliceTo('const MD_RULE', ';')}
    ${sliceTo('const MD_FENCE', ';')}
    ${sliceTo('const MD_BLOCK_START', ';')}
    ${sliceTo('const MD_SAFE_HREF', ';')}
    ${sliceTo('const MD_SAFE_SRC', ';')}
    ${sliceTo('const MD_URL', ';')}
    ${sliceTo('const MD_REF_KINDS = [', '\n];')}
    ${sliceTo('const MD_THREAD_M_JOIN', ';')}
    ${sliceTo('const MD_BEADS_ID =', ';')}
    ${sliceTo('const MD_INTERNAL_ID_PREFIXES = new Set([', ']);')}
    ${sliceTo('let beadsIdPrefixes', ';')}
    ${sliceTo('let mdRefThread', ';')}
    ${sliceTo('let mdLinkDepth', ';')}
    ${sliceTo('const MD_INLINE = [', '\n];')}
    ${sliceTo('const mdCells =', ';')}
    ${slice('mdWrap')}
    ${slice('mdLink')}
    ${slice('mdImage')}
    ${slice('mdUrl')}
    ${slice('mdUrlEnd')}
    ${slice('mdInline')}
  `, ctx3);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../../src/claude_launcher/web/static/plan-pane.js'), 'utf8'), ctx3);
  ctx3.PlanPane.mount(host3, 's1', {request: request3}); await settle();
  const within3 = (n, cls) => all(n).filter(x => typeof x === 'object'
    && String(x.className || '').split(' ').includes(cls));
  const flat3 = (n) => text(n).replace(/\s+/g, ' ').trim();
  const rejected3 = within3(host3, 'plan-rejected');
  assert.strictEqual(rejected3.length, 1, 'the rejected line was drawn');
  assert.strictEqual(rejected3[0].tag, 'p', 'the rejected line stays one <p>');
  assert.strictEqual(rejected3[0].textContent, '배제 이유: ', 'the label is the line\'s own text');
  assert.strictEqual(flat3(rejected3[0]).includes('배제 이유: no backup path'), true,
                     JSON.stringify(flat3(rejected3[0])));
  assert(!flat3(rejected3[0]).includes('**'), 'the emphasis markers are gone from the rejected line');
  assert(!flat3(rejected3[0]).includes('`'), 'the backticks are gone from the rejected line');
  assert.strictEqual(within3(rejected3[0], 'md-strong').length, 1, '**backup** became a strong');
  assert.strictEqual(within3(rejected3[0], 'md-code').length, 1, '`path` became a code element');
  assert.strictEqual(flat3(rejected3[0]).includes('<img src=x onerror=alert(2)>'), true,
                     'markup in a rejected reason is drawn as its own text');
  assert.strictEqual(all(rejected3[0]).filter(n => typeof n === 'object' && n.tag === 'img').length, 0,
                     'no image element was built from the rejected reason');
  const br3 = rejected3[0].children.findIndex(c => typeof c === 'object' && c.tag === 'br');
  assert(br3 > 0, 'the rejected reason\'s own line break survives');
  assert.strictEqual(rejected3[0].children[br3 + 1].textContent, 'and no rollback',
                     'the line after the break came out as its own text');

  /* A plan item's link (claunch-8aw16.11): the address `#/s/<session>?pane=
     plan&item=<id>` ends here, and the pane lands on that item -- the first
     step's branch is lit and scrolled to, an item the plan does not have is
     reported instead of silently ignored, and the request that arrives before
     the pane is mounted waits for its own session. */
  const hitClass = (n) => String(n.className || '').split(' ').includes('plan-item-hit');
  // The harness emptied the plan earlier in this file (the "no plan" case):
  // the focus test needs a plan of its own.
  plan = {session: 's1', revision: 1, title: 'Focus X', goal: '', issue: null,
          steps: [{id: 's1', kind: 'step', title: 'read code', detail: '', status: 'done', rev: 1, result: null, children: []}],
          closure: [], summary: {steps: 1, done: 1, current: null, closable: true, waiting: 0, blockers: []}};
  const hostF = new Element('div');
  const paneF = ctx.PlanPane.create({});
  paneF.mount(hostF, 's1', {request}); await settle();
  const firstStep = all(hostF).find(n => n.tag === 'li'
    && String(n.className || '').includes('plan-step')
    && all(n).some(c => typeof c === 'object' && c.className === 'plan-id' && c.textContent === 's1'));
  assert.ok(firstStep, 'the first step is drawn as a plan item named s1');
  paneF.focus('s1', 's1'); await settle();
  const lit = () => all(hostF).filter(hitClass);
  assert.strictEqual(lit().length, 1, 'the landed item is lit');
  assert.strictEqual(lit()[0].scrolled, 1, 'the item was scrolled to');
  assert(all(lit()[0]).some(c => typeof c === 'object' && c.className === 'plan-id' && c.textContent === 's1'),
         'the lit item is the one the link named');
  runTimers();
  assert.strictEqual(lit().length, 0, 'the light goes out on its own');

  // The request made before the mount waits for its session and lands on the
  // first open of that pane -- the address is read before the screen mounts.
  // Its two "not once more" halves are checked here, before the mounted-pane
  // cases above: a break in the request's bookkeeping must fail on the
  // assertion that names it, not on an earlier one that shares the path.
  const host4 = new Element('div');
  const other = ctx.PlanPane.create({});
  other.focus('s1', 's1');
  other.mount(host4, 's1', {request}); await settle();
  const landed = all(host4).filter(hitClass);
  assert.strictEqual(landed.length, 1, 'a request made before the mount lands on the first open');
  // ...once. A poll that does redraw (the plan changed, so the fingerprint
  // moved) must not drag the reader back: the request is spent after its one
  // landing. Without that, every such poll scrolled to the item and lit it
  // again (claunch-8aw16.11 rework, review s7448-23).
  plan = {...plan, title: 'Focus X — edited'};
  other._view().open(); await settle();
  assert.strictEqual(all(host4).filter(hitClass).length, 0,
                     'a later redraw does not light the item again');
  const redrawn = all(host4).find(n => n.tag === 'li'
    && all(n).some(c => typeof c === 'object' && c.className === 'plan-id' && c.textContent === 's1'));
  assert.ok(redrawn, 'the edited plan still draws the step');
  assert.strictEqual(redrawn.scrolled, undefined, 'and the redraw does not scroll back to it');
  other.unmount();

  // A request made before the mount for an item the plan does not have is said
  // out loud too: the load draws the plan, and the miss is decided then.
  const host5 = new Element('div');
  const third = ctx.PlanPane.create({});
  third.focus('s1', 'gone');
  third.mount(host5, 's1', {request}); await settle();
  assert(flatText(host5).includes('계획에서 그 항목을 찾지 못했습니다: gone'),
         'a missing item requested before the mount is reported once the plan loads');
  assert.strictEqual(all(host5).filter(hitClass).length, 0, 'and nothing is lit');
  third.unmount();

  paneF.focus('s1', 'nope'); await settle();
  assert(flatText(hostF).includes('계획에서 그 항목을 찾지 못했습니다: nope'),
         'an item the plan does not have is said out loud');
  assert.strictEqual(all(hostF).filter(hitClass).length, 0, 'and nothing is lit');
  paneF.unmount();

  // The read the person waits on goes outside the page's read batch
  // (claunch-az31y.2): the plan of a pane being opened, and of a round picked.
  // The plan is drawn as soon as it answers -- the round list and the joint
  // group do not hold it -- and the 5 s poll stays in the batch. A pane
  // opened again on the same session draws the page's last plan at once.
  {
    const held = [];
    const stalled = (raw, method, body, opts) => {
      const p = new URL(raw, 'http://test').pathname;
      if (p === '/api/plan/rounds' || p === '/api/plan/joint') {
        return new Promise((resolve, reject) => held.push(() => request(raw, method, body, opts).then(resolve, reject)));
      }
      return request(raw, method, body, opts);
    };
    timers.splice(0);
    calls.splice(0);
    const host6 = new Element('div');
    const fresh = ctx.PlanPane.create({});
    fresh.mount(host6, 'sNew', {request: stalled}); await settle();
    const firstPlan = calls.find(c => new URL(c.path, 'http://test').pathname === '/api/plan');
    assert.strictEqual(firstPlan.opts && firstPlan.opts.noBatch, true, 'the plan read of an opened pane goes outside the batch');
    assert.strictEqual(held.length, 2, 'the round list and the joint group go out with it, not after it');
    assert(flatText(host6).includes(plan.title), 'the plan is drawn while the round list and the joint group are still out');
    for (const go of held.splice(0)) go();
    await settle();
    calls.splice(0);
    runTimers(); await settle();
    for (const go of held.splice(0)) go();
    await settle();
    const polled = calls.filter(c => new URL(c.path, 'http://test').pathname === '/api/plan');
    assert.strictEqual(polled.length, 1, 'the 5 s poll reads the plan');
    assert.strictEqual(polled[0].opts, undefined, 'and stays in the batch');
    fresh.unmount();

    // Reopened: the last plan stands before the read answers.
    let release = null;
    const slow = (raw, method, body, opts) => new URL(raw, 'http://test').pathname === '/api/plan'
      ? new Promise(resolve => { release = () => resolve(request(raw, method, body, opts)); })
      : request(raw, method, body, opts);
    const host7 = new Element('div');
    const again = ctx.PlanPane.create({});
    again.mount(host7, 'sNew', {request: slow}); await settle();
    assert(flatText(host7).includes(plan.title), 'a reopened pane draws the last plan before its read answers');
    assert(!flatText(host7).includes('loading…'), 'and no loading line');
    release(); await settle();
    assert(flatText(host7).includes(plan.title));
    again.unmount();
    timers.splice(0);
  }

  console.log('ok');
})().catch(error => { console.error(error); process.exit(1); });
