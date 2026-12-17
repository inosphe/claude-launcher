/* Real plan-page.js (claunch-7jzp8.2): the tree by default (claunch-7jzp8.5)
   -- session cards nested by their joint parent, each plan's steps under its
   card, a decision forking into its options with the taken one marked, a
   card's steps folded and unfolded, a filtered-out member dimmed, every
   tree rooted at its project and a session joined to nothing drawn as a
   branch of its project (claunch-7jzp8.5.2) -- then the
   overview grouped by stage, the stage and project filters,
   "ended sessions too" asking with all=1, and the session links; with a
   project picked, its aggregation session's pane (kept across redraws) or
   the start button (claunch-7jzp8.3). The 10 s poll (claunch-nerp0.1): a
   field being typed in is not redrawn, a page control the user was on gets
   the focus back by its data-plan-key, and the page's scroll position comes
   back. Last (claunch-ok72g.2.1): an option's 기대 효과 and 리스크 draw
   through the page's own markdown renderer inline -- bold and a code span
   become elements, markup written in a body stays text -- and the same
   lines drawn without the renderer keep the markers they came with. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

/* The markdown renderer is sliced out of app.js, not imitated (the way
   planmd_check.js and mdrender_check.js take it): a grammar rule or a helper
   that moves there must not leave this green against a copy nobody runs. */
const STATIC = path.join(__dirname, '../../src/claude_launcher/web/static');
const appSrc = fs.readFileSync(path.join(STATIC, 'app.js'), 'utf8');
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

