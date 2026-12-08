/* Real page module (fleet-page.js), the 명세 import · 에픽 관리 modal
   (claunch-ej2vw): the Fleet head's two buttons open one modal; 명세 import
   hands SpecPage the modal's box and keeps it across pane switches; 에픽
   관리 lists the chosen workspace's open milestone epics
   (GET /api/fleet/epics), sends only the planner fields that changed
   (POST .../planner) and shows set_planner's refusal, closes an epic only
   after a confirmation (POST .../close), deletes a spec's issues only
   after its preview and the typed spec name (POST .../delete-preview,
   .../delete, claunch-0h6d4), and a proposal opened from the
   import result replaces the modal. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.attributes = {}; this.textContent = ''; this.value = ''; this.disabled = false; this.style = {}; this.dataset = {}; this.parentNode = null; this.classList = {add: () => {}}; }
  appendChild(child) { this.children.push(child); if (typeof child === 'object') child.parentNode = this; return child; }
  append(...items) { items.forEach(i => this.appendChild(i)); }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  removeChild(child) { this.children = this.children.filter(c => c !== child); child.parentNode = null; }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name]; }
}
const root = new Element('div');
const body = new Element('body');
const calls = [];
let confirmed = true, confirms = [];
const EDITABLE = ['candidate_test', 'command', 'server', 'landing'];
const epic = (spec, issue, extra = {}) => ({spec, issue, title: `${spec} title`, status: 'open',
  planner: {candidate_test: 'make test', command: 'gds6 design', server: 'http://p', landing: ''},
  planner_error: '', children: 3, open_children: 2, ...extra});
let EPICS = [epic('sz-M1', 'e1'), epic('sz-M2', 'e2', {open_children: 0}), epic('bare', 'e3', {planner_error: 'e3: the epic records no readable planner block'})];
let plannerAnswer = body => [200, {ok: true, epic: 'e1', changed: Object.entries(body.set).map(([key, v]) => ({key, old: 'make test', new: v}))}];
const answers = {
  'GET /api/fleet/presets': () => [200, {presets: [], default: '', kinds: [], issue_modes: [], max_count: 12, tiers: [], dir: '/h'}],
  'GET /api/profiles': () => [200, {profiles: []}],
  'GET /api/projects': () => [200, {projects: []}],
  'GET /api/workspaces': () => [200, {workspaces: [{name: 'ws'}, {name: 'other'}]}],
  'GET /api/mesh?view=rail': () => [200, {meshes: []}],
  'GET /api/fleet/epics?workspace=ws': () => [200, {workspace: 'ws', board_dir: '/w/ws', editable: EDITABLE, epics: EPICS}],
  'GET /api/fleet/epics?workspace=other': () => [400, {error: 'workspace other: no board', workspace_error: true}],
  'POST /api/fleet/epics/sz-M1/planner': b => plannerAnswer(b),
  'POST /api/fleet/epics/sz-M1/close': () => { EPICS = EPICS.filter(e => e.spec !== 'sz-M1'); return [200, {ok: true, epic: 'e1'}]; },
  'POST /api/fleet/epics/sz-M2/delete-preview': b => [200, {workspace: 'ws', preview: {spec: 'sz-M2', epic: 'e2', count: 4,
    by_status: {open: 3, in_progress: 0, closed: 1}, dependencies: 5, dry_run: null,
    outside: [{id: 'o9', title: 'waits', status: 'open', assignee: '', on: ['e2.1']}],
    refusals: b.allow_outside ? [] : [{code: 'outside_dependents', why: '세트 밖 이슈 1개가 이 이슈들에 의존한다: o9'}],
    ok: !!b.allow_outside, fleet: {proposals: [{id: 'fp-7', status: 'pending'}], queue: [], blocking: []}}}],
  'POST /api/fleet/epics/sz-M2/delete': () => { EPICS = EPICS.filter(e => e.spec !== 'sz-M2');
    return [200, {ok: true, spec: 'sz-M2', epic: 'e2', count: 4, deleted: ['e2'], remaining: [], record: '/d/spec-deletions/ws-sz-M2.json',
      fleet: {declined: ['fp-7'], queue_ended: []}}]; },
  'GET /api/fleet/proposals/fp-1': () => [404, {error: 'no fleet proposal fp-1'}],
};
async function api(raw, opts = {}) {
  const key = `${opts.method || 'GET'} ${raw}`;
  const b = opts.body ? JSON.parse(opts.body) : undefined;
  calls.push({key, body: b});
  const answer = answers[key];
  assert(answer, `unexpected call ${key}`);
  const [status, result] = answer(b);
  return {ok: status < 300, status, json: async () => result};
}
const specCalls = [];
const ctx = vm.createContext({
  document: {createElement: tag => new Element(tag), getElementById: () => root, body},
  api, confirm: msg => { confirms.push(msg); return confirmed; }, console,
  setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
  SpecPage: {open: el => specCalls.push(['open', el]), stop: () => specCalls.push(['stop']), load: () => true},
  location: {hash: '#/fleet'},
});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../../src/claude_launcher/web/static/fleet-page.js'), 'utf8'), ctx);
const all = (node) => [node, ...node.children.flatMap(c => typeof c === 'object' ? all(c) : [])];
const inModal = () => all(body);
const button = (label, nodes = inModal()) => nodes.find(n => n.tag === 'button' && n.textContent === label);
const labelled = label => inModal().find(n => n.attributes['aria-label'] === label);
const texts = tag => inModal().filter(n => n.tag === tag).map(n => n.textContent);
async function settle() { for (let i = 0; i < 8; i++) await new Promise(resolve => setImmediate(resolve)); }
(async () => {
  ctx.FleetPage.open();
  await settle();
  // The head carries both buttons beside the tabs.
  assert(button('명세 import', all(root)) && button('에픽 관리', all(root)), 'the Fleet head opens the modal');
  // 명세 import: one modal, SpecPage drawn into its box.
  button('명세 import', all(root)).onclick();
  assert.strictEqual(body.children.length, 1);
  assert(labelled('명세 import · 에픽 관리'), 'the modal is a labelled dialog');
  assert.strictEqual(specCalls.at(-1)[0], 'open');
  const host = specCalls.at(-1)[1];
  assert(inModal().includes(host), 'the box SpecPage draws into is in the modal');
  // 에픽 관리: the import stops polling; no workspace yet, nothing read.
  button('에픽 관리').onclick();
  assert.deepStrictEqual(specCalls.at(-1), ['stop']);
  assert.strictEqual(body.children.length, 1, 'the same modal, the other pane');
  assert(!calls.some(c => c.key.startsWith('GET /api/fleet/epics')));
  assert(texts('p').some(t => t.includes('workspace를 고르면')));
  // A workspace: its open epics.
  labelled('에픽 workspace').value = 'ws'; labelled('에픽 workspace').onchange(); await settle();
  assert.strictEqual(calls.at(-1).key, 'GET /api/fleet/epics?workspace=ws');
  assert(labelled('에픽 sz-M1') && labelled('에픽 sz-M2') && labelled('에픽 bare'));
  assert(texts('p').includes('보드: /w/ws'));
  assert(texts('span').some(t => t.startsWith('e1 · open · 하위 이슈 3개(열림 2개)')));
  assert.strictEqual(labelled('sz-M1 candidate_test').value, 'make test');
  assert.strictEqual(labelled('sz-M1 landing').value, '', 'a value the epic does not record is empty');
  // An epic without a readable planner block: its reason, no fields, no save.
  assert(texts('p').includes('e3: the epic records no readable planner block'));
  assert(!labelled('bare candidate_test'));
  const card = label => all(labelled(`에픽 ${label}`));
  assert(!button('planner 저장', card('bare')) && button('에픽 닫기', card('bare')));
  // Save with nothing changed: no request.
  const before = calls.length;
  button('planner 저장', card('sz-M1')).onclick(); await settle();
  assert.strictEqual(calls.length, before);
  assert(texts('p').includes('sz-M1: 바뀐 값이 없다'));
  // One field changed: only that key is sent, the list is read again.
  labelled('sz-M1 candidate_test').value = 'make quick'; labelled('sz-M1 candidate_test').oninput();
  button('planner 저장', card('sz-M1')).onclick(); await settle();
  const sent = calls.find(c => c.key === 'POST /api/fleet/epics/sz-M1/planner');
  assert.deepStrictEqual(sent.body, {workspace: 'ws', set: {candidate_test: 'make quick'}});
  assert.strictEqual(calls.at(-1).key, 'GET /api/fleet/epics?workspace=ws');
  assert(texts('p').some(t => t.includes('candidate_test 값을 바꿨다') && t.includes('PLANNER CHANGED')));
  // set_planner's refusal is shown as it says it; the typed value stays.
  plannerAnswer = () => [400, {error: 'planner: an empty value for candidate_test'}];
  labelled('sz-M1 candidate_test').value = ''; labelled('sz-M1 candidate_test').oninput();
  button('planner 저장', card('sz-M1')).onclick(); await settle();
  assert(texts('p').includes('sz-M1: planner: an empty value for candidate_test'));
  assert.strictEqual(labelled('sz-M1 candidate_test').value, '');
  // Close: a declined confirmation sends nothing; the message names the open children.
  confirmed = false;
  const n = calls.length;
  button('에픽 닫기', card('sz-M1')).onclick(); await settle();
  assert.strictEqual(calls.length, n, 'declined: no request');
  assert(confirms.at(-1).includes('e1(sz-M1)') && confirms.at(-1).includes('열린 하위 이슈 2개'));
  confirmed = true;
  button('에픽 닫기', card('sz-M1')).onclick(); await settle();
  assert(calls.some(c => c.key === 'POST /api/fleet/epics/sz-M1/close'));
  assert(!labelled('에픽 sz-M1'), 'a closed epic leaves the list');
  assert(texts('p').includes('에픽 e1(sz-M1)을 닫았다'));
  // Delete (claunch-0h6d4): the preview first; an outside dependent refuses
  // until confirmed; the run button needs the spec name typed back.
  button('에픽 삭제', card('sz-M2')).onclick(); await settle();
  assert.deepStrictEqual(calls.at(-1), {key: 'POST /api/fleet/epics/sz-M2/delete-preview', body: {workspace: 'ws', allow_outside: false}});
  const panel = () => all(labelled('sz-M2 삭제 미리보기'));
  assert(panel().some(n => n.tag === 'p' && n.textContent.includes('이슈 4개') && n.textContent.includes('closed 1') && n.textContent.includes('의존성 5개')));
  assert(panel().some(n => n.tag === 'li' && n.textContent.startsWith('o9 (open) waits → e2.1')));
  assert(panel().some(n => n.tag === 'p' && n.textContent.includes('세트 밖 이슈 1개')));
  assert(button('삭제 실행', panel()).disabled, 'refused: no run');
  assert(!labelled('sz-M2 삭제 확인'), 'no confirmation field while refused');
  labelled('sz-M2 세트 밖 의존 끊기').checked = true; labelled('sz-M2 세트 밖 의존 끊기').onchange(); await settle();
  assert.deepStrictEqual(calls.at(-1).body, {workspace: 'ws', allow_outside: true});
  assert(panel().some(n => n.tag === 'p' && n.textContent.includes('fp-7')), 'the pending proposal is named');
  assert(button('삭제 실행', panel()).disabled, 'nothing typed yet');
  labelled('sz-M2 삭제 확인').value = 'sz-M'; labelled('sz-M2 삭제 확인').oninput();
  assert(button('삭제 실행', panel()).disabled, 'a wrong name keeps it off');
  labelled('sz-M2 삭제 확인').value = 'sz-M2'; labelled('sz-M2 삭제 확인').oninput();
  assert(!button('삭제 실행', panel()).disabled);
  button('삭제 실행', panel()).onclick(); await settle();
  const del = calls.find(c => c.key === 'POST /api/fleet/epics/sz-M2/delete');
  assert.deepStrictEqual(del.body, {workspace: 'ws', confirm: 'sz-M2', allow_outside: true});
  assert(!labelled('에픽 sz-M2'), 'a deleted epic leaves the list');
  assert(texts('p').some(t => t.includes('sz-M2: 이슈 4개를 삭제했다') && t.includes('ws-sz-M2.json') && t.includes('fp-7')));
  // A board that cannot be read: its error, no list.
  labelled('에픽 workspace').value = 'other'; labelled('에픽 workspace').onchange(); await settle();
  assert(texts('p').includes('workspace other: no board'));
  // Back to the import pane: SpecPage is handed the same box again.
  button('명세 import').onclick();
  assert.deepStrictEqual(specCalls.at(-1), ['open', host], 'the editor box is kept across panes');
  // A proposal opened from the import result replaces the modal.
  await ctx.FleetPage.openProposal('fp-1');
  assert.strictEqual(ctx.FleetPage._state().specPane, null, 'the spec modal closed');
  assert.strictEqual(body.children.length, 1, 'one modal at a time');
  assert(texts('div').includes('no fleet proposal fp-1'));
  // The 닫기 button closes it.
  ctx.FleetPage.openSpec('epics');
  assert.strictEqual(ctx.FleetPage._state().specPane, 'epics');
  button('닫기').onclick();
  assert.strictEqual(ctx.FleetPage._state().specPane, null);
  console.log('ok');
})().catch(error => { console.error(error); process.exit(1); });
