/* Plan bodies in markdown (claunch-ok72g.2): the plan pane used to set
   textContent on every line a session writes, so a step's detail, the plan's
   goal and an option's effect and risk came out with their markers still in
   them. The pane now draws those four through the page's renderer (app.js
   mdInto for the block bodies, mdInline for a line that keeps its label).
   This checks the wiring against the REAL renderer, sliced out of app.js, so
   a grammar rule or a helper name that moves there cannot leave this green
   against a copy nobody runs. Three properties: the body lines render as
   markdown (a paragraph, a list, emphasis, a code span), the labels in front
   of an option's effect and risk stay in front, and a body that writes
   markup comes out as text -- the renderer builds nodes and never parses
   HTML. The fallback (a page that loads the pane without app.js, which is
   what every page did before it had a renderer)
   is checked last: the text stays as it was, markers and all. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const HERE = path.join(__dirname, '..', '..', 'src', 'claude_launcher', 'web', 'static');
const appSrc = fs.readFileSync(path.join(HERE, 'app.js'), 'utf8');
const paneSrc = fs.readFileSync(path.join(HERE, 'plan-pane.js'), 'utf8');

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
/* The constants come from the source too (mdrender_check.js does the same):
   a rule tightened in app.js must not be tested here as a copy. */
function sliceTo(decl, end) {
  const start = appSrc.indexOf(decl);
  if (start < 0) throw new Error('missing ' + decl);
  const stop = appSrc.indexOf(end, start);
  if (stop < 0) throw new Error('unterminated ' + decl);
  return appSrc.slice(start, stop + end.length);
}