class Element {
  constructor(tag, doc) {
    this.tag = tag; this.doc = doc || null;
    this.children = []; this.attributes = {}; this.textContent = ''; this.value = '';
    this.parent = null; this.scrollTop = 0; this.listeners = {};
  }
  get tagName() { return this.tag.toUpperCase(); }
  append(...items) { for (const i of items) { if (typeof i === 'object') i.parent = this; this.children.push(i); } }
  appendChild(c) { this.append(c); return c; }
  /* A redraw detaches what was in it -- and with it the focus, as the browser
     does -- and clears the container's scroll position. */
  replaceChildren(...items) {
    const hadFocus = this.doc && this.doc.activeElement && this.contains(this.doc.activeElement);
    this.children = []; this.scrollTop = 0;
    if (hadFocus) this.doc.activeElement = null;
    this.append(...items);
  }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
  contains(other) { for (let n = other; n; n = n.parent) if (n === this) return true; return false; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  removeEventListener(type, fn) { this.listeners[type] = (this.listeners[type] || []).filter(f => f !== fn); }
  focus() { if (this.doc) this.doc.activeElement = this; }
  blur() {
    if (this.doc && this.doc.activeElement === this) this.doc.activeElement = null;
    this.dispatch('focusout');
  }
  dispatch(type) { for (let n = this; n; n = n.parent) (n.listeners[type] || []).forEach(fn => fn({type, target: this})); }
}

const calls = [];
const OVERVIEW = {
  counts: {user: 1, blocked: 0, closable: 1, working: 1, idle: 0},
  rows: [
    {session: 's2', stage: 'user', project: 'claunch', status: 'busy', category: 'running',
     plan: {title: 'Child', steps: 3, done: 1, current: 'write', waiting: 2}, run: {workflow: 'improv-worker-v2', round: 1, round_now: 3, current: ['work'], owed: ['choose: land?'], status: 'waiting_approval'}},
    {session: 's3', stage: 'closable', project: 'other', status: 'idle', category: 'running',
     plan: {title: 'Done', steps: 2, done: 2, closable: true}, run: null},
    {session: 's1', stage: 'working', project: 'claunch', status: 'busy', category: 'running',
     plan: null, run: {workflow: 'improv-leader-v2', current: ['standby'], owed: [], status: 'running'}},
  ],
};
OVERVIEW.aggregators = [{project: 'other', session: 'agg', running: true}];
const TREE = [
  {id: 'a', kind: 'step', title: 'write', status: 'doing', children: []},
  {id: 'd', kind: 'decision', title: 'storage', choice: 'B', detail: 'where the plan lives',
   options: [{label: 'A', effect: '**fast**', risk: 'untested', recommended: true}, {label: 'B', effect: 'safe', risk: 'slow'}],
   children: [{id: 'c', kind: 'step', title: 'migrate', status: 'todo', children: []}]},
];
const JOINT = {groups: [{root: 's1', sessions: 1, waiting: 2, members: [
  {session: 's1', depth: 0, has_plan: false, parent: null, via: null},
  {session: 's2', depth: 1, has_plan: true, parent: 's1', via: 'spawn', tree: TREE}]}]};

const posts = [];
async function request(raw, method, body) {
  if (method === 'POST') { posts.push([raw, body]); return {name: 'agg2'}; }
  calls.push(raw);
  const url = new URL(raw, 'http://test');
  if (url.pathname === '/api/profiles') return {profile_options: [{value: 'p1'}, {value: 'p2'}]};
  if (url.pathname === '/api/plan/overview') return OVERVIEW;
  if (url.pathname === '/api/plan/joint') return JOINT;
  throw new Error('unexpected ' + raw);
}

const doc = {createElement: tag => new Element(tag, doc), getElementById: id => (id === 'plan-view' ? host : null),
             activeElement: null};
const host = new Element('div', doc);
const panes = [];
const timers = [];
const runTimers = () => { for (const fn of timers.splice(0)) fn(); };
const ctx = vm.createContext({
  document: doc,
  api: async () => { throw new Error('the page must use the injected request'); },
  URL, console, JSON, Object, Promise, Set,
  makePlanPane: (opts) => { panes.push({opts, stopped: false}); const me = panes[panes.length - 1];
    return {open: () => { me.opened = true; }, stop: () => { me.stopped = true; }}; },
  setTimeout: (fn) => { timers.push(fn); return timers.length; }, clearTimeout: () => {},
});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../../src/claude_launcher/web/static/plan-page.js'), 'utf8'), ctx);

const all = (n) => [n, ...n.children.flatMap(c => typeof c === 'object' ? all(c) : [])];
const text = () => all(host).map(n => n.textContent).join('\n');
const buttons = (label) => all(host).filter(n => n.tag === 'button' && n.textContent.startsWith(label));
const rows = () => all(host).filter(n => n.tag === 'a' && n.className === 'plan-page-session').map(n => n.textContent);
async function settle() { for (let i = 0; i < 10; i++) await new Promise(resolve => setImmediate(resolve)); }

(async () => {
  ctx.PlanPage.open({request}); await settle();
  assert.deepStrictEqual(calls, ['/api/plan/overview', '/api/plan/joint?steps=1&live=1']);
  const liOf = (session) => all(host).find(n => n.tag === 'li' && n.className === 'ptree-node ptree-session'
    && all(n.children[0]).some(c => c.className === 'plan-page-session' && c.textContent === session));
  const byTitle = (title) => all(host).find(n => n.tag === 'li' && n.children[0] && n.children[0].children
    && n.children[0].children.some(c => c.textContent === title || (c.children || []).some(d => d.textContent === title)));
  let t = text();
  for (const want of ['세션 2개 · 내 결정 대기 2건', '연관 세션 2개 · 내 결정 대기 2건', '세션 1개 · 내 결정 대기 0건',
                      '계획 없는 세션 (1)', '자식 세션', '결정됨',
                      'Child — 단계 1/3 · 지금: write · 내 결정 대기 2건', '런이 기다림: choose: land?',
                      '기대 효과: **fast**', '리스크: untested', '기대 효과: safe', '리스크: slow'])
    assert(t.includes(want), `tree: missing ${want}`);
  assert.deepStrictEqual(rows(), ['s1', 's2', 's3']);
  // No renderer on this page (it is not in this context): the label is the
  // line's own text and the value is appended exactly as it came, the **
  // markers with it (claunch-ok72g.2.1).
  const plainEffect = all(host).filter(n => n.className === 'plan-effect');
  assert.strictEqual(plainEffect.length, 2, 'both options drew their effect');
  assert.strictEqual(plainEffect[0].textContent, '기대 효과: **fast**', 'the value is the text, markers and all');
  assert.deepStrictEqual(plainEffect[0].children, [], 'nothing was rendered into the line');
  // one tree per project, the project at its root, in name order
  const projectOf = (li) => { let n = li; while (n && !String(n.className).includes('ptree-project')) n = n.parent; return n; };
  const projectName = (li) => projectOf(li).children[0].children[1].textContent;
  const roots = host.children[0].children.filter(n => n.className === 'ptree ptree-root');
  assert.deepStrictEqual(roots.map(r => r.children[0].children[0].children[1].textContent), ['claunch', 'other']);
  assert.strictEqual(roots[0].children[0].className, 'ptree-node ptree-project');
  // s1, the group's root, is a branch of its project; s3 has no plan in a joint tree: under its project's plan-less branch
  assert.strictEqual(liOf('s1').parent.className, 'ptree ptree-sessions');
  assert.strictEqual(liOf('s1').parent.parent, roots[0].children[0]);
  assert.strictEqual(projectName(liOf('s3')), 'other');
  assert.strictEqual(liOf('s3').parent.parent.className, 'ptree-node ptree-noplan');
  // s2 hangs under s1's card; its steps under its own
  const s2 = liOf('s2');
  assert.strictEqual(s2.parent.className, 'ptree ptree-sessions');
  assert.strictEqual(s2.parent.parent, liOf('s1'));
  assert.strictEqual(s2.children[1].className, 'ptree ptree-steps');
  const decision = byTitle('storage');
  assert.strictEqual(decision.className, 'ptree-node ptree-decision ptree-decided');
  assert.strictEqual(decision.children[0].attributes.title, 'where the plan lives');
  const branches = decision.children[1].children.map(c => c.className);
  assert.deepStrictEqual(branches, ['ptree-node ptree-option ptree-unchosen ptree-recommended',
                                    'ptree-node ptree-option ptree-chosen', 'ptree-node ptree-step ptree-st-todo']);
  assert.strictEqual(byTitle('write').className, 'ptree-node ptree-step ptree-st-doing');
  // fold one card's steps, then unfold everything
  buttons('단계 접기')[0].onclick(); await settle();
  assert(!text().includes('기대 효과: **fast**') && text().includes('단계 펼치기 (2)'));
  assert.strictEqual(liOf('s2').children.length, 1);
  buttons('모두 펼치기')[0].onclick(); await settle();
  assert(text().includes('기대 효과: **fast**'));
  buttons('모두 접기')[0].onclick(); await settle();
  assert(!text().includes('기대 효과: **fast**'));
  buttons('모두 펼치기')[0].onclick(); await settle();
  const savedTree = JOINT.groups[0].members[1].tree, savedCalls = calls.length;
  // claunch-vmcg7: the default pick reads 자동 선택됨, a ruled-out option is
  // marked with its reason, a node under an option hangs inside that option.
  JOINT.groups[0].members[1].tree = [
    {id: 'h1', kind: 'decision', title: 'layout', choice: 'A', auto: true,
     options: [{label: 'A', effect: 'fast', risk: 'untested', recommended: true, default: true},
               {label: 'B', effect: 'safe', risk: 'slow'},
               {label: 'C', effect: 'cheap', risk: 'brittle', rejected: 'no **backup** `path`'}],
     children: [{id: 'h2', kind: 'decision', title: 'migrate on B', under: 'B', options: [{label: 'X', effect: 'x', risk: 'x'}], children: []},
                {id: 'h3', kind: 'step', title: 'common step', status: 'todo', children: []}]},
    // claunch-fiv0g: the user could not decide and asked for a re-discussion
    {id: 'h4', kind: 'decision', title: 'naming',
     options: [{label: 'X', effect: 'x', risk: 'x'}, {label: 'Y', effect: 'y', risk: 'y'}],
     rediscussed: {note: 'too vague', at: 'x'}, children: []},
  ];
  ctx.PlanPage._view().open(); await settle();
  const h1 = byTitle('layout');
  assert.strictEqual(h1.className, 'ptree-node ptree-decision ptree-decided');
  assert(h1.children[0].children.some(c => c.textContent === '자동 선택됨'));
  const hb = h1.children[1].children;
  assert.deepStrictEqual(hb.map(c => c.className), ['ptree-node ptree-option ptree-chosen ptree-recommended',
    'ptree-node ptree-option ptree-unchosen', 'ptree-node ptree-option ptree-unchosen ptree-rejected',
    'ptree-node ptree-step ptree-st-todo']);
  const hText = (n) => all(n).map(c => c.textContent).join('\n');
  assert(hText(hb[2]).includes('배제 이유: no **backup** `path`'));
  // Without the renderer the rejected line is the label plus the value as it
  // came, markers and all (claunch-pd2ng) -- same contract as effect/risk.
  const plainRejected = all(hb[2]).filter(n => n.className === 'plan-rejected');
  assert.strictEqual(plainRejected.length, 1, 'the rejected line was drawn');
  assert.strictEqual(plainRejected[0].textContent, '배제 이유: no **backup** `path`',
                     'the rejected value is the text, markers and all');
  assert.deepStrictEqual(plainRejected[0].children, [], 'nothing was rendered into the rejected line');
  assert(hText(hb[1]).includes('migrate on B') && hText(hb[1]).includes('선택되지 않은 안의 하위 항목'));
  assert(all(hb[1]).some(n => n.tag === 'li' && String(n.className).includes('ptree-inactive')));
  assert(!hText(hb[0]).includes('migrate on B'));
  // a decision the user asked to re-discuss says so, and is still undecided
  const h4 = byTitle('naming');
  assert.strictEqual(h4.className, 'ptree-node ptree-decision ptree-undecided');
  assert(hText(h4).includes('재논의 요청됨') && !hText(h4).includes('결정 필요'));

  JOINT.groups[0].members[1].tree = savedTree;
  ctx.PlanPage._view().open(); await settle();
  calls.length = savedCalls;                                     // the reads above are this case's own

  // a filter that keeps s2 keeps its group whole: s1 drawn, dimmed
  buttons('내 차례')[0].onclick(); await settle();
  assert.deepStrictEqual(rows(), ['s1', 's2']);
  const card = (session) => liOf(session).children[0].className;
  assert(card('s1').includes('ptree-dim') && !card('s2').includes('ptree-dim') && card('s2').includes('plan-stage-user'));
  buttons('내 차례')[0].onclick(); await settle();
  buttons('닫아도 됨')[0].onclick(); await settle();
  assert.deepStrictEqual(rows(), ['s3']);                       // no member of s1's group left: not drawn
  buttons('닫아도 됨')[0].onclick(); await settle();

  // the stage grouping
  buttons('단계별')[0].onclick(); await settle();
  assert.strictEqual(calls.length, 2);                           // no read: the rows are already here
  t = text();
  for (const want of ['세션 진행 개요', '내 차례 (1)', '닫아도 됨 (1)', '진행 중 (1)',
                      'Child — 단계 1/3 · 지금: write · 내 결정 대기 2건', '런이 기다림: choose: land?',
                      'improv-worker-v2 r3 · work · waiting_approval', 'improv-leader-v2 · standby'])
    assert(t.includes(want), `missing ${want}`);
  assert.deepStrictEqual(rows(), ['s2', 's3', 's1']);
  assert.strictEqual(all(host).find(n => n.tag === 'a').href, '#/s/s2');

  // stage filter, then off again
  buttons('닫아도 됨')[0].onclick(); await settle();
  assert.deepStrictEqual(rows(), ['s3']);
  buttons('닫아도 됨')[0].onclick(); await settle();
  assert.deepStrictEqual(rows(), ['s2', 's3', 's1']);

  // project filter
  const pick = all(host).find(n => n.tag === 'select');
  pick.value = 'claunch'; pick.onchange(); await settle();
  assert.deepStrictEqual(rows(), ['s2', 's1']);

  // aggregation: listed with no project; a running one's pane, kept across redraws
  const projectPick = () => all(host).find(n => n.tag === 'select' && n.attributes['aria-label'] === '프로젝트');
  projectPick().value = 'other'; projectPick().onchange(); await settle();
  assert.strictEqual(panes.length, 1);
  assert.deepStrictEqual([panes[0].opts.session, panes[0].opts.nested, panes[0].opened], ['agg', true, true]);
  assert(all(host).some(n => n.className === 'plan-page-agg-session' && n.href === '#/s/agg'));
  buttons('닫아도 됨')[0].onclick(); await settle();
  buttons('닫아도 됨')[0].onclick(); await settle();
  assert.strictEqual(panes.length, 1);                           // the same pane, not a new one each redraw
  // none running: the profiles are read once and the start posts the picked one
  projectPick().value = 'claunch'; projectPick().onchange(); await settle();
  assert.strictEqual(panes[0].stopped, true);
  assert(text().includes('claunch에는 실행 중인 집계 세션이 없습니다.'));
  const prof = all(host).find(n => n.tag === 'select' && n.attributes['aria-label'] === '집계 세션 프로필');
  assert.strictEqual(prof.children.map(o => o.value).join(), 'p1,p2');
  prof.value = 'p2'; prof.onchange();
  buttons('집계 세션 시작')[0].onclick(); await settle();
  assert.strictEqual(JSON.stringify(posts), JSON.stringify([['/api/plan/aggregators/claunch/start', {profile: 'p2'}]]));
  assert.strictEqual(calls.filter(c => c === '/api/profiles').length, 1);
  projectPick().value = ''; projectPick().onchange(); await settle();
  assert(text().includes('other: agg'));

  // back to the tree: the joint trees are read again
  const before = calls.filter(c => c === '/api/plan/joint?steps=1&live=1').length;
  buttons('트리')[0].onclick(); await settle();
  assert.strictEqual(calls.filter(c => c === '/api/plan/joint?steps=1&live=1').length, before + 1);
  assert.deepStrictEqual(rows(), ['s1', 's2', 's3']);

  // a session with a plan that no spawn or issue joins to another: its own
  // group, drawn as a branch of its project beside the others
  JOINT.groups.push({root: 's3', sessions: 1, waiting: 0, members: [
    {session: 's3', depth: 0, has_plan: true, parent: null, via: null, tree: [{id: 'z', kind: 'step', title: 'wrap', status: 'done', children: []}]}]});
  buttons('트리')[0].onclick(); await settle();
  assert.strictEqual(liOf('s3').parent.className, 'ptree ptree-sessions');
  assert.strictEqual(liOf('s3').parent.parent.className, 'ptree-node ptree-project');
  assert.strictEqual(projectName(liOf('s3')), 'other');
  assert(!text().includes('계획 없는 세션') && text().includes('wrap'));

  // ended sessions too
  buttons('끝난 세션 포함')[0].onclick(); await settle();
  assert(calls.includes('/api/plan/overview?all=1'));
  assert(calls.includes('/api/plan/joint?steps=1'), 'with ended sessions every tree is asked for');

  // The 10 s poll does not take the focus (claunch-nerp0.1). A field inside
  // the aggregation pane: the poll draws nothing while it is focused, and the
  // held-back draw happens once the field is left.
  projectPick().value = 'other'; projectPick().onchange(); await settle();
  const aggHost = all(host).find(n => n.className === 'plan-host');
  assert(aggHost, 'the aggregation pane is mounted');
  const field = new Element('textarea', doc);
  field.value = 'half typed';
  aggHost.append(field);
  field.focus();
  assert.strictEqual(doc.activeElement, field, 'the fake DOM holds the focus');
  OVERVIEW.rows.push({session: 's9', stage: 'working', project: 'other', status: 'busy', category: 'running', plan: null, run: null});
  OVERVIEW.counts.working += 1;
  ctx.PlanPage._view().open(); await settle();
  assert.strictEqual(doc.activeElement, field, 'a field being typed in keeps the focus');
  assert(!text().includes('s9'), 'the poll waited for the field to be left');
  timers.length = 0;                                  // drop the pending polls; keep only the settle
  field.blur(); runTimers(); await settle();
  assert(text().includes('s9'), 'the held-back poll draws once the field is left');
  assert.strictEqual(field.value, 'half typed', 'the field keeps what was typed in it');

  // A control keeps the focus across a redraw: the element is new, and the
  // focus is on it because the redraw found it by its data-plan-key.
  const stageToggle = buttons('단계별')[0];
  assert.strictEqual(stageToggle.getAttribute('data-plan-key'), 'by:stage');
  stageToggle.focus();
  OVERVIEW.counts.working += 1;
  ctx.PlanPage._view().open(); await settle();
  const redrawn = buttons('단계별')[0];
  assert.notStrictEqual(redrawn, stageToggle, 'the poll redrew the button');
  assert.strictEqual(doc.activeElement, redrawn, 'the redrawn control has the focus');

  // The page's scroll position comes back too: the redraw clears it.
  doc.activeElement = null;
  host.scrollTop = 180;
  OVERVIEW.counts.working += 1;
  ctx.PlanPage._view().open(); await settle();
  assert.strictEqual(host.scrollTop, 180, 'the scroll position is put back');

  /* ---- with the page's markdown renderer (claunch-ok72g.2.1) ---------- */
  // A second page, in its own context, with the real renderer on it. The
  // tree's own lines are still text; an option's effect and risk go through
  // mdInline, the label stays in front, and markup a body writes stays text
  // because the renderer builds nodes and never parses HTML.
  const doc2 = {createElement: tag => new Element(tag, doc2),
                createTextNode: value => { const n = new Element('#text', doc2); n.textContent = String(value); return n; },
                getElementById: () => host2, activeElement: null};
  const host2 = new Element('div', doc2);
  const OVERVIEW2 = {
    counts: {user: 1, blocked: 0, closable: 0, working: 0, idle: 0},
    rows: [{session: 'm1', stage: 'user', project: 'p', status: 'idle', category: 'running',
            plan: {title: 'M', steps: 1, done: 0, current: 'pick', waiting: 1}, run: null}],
    aggregators: [],
  };
  const JOINT2 = {groups: [{root: 'm1', sessions: 1, waiting: 1, members: [
    {session: 'm1', depth: 0, has_plan: true, parent: null, via: null, tree: [
      {id: 'q1', kind: 'decision', title: 'pick', choice: 'B', children: [], options: [
        {label: 'A', effect: '**fast** to write', risk: '<img src=x onerror=alert(1)>'},
        {label: 'B', effect: 'a `tiny` one', risk: 'slow\nand safe'},
        {label: 'C', effect: 'cheap', risk: 'brittle',
         rejected: 'no **backup** `path`, see <img src=x onerror=alert(2)>\nand no rollback'}]}]}]}]};
  const request2 = async (raw) => {
    const url = new URL(raw, 'http://test');
    if (url.pathname === '/api/plan/overview') return OVERVIEW2;
    if (url.pathname === '/api/plan/joint') return JOINT2;
    if (url.pathname === '/api/profiles') return {profile_options: []};
    throw new Error('unexpected ' + raw);
  };
  const ctx2 = vm.createContext({
    document: doc2, api: async () => { throw new Error('the page must use the injected request'); },
    URL, console, JSON, Object, String, Math, Promise, Set,
    makePlanPane: () => ({open: () => {}, stop: () => {}}),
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
  `, ctx2);
  vm.runInContext(fs.readFileSync(path.join(STATIC, 'plan-page.js'), 'utf8'), ctx2);
  ctx2.PlanPage.open({request: request2}); await settle();

  const classOf2 = (cls) => all(host2).filter(n => String(n.className).split(' ').includes(cls));
  const flat2 = (n) => all(n).map(x => x.textContent).join(' ').replace(/\s+/g, ' ').trim();
  const effect2 = classOf2('plan-effect');
  assert.strictEqual(effect2.length, 3, 'every option drew its effect');
  assert.strictEqual(effect2[0].tag, 'p', 'an option line stays one <p>');
  assert.strictEqual(effect2[0].textContent, '기대 효과: ', 'the label is still the line\'s own text');
  assert.strictEqual(flat2(effect2[0]).includes('기대 효과: fast to write'), true,
                     JSON.stringify(flat2(effect2[0])));
  /* Scoped to the line, not the page: the rejected reason below carries its
     own strong and code, and a page-wide count would read them as this one. */
  const within = (n, cls) => all(n).filter(x => String(x.className).split(' ').includes(cls));
  assert.strictEqual(within(effect2[0], 'md-strong').length, 1, '**fast** became a strong');
  assert(!flat2(effect2[0]).includes('**'), 'the emphasis markers are gone');
  assert.strictEqual(within(effect2[1], 'md-code').length, 1, 'the code span is a code element');
  assert(!flat2(effect2[1]).includes('`'), 'the backticks are gone');
  const risk2 = classOf2('plan-risk');
  assert.strictEqual(risk2.length, 3);
  assert.strictEqual(flat2(risk2[0]).includes('<img src=x onerror=alert(1)>'), true,
                     'markup written in a body is drawn as its own text');
  assert.strictEqual(all(host2).filter(n => n.tag === 'img').length, 0, 'no image element was built');
  assert.strictEqual(all(host2).filter(n => n.attributes && n.attributes.onerror).length, 0,
                     'no handler attribute was set');
  // A break the session wrote stays a break: two lines, a <br> between them.
  const br = risk2[1].children.findIndex(c => c.tag === 'br');
  assert(br > 0, 'the risk\'s own line break survives');
  assert.strictEqual(risk2[1].children[br - 1].textContent, 'slow');
  assert.strictEqual(risk2[1].children[br + 1].textContent, 'and safe');

  /* The rejected line takes the same road (claunch-pd2ng): it used to be one
     string joined with +, so its markers stayed letters. */
  const rejected2 = classOf2('plan-rejected');
  assert.strictEqual(rejected2.length, 1, 'the rejected line was drawn');
  assert.strictEqual(rejected2[0].tag, 'p', 'the rejected line stays one <p>');
  assert.strictEqual(rejected2[0].textContent, '배제 이유: ', 'the label is the line\'s own text');
  assert.strictEqual(flat2(rejected2[0]).includes('배제 이유: no backup path'), true,
                     JSON.stringify(flat2(rejected2[0])));
  assert(!flat2(rejected2[0]).includes('**'), 'the emphasis markers are gone from the rejected line');
  assert(!flat2(rejected2[0]).includes('`'), 'the backticks are gone from the rejected line');
  assert(all(rejected2[0]).filter(n => String(n.className).split(' ').includes('md-strong')).length === 1,
         '**backup** became a strong');
  assert(all(rejected2[0]).filter(n => String(n.className).split(' ').includes('md-code')).length === 1,
         '`path` became a code element');
  assert.strictEqual(flat2(rejected2[0]).includes('<img src=x onerror=alert(2)>'), true,
                     'markup in a rejected reason is drawn as its own text');
  assert.strictEqual(all(rejected2[0]).filter(n => n.tag === 'img').length, 0,
                     'no image element was built from the rejected reason');
  const br2 = rejected2[0].children.findIndex(c => c.tag === 'br');
  assert(br2 > 0, 'the rejected reason\'s own line break survives');
  assert.strictEqual(rejected2[0].children[br2 + 1].textContent, 'and no rollback',
                     'the line after the break came out as its own text');

  /* claunch-az31y.2.1: the open's first reads go out on their own
     (noBatch), the overview draws before the tree's steps arrive (a stage
     list under 트리 불러오는 중…, not a tree of no joins), the tree draws
     when they come, and the 10 s poll is batched again. */
  const host3 = new Element('div', doc);
  const doc3 = {createElement: tag => new Element(tag, doc3), getElementById: id => (id === 'plan-view' ? host3 : null),
                activeElement: null};
  host3.doc = doc3;
  const timers3 = [];
  const sent3 = [];
  let releaseJoint = null;
  async function request3(raw, method, body, opts) {
    sent3.push([raw, opts ? !!opts.noBatch : false]);
    const url = new URL(raw, 'http://test');
    if (url.pathname === '/api/plan/overview') return OVERVIEW;
    if (url.pathname === '/api/plan/joint') return new Promise(resolve => { releaseJoint = () => resolve(JOINT); });
    throw new Error('unexpected ' + raw);
  }
  const ctx3 = vm.createContext({
    document: doc3, api: async () => { throw new Error('the page must use the injected request'); },
    URL, console, JSON, Object, Promise, Set,
    makePlanPane: () => ({open() {}, stop() {}}),
    setTimeout: (fn) => { timers3.push(fn); return timers3.length; }, clearTimeout: () => {},
  });
  vm.runInContext(fs.readFileSync(path.join(STATIC, 'plan-page.js'), 'utf8'), ctx3);
  ctx3.PlanPage.open({request: request3}); await settle();
  assert.deepStrictEqual(sent3, [['/api/plan/overview', true], ['/api/plan/joint?steps=1&live=1', true]]);
  const text3 = () => all(host3).map(n => n.textContent).join('\n');
  assert(text3().includes('트리 불러오는 중…'), 'the overview drew before the tree came: ' + text3());
  assert(text3().includes('Child') && !text3().includes('계획 없는 세션'), text3());
  releaseJoint(); await settle();
  assert(!text3().includes('트리 불러오는 중…') && text3().includes('storage'), 'the tree drew when it came');
  sent3.length = 0;
  timers3.splice(0).forEach(fn => fn()); await settle();
  assert.deepStrictEqual(sent3.map(([, urgent]) => urgent), [false, false], 'the poll is batched');
  releaseJoint(); await settle();
  ctx3.PlanPage.stop();

  ctx.PlanPage.stop();
  console.log('ok');
})().catch(error => { console.error(error); process.exit(1); });