/* ---- stub DOM: enough for both the renderer and the pane ---------------- */
class Element {
  constructor(tag, doc) {
    this.tag = tag; this.doc = doc || null;
    this.children = []; this.attributes = {}; this.textContent = ''; this.value = '';
    this.className = ''; this.parent = null; this.scrollTop = 0; this.listeners = {};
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
  removeEventListener(type, fn) { this.listeners[type] = (this.listeners[type] || []).filter(f => f !== fn); }
  focus() { if (this.doc) this.doc.activeElement = this; }
  blur() { if (this.doc && this.doc.activeElement === this) this.doc.activeElement = null; }
  dispatch(type) { for (let n = this; n; n = n.parent) (n.listeners[type] || []).forEach(fn => fn({type, target: this})); }
}
class TextNode {
  constructor(value) { this.tag = '#text'; this.children = []; this.textContent = String(value); this.parent = null; }
}

const PLAN = {
  session: 's1', revision: 3, title: 'Ship X', issue: 'claunch-x',
  goal: 'Ship **X** in one round\n\n- faster\n- safer\n\n```sh\nnpm test\n```\n\n'
      + '| check | state |\n|---|---|\n| goal | drawn |',
  steps: [
    {id: 's1', kind: 'step', title: 'read code', status: 'done', rev: 1, result: null,
     detail: 'read `app.js` first\n\n- the pane\n- the renderer'},
    {id: 'd1', kind: 'decision', title: 'storage', detail: 'where to keep it', rev: 2, result: null,
     options: [
       {label: 'A', effect: '**fast** to write', risk: 'untested', recommended: true},
       {label: 'B', effect: 'safe\nand slow', risk: '<img src=x onerror=alert(1)>'},
     ], children: []},
  ],
  closure: [{id: 'v1', kind: 'verify', title: 'open the pane', detail: 'press ☰ plan', rev: 1, result: null}],
  summary: {steps: 2, done: 1, current: 'storage', closable: false, waiting: 1, blockers: []},
};

async function request(raw, method = 'GET') {
  const url = new URL(raw, 'http://test');
  if (url.pathname === '/api/plan/rounds') throw Object.assign(Error('no rounds'), {status: 404});
  if (url.pathname === '/api/plan') return {session: 's1', plan: PLAN};
  if (url.pathname === '/api/plan/joint') throw Object.assign(Error('no joint'), {status: 404});
  throw new Error('unexpected ' + raw);
}

function context(withRenderer) {
  const doc = {createElement: tag => new Element(tag, doc), createTextNode: v => new TextNode(v), activeElement: null};
  const timers = [];
  const ctx = vm.createContext({
    document: doc, URL, console, JSON, Object, String, Math,
    setTimeout: fn => { timers.push(fn); return timers.length; }, clearTimeout: () => {},
  });
  if (withRenderer) {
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
      ${slice('mdList')}
      ${slice('mdTable')}
      ${slice('mdTableStart')}
      ${slice('mdBlocks')}
      ${slice('mdInto')}
      globalThis.mdInto = mdInto;
      globalThis.mdInline = mdInline;
    `, ctx);
  }
  vm.runInContext(paneSrc, ctx);
  return {ctx, doc, timers};
}

/* The stub keeps a plain string where a browser makes a text node (the pane's
   fallback does `parent.append(text)`), so the walk carries strings too. */
const all = node => typeof node === 'string' ? [node]
  : [node, ...(node.children || []).flatMap(c => all(c))];
const text = host => all(host).map(n => typeof n === 'string' ? n : n.textContent).join('\n');
/* The same with the stub's separators folded: a paragraph's words sit in
   more than one node (a strong, a code span), so containment is asked of the
   joined words, not of one node's own text. */
const flat = host => text(host).replace(/\s+/g, ' ').trim();
const byClass = (host, cls) => all(host).filter(n => (n.className || '').split(' ').includes(cls));
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };

(async () => {
  /* ---- with the renderer: the four body sites are markdown ------------ */
  const {ctx, doc} = context(true);
  const host = new Element('div', doc);
  ctx.PlanPane.mount(host, 's1', {request}); await settle();

  const goal = byClass(host, 'plan-goal');
  assert.strictEqual(goal.length, 1, 'the goal is drawn');
  assert(goal[0].className.split(' ').includes('md'), 'the goal carries the renderer\'s .md scope');
  assert.strictEqual(goal[0].tag, 'div', 'the goal is a block container, not a <p> holding <p>s');
  const goalP = byClass(goal[0], 'md-p');
  assert.strictEqual(goalP.length, 1, 'the goal line is one markdown paragraph');
  assert.strictEqual(flat(goal[0]).includes('Ship X in one round'), true, JSON.stringify(flat(goal[0])));
  assert(!flat(goal[0]).includes('**'), 'the emphasis markers are gone from the goal');
  assert.strictEqual(byClass(goal[0], 'md-strong').length, 1, '**X** became a strong');
  const goalList = byClass(goal[0], 'md-list');
  assert.strictEqual(goalList.length, 1, 'the goal\'s bullet lines became a list');
  assert.strictEqual(goalList[0].children.length, 2, 'two bullets');
  assert.strictEqual(flat(goalList[0]).includes('faster'), true);
  const goalPre = byClass(goal[0], 'md-pre');
  assert.strictEqual(goalPre.length, 1, 'the fenced block is a pre');
  assert.strictEqual(flat(goalPre[0]), 'npm test', 'the fence is not mistaken for a code span');
  const goalTable = byClass(goal[0], 'md-table');
  assert.strictEqual(goalTable.length, 1, 'the pipe table is a table');
  assert.strictEqual(byClass(goalTable[0], 'md-p').length, 0, 'the table rows are not read as paragraphs');
  assert.strictEqual(flat(goalTable[0]).includes('goal drawn'), true,
                     'the table cells came out one after the other');

  const detail = byClass(host, 'plan-detail');
  assert(detail.length >= 2, 'step and decision details are drawn');
  const stepDetail = detail.find(n => text(n).includes('app.js'));
  assert(stepDetail, 'the step detail rendered');
  assert.strictEqual(byClass(stepDetail, 'md-code').length, 1, 'the code span is a code element');
  assert.strictEqual(text(stepDetail).includes('`'), false, 'the backticks are gone');
  assert.strictEqual(byClass(stepDetail, 'md-list').length, 1, 'the detail\'s bullets became a list');

  const effect = byClass(host, 'plan-effect');
  const risk = byClass(host, 'plan-risk');
  assert.strictEqual(effect.length, 2);
  assert.strictEqual(risk.length, 2);
  /* The label stays the line's first text, the value draws after it. */
  assert.strictEqual(effect[0].tag, 'p', 'an option line stays one <p>');
  assert.strictEqual(effect[0].textContent, '기대 효과: ', 'the label is the line\'s own text');
  assert.strictEqual(flat(effect[0]).includes('기대 효과: fast to write'), true, JSON.stringify(flat(effect[0])));
  assert.strictEqual(byClass(effect[0], 'md-strong').length, 1, 'the effect\'s **fast** is a strong');
  assert(!flat(effect[0]).includes('**'), 'no markers left in the effect');
  /* A break the session wrote stays a break: the two lines sit in their own
     text nodes with a <br> between them, not folded into one line. */
  const br = effect[1].children.findIndex(c => c.tag === 'br');
  assert(br > 0, 'the effect\'s own line break survives');
  assert.strictEqual(effect[1].children[br - 1].textContent, 'safe');
  assert.strictEqual(effect[1].children[br + 1].textContent, 'and slow');

  /* Nothing in a plan body can become an element the body did not write. */
  assert.strictEqual(flat(risk[1]).includes('<img src=x onerror=alert(1)>'), true,
                     'the markup is drawn as its own text');
  assert.strictEqual(all(risk[1]).filter(n => n.tag === 'img').length, 0, 'no image element was built');
  assert.strictEqual(all(risk[1]).filter(n => n.attributes && n.attributes.onerror).length, 0,
                     'no handler attribute was set');
  assert.strictEqual(all(host).filter(n => n.tag === 'img').length, 0, 'nothing on the pane is an image');

  /* ---- without the renderer: the text stays as it was ----------------- */
  const plain = context(false);
  const host2 = new Element('div', plain.doc);
  plain.ctx.PlanPane.mount(host2, 's1', {request}); await settle();
  const goal2 = byClass(host2, 'plan-goal');
  assert.strictEqual(goal2.length, 1, 'the goal is still drawn without the renderer');
  assert.deepStrictEqual(goal2[0].children, [PLAN.goal], 'the raw text is kept verbatim, nothing is rendered');
  const effect2 = byClass(host2, 'plan-effect');
  assert.strictEqual(effect2[0].textContent, '기대 효과: ', 'the label is still the line\'s own text');
  assert.deepStrictEqual(effect2[0].children, ['**fast** to write'], 'the value is the text, markers and all');
  assert.strictEqual(flat(host2).includes('Ship **X** in one round'), true, 'the markers stay in the text');

  console.log('planmd_check: ok');
})().catch(exc => { console.error("FAIL: " + exc.message + "\n" + exc.stack); process.exit(1); });
