/* Real page module (fleet-page.js) on a fake DOM: the preset list loads,
   a project fills its workspace and mesh, the opening task expands the
   tree through the daemon, per-level and per-member profiles are sent,
   launch pins the previewed name and prefix, 「명세 import로 열기」 hands the
   spec to SpecPage in the 명세 import modal, the editor adds a group, checks it and saves the
   document, and an answer that arrives after the route was left is
   dropped. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.attributes = {}; this.textContent = ''; this.value = ''; this.disabled = false; this.style = {}; this.dataset = {}; }
  appendChild(child) { this.children.push(child); return child; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name]; }
}
const root = new Element('div');
const calls = [];
let delay = null, confirmed = true, timers = [];
const PROFILES = ['sr', 'ds4', 'glm-flash'];
const GROUPS = [
  {id: 'coord', label: '코디네이터', kind: 'coordinator', depth: 0, count: 1},
  {id: 'lead', label: '리드', kind: 'sub-lead', depth: 1, count: 2},
  {id: 'w', label: '워커', kind: 'worker', depth: 2, count: 4}];
const row = (handle, kind, depth, extra = {}) => ({handle, id: handle, kind, depth, workflow: 'improv-worker-v2', issue: 'pending', ...extra});
const SHAPE = [row('coord', 'coordinator', 0, {workflow: 'improv-coordinator-v2', issue: 'lane', issue_key: 'root'}),
  row('lead1', 'sub-lead', 1, {parent: 'coord', relation: 'independent', issue: 'lane'}),
  row('lead1-w1', 'worker', 2, {parent: 'lead1', relation: 'stacked'})];
const PRESET = {name: 'coordinator-leads-workers', title: '코디네이터 · 리드 · 워커', source: 'builtin', errors: [],
  params: {leads: {label: '리드 수', default: 2, min: 1, max: 6}, workers: {label: '리드당 워커 수', default: 2, min: 0, max: 6}},
  groups: GROUPS, shape: SHAPE, yaml: 'fleet: 1\n'};
const DOC = {fleet: 1, name: PRESET.name, title: PRESET.title, params: PRESET.params,
  root: {id: 'coord', kind: 'coordinator', children: [{id: 'lead', kind: 'sub-lead', count: 'leads', issue: 'lane', children: []}]}};
const answers = {
  'GET /api/fleet/presets': () => [200, {presets: [PRESET], default: PRESET.name, kinds: ['coordinator', 'sub-lead', 'worker', 'reviewer'],
    issue_modes: ['lane', 'pending', 'none'], max_count: 12, tiers: ['economy'], dir: '/h/fleet-presets'}],
  'GET /api/profiles': () => [200, {profiles: PROFILES}],
  'GET /api/projects': () => [200, {projects: [{name: 'claunch', default_workspace: 'claunch-ws', default_mesh: 'claunch'}]}],
  'GET /api/workspaces': () => [200, {workspaces: [{name: 'claunch-ws'}, {name: 'other'}]}],
  'GET /api/mesh?view=rail': () => [200, {meshes: [{name: 'claunch'}]}],
  // claunch-po8mi: the pack candidates are the catalog less the on-demand ones.
  'GET /api/prompt-packs': () => [200, {catalog: [{id: 'common', title: '공통'}, {id: 'beads', title: 'beads'},
    {id: 'retrospective', title: '회고', delivery: 'on-demand'}], on_demand_packs: ['retrospective']}],
  'POST /api/fleet/check': body => [200, {doc: body.doc || DOC, yaml: 'fleet: 1\nname: x\n', errors: [], groups: GROUPS, shape: SHAPE}],
  'POST /api/fleet/expand': body => [200, {yaml: 'spec: 1\n', name: 'fleet-coordinator-leads-workers-11052100', prefix: 'f11052100',
    mesh: body.launch.mesh, mesh_mode: 'attach', board_dir: '/w/claunch', board_error: '',
    agents: SHAPE.map(r => ({...r, handle: `f11052100-${r.handle}`, profile: body.launch.profiles[r.id] || 'sr'})),
    preview: {tasks: [{key: 'root', type: 'epic'}]}, lines: ['spawn coord', 'spawn lead1']}],
  'POST /api/fleet/launch': () => [200, {ok: true, name: 'fleet-coordinator-leads-workers-11052100', prefix: 'f11052100',
    mesh: 'claunch', log: [
      {do: 'issue', what: 'root', result: 'created', detail: 'claunch-abc'},
      {do: 'spawn', what: 'coord', result: 'created', detail: 's-1'},
      {do: 'spawn', what: 'lead1', result: 'exists', detail: 's-9'},
    ]}],
};
/* The milestone queue (claunch-ptgkg): a running head and two waiting rows. */
const qrow = (id, name, status, extra = {}) => ({id, name, status, title: '', workspace: 'claunch-ws', filename: '',
  epic: '', proposal: '', error: '', note: '', queued_at: '2026-11-17T04:00:00+00:00', ...extra});
let QROWS = [qrow('mq-a', 'a-m1', 'running', {epic: 'claunch-e1', proposal: 'fp-1'}), qrow('mq-b', 'b-m1', 'queued'), qrow('mq-c', 'c-m1', 'queued')];
const qview = extra => [200, {rows: QROWS, wait: 'a-m1 진행 중 — 범위 1/3 닫힘, next wait', ...extra}];
Object.assign(answers, {
  'GET /api/fleet/launches?limit=50': () => [200, {launches: []}],
  'GET /api/fleet/milestone-queue': () => qview(),
  'POST /api/spec/check': body => [200, {errors: [], spec: {name: 'd-m1', issues: 4, workspace: body.workspace || 'claunch-ws'}}],
  'POST /api/fleet/milestone-queue': body => {
    if (QROWS.some(r => r.name === 'd-m1')) return [409, {error: '명세 d-m1 는 이미 대기열에 있다(mq-d, queued)'}];
    QROWS = [...QROWS, qrow('mq-d', 'd-m1', 'queued', {filename: body.filename})];
    return qview({ok: true});
  },
  'POST /api/fleet/milestone-queue/mq-c/move': () => { QROWS = [QROWS[0], QROWS[2], QROWS[1], ...QROWS.slice(3)]; return qview({ok: true}); },
  'DELETE /api/fleet/milestone-queue/mq-b': () => { QROWS = QROWS.filter(r => r.id !== 'mq-b'); return qview({ok: true}); },
  'POST /api/fleet/milestone-queue/next': () => { QROWS = [{...QROWS[0], status: 'done'}, {...QROWS[1], status: 'running'}, ...QROWS.slice(2)]; return qview({ok: true}); },
});
async function api(raw, opts = {}) {
  const key = `${opts.method || 'GET'} ${raw}`;
  const body = opts.body ? JSON.parse(opts.body) : undefined;
  calls.push({key, body});
  if (delay) { const d = delay; delay = null; await d; }
  const answer = answers[key] || (key.startsWith('PUT /api/fleet/presets/') ? () => [200, {ok: true, preset: {}}] : null);
  assert(answer, `unexpected call ${key}`);
  const [status, result] = answer(body);
  return {ok: status < 300, status, json: async () => result};
}
const handed = [], specHosts = [];
const body = new Element('body');
const ctx = vm.createContext({
  document: {createElement: tag => new Element(tag), getElementById: () => root, body},
  api, confirm: () => confirmed, console,
  setTimeout: fn => { timers.push(fn); return timers.length; }, clearTimeout: () => {},
  SpecPage: {load: (text, opts) => handed.push({text, opts}), open: el => specHosts.push(el), stop: () => {}},
  location: {hash: '#/fleet'},
});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../../src/claude_launcher/web/static/fleet-page.js'), 'utf8'), ctx);
const all = (node = root) => [node, ...node.children.flatMap(c => typeof c === 'object' ? all(c) : [])];
const button = label => all().find(n => n.tag === 'button' && n.textContent === label);
const labelled = label => all().find(n => n.attributes['aria-label'] === label);
const texts = tag => all().filter(n => n.tag === tag).map(n => n.textContent);
/* Theme (claunch-d0hji.1): the light page is derived by theme.js, which
   rewrites every colour in the sheet -- a hand-written light block would be
   rewritten too and come back dark. So the fleet tokens are written once,
   dark, and their derived values must read as a light page. */
{
  const css = fs.readFileSync(path.join(__dirname, '../../src/claude_launcher/web/static/style.css'), 'utf8');
  assert(!/data-theme="light"\][^{]*#fleet-view/.test(css), 'no hand-written light rule for #fleet-view');
  // The proposal modal (claunch-9t953) and the session's Fleet pane
  // (claunch-zjbjs) sit outside #fleet-view and read the same tokens: one
  // rule declares them for all three.
  const block = /#fleet-view, \.fl-modal-back, \.fleet-pane-host \{([^}]*)\}/.exec(css)[1];
  const token = name => new RegExp(`${name}:\\s*([^;]+);`).exec(block)[1].trim();
  const theme = require(path.join(__dirname, '../../src/claude_launcher/web/static/theme.js'));
  const lum = c => { const [r, g, b] = theme.parseColor(c); return (Math.max(r, g, b) + Math.min(r, g, b)) / 2 / 255; };
  for (const name of ['--fl-background', '--fl-panel-background', '--fl-raise-background']) {
    assert(lum(token(name)) < 0.2, `${name} is dark in the dark theme`);
    assert(lum(theme.lightValue(token(name), name)) > 0.8, `${name} turns light in the light theme`);
  }
  assert(lum(theme.lightValue(token('--fl-text'), '--fl-text')) < 0.2, '--fl-text turns dark in the light theme');
}
async function settle() { for (let i = 0; i < 8; i++) await new Promise(resolve => setImmediate(resolve)); }
async function tick() { const due = timers; timers = []; due.forEach(fn => fn()); await settle(); }
(async () => {
  ctx.FleetPage.open();
  await settle();
  assert(labelled('프리셋 coordinator-leads-workers'), 'the built-in is a card');
  const {L} = ctx.FleetPage._state();
  assert.strictEqual(L.preset, 'coordinator-leads-workers', 'the default preset is picked');
  assert.deepStrictEqual({...L.params}, {leads: 2, workers: 2}, 'its params start at their defaults');
  // The preset's shape is drawn before there is a task; no launch yet.
  assert(texts('strong').includes('lead1-w1'));
  assert(button('Fleet 시작').disabled && button('명세 import로 열기').disabled);
  await tick();
  assert.strictEqual(calls.at(-1).key, 'POST /api/fleet/check', 'no task: the counts are checked, not expanded');
  // A project fills its default workspace and mesh; the mesh is known: attach.
  labelled('project').value = 'claunch'; labelled('project').onchange();
  assert.strictEqual(labelled('workspace').value, 'claunch-ws');
  assert.strictEqual(labelled('mesh').value, 'claunch');
  assert(texts('span').some(t => t.startsWith('기존 메시에 합류')));
  // Profiles: the root's default, one level, and -- per member -- one card.
  labelled('기본 프로필').value = 'sr'; labelled('기본 프로필').onchange();
  labelled('lead 레벨 프로필').value = 'ds4'; labelled('lead 레벨 프로필').onchange();
  labelled('리드 수').value = '1'; labelled('리드 수').oninput();
  labelled('오프닝 태스크').value = '로그인 개편\n세부'; labelled('오프닝 태스크').oninput();
  await tick();
  const expand = calls.filter(c => c.key === 'POST /api/fleet/expand').at(-1);
  assert(expand, 'a task expands through the daemon');
  assert.deepStrictEqual(JSON.parse(JSON.stringify(expand.body.launch)), {task: '로그인 개편\n세부', project: 'claunch', workspace: 'claunch-ws',
    mesh: 'claunch', params: {leads: 1, workers: 2}, profiles: {lead: 'ds4'}, default_profile: 'sr'});
  assert(texts('strong').includes('f11052100-lead1'), 'the expansion draws the prefixed handles');
  assert(texts('div').includes('메시 claunch (합류) · 핸들 접두사 f11052100'));
  assert(!button('Fleet 시작').disabled);
  labelled('멤버별 프로필').checked = true; labelled('멤버별 프로필').onchange();
  const pick = labelled('f11052100-lead1-w1 프로필');
  assert(pick, 'per-member profile pickers appear on the cards');
  pick.value = 'glm-flash'; pick.onchange(); await tick();
  assert.strictEqual(calls.filter(c => c.key === 'POST /api/fleet/expand').at(-1).body.launch.profiles['lead1-w1'], 'glm-flash');
  // Declined confirmation: nothing is sent.
  confirmed = false; let before = calls.length;
  button('Fleet 시작').onclick(); await settle();
  assert.strictEqual(calls.length, before);
  // Launch pins the previewed name and prefix.
  confirmed = true;
  button('Fleet 시작').onclick(); await settle();
  const launched = calls.at(-1);
  assert.strictEqual(launched.key, 'POST /api/fleet/launch');
  assert.strictEqual(launched.body.launch.name, 'fleet-coordinator-leads-workers-11052100');
  assert.strictEqual(launched.body.launch.prefix, 'f11052100');
  // The started fleet is said in full, not as a one-line notice: who is
  // running (with the name each session is known by), what the board holds
  // for them, and the mesh/board the launch used.
  assert(texts('h3').includes('시작한 fleet'), 'the tree is what started, not what would start');
  assert(texts('strong').includes('fleet 시작됨'));
  assert(texts('div').includes('세션 2개 — 새로 만듦 1 · 기존 재사용 1'));
  assert(texts('div').includes('보드 이슈 1개 — 새로 만듦 1'));
  assert(texts('div').includes('메시 claunch (기존 메시에 합류) · 핸들 접두사 f11052100'));
  const link = text => all().find(n => n.tag === 'a' && n.textContent === text);
  assert.strictEqual(link('s-1').attributes.href, '#/s/s-1', 'a started session links to its session page');
  assert.strictEqual(link('s-9').attributes.href, '#/s/s-9');
  assert.strictEqual(link('claunch-abc').attributes.href, '#/beads/claunch-abc', 'the lane issue links to the board');
  const deepText = n => typeof n === 'string' ? n
    : [n.textContent, ...n.children.map(deepText)].join('');
  const cell = list => list.map(deepText);
  const startedTable = all().find(n => n.tag === 'table' && String(n.className).includes('fl-started-table'));
  const rows = startedTable.children.slice(1);
  assert.deepStrictEqual(cell(rows[0].children), ['f11052100-coord', 'coordinator', 'sr', 's-1', 'claunch-abc']);
  assert.deepStrictEqual(cell(rows[1].children), ['f11052100-lead1', 'sub-lead', 'sr', 's-9 기존', '—']);
  assert(texts('summary').includes('action 로그 3개'), 'the action log is still there, folded');
  // Once started, the primary action is not "start it again".
  assert(!button('Fleet 시작'));
  button('새 fleet 시작').onclick();
  assert(button('Fleet 시작') && !all().some(n => n.tag === 'strong' && n.textContent === 'fleet 시작됨'));
  // A stop mid-way keeps what ran, and says a rerun continues it.
  answers['POST /api/fleet/launch'] = () => [409, {error: 'br create failed', resumable: true,
    log: [{do: 'spawn', what: 'coord', result: 'created', detail: 's-1'}], name: 'n1', prefix: 'p1'}];
  button('Fleet 시작').onclick(); await settle();
  assert(texts('pre').includes('br create failed'));
  assert(texts('p').some(t => t.includes('이어서 진행')));
  assert(texts('strong').includes('fleet 시작 중단'));
  assert(texts('div').includes('세션 1개 — 새로 만듦 1'), 'what ran before the stop is listed');
  assert.strictEqual(L.prefix, 'p1');
  assert(button('이어서 실행'), 'the same button resumes the stopped launch');
  // The expansion opens in the 명세 import modal (claunch-ej2vw): no page change.
  button('명세 import로 열기').onclick();
  assert.deepStrictEqual(JSON.parse(JSON.stringify(handed)), [{text: 'spec: 1\n', opts: {workspace: 'claunch-ws', profile: 'sr'}}]);
  assert.strictEqual(ctx.location.hash, '#/fleet');
  assert.strictEqual(body.children.length, 1, 'the modal is open');
  assert.strictEqual(specHosts.length, 1, 'SpecPage draws into the modal');
  assert.strictEqual(ctx.FleetPage._state().specPane, 'import');
  ctx.FleetPage.closeSpec();
  assert.strictEqual(ctx.FleetPage._state().specPane, null);
  // The editor: add a group under the lead, check, save the document.
  button('Presets').onclick();
  await settle();
  assert(labelled('그룹 coord') && labelled('그룹 lead'));
  labelled('그룹 lead').onclick();
  assert.strictEqual(labelled('그룹 id').value, 'lead');
  button('+ 하위 그룹').onclick();
  const {E} = ctx.FleetPage._state();
  assert.strictEqual(E.selected, 'w1', 'the new group is selected');
  assert(E.dirty && texts('h3').includes('coordinator-leads-workers · 저장 안 됨'));
  await tick();
  const checked = calls.at(-1);
  assert.strictEqual(checked.key, 'POST /api/fleet/check');
  assert.strictEqual(checked.body.doc.root.children[0].children[0].kind, 'worker');
  assert(!button('저장').disabled);
  button('저장').onclick(); await settle();
  const saved = calls.find(c => c.key.startsWith('PUT '));
  assert.strictEqual(saved.key, 'PUT /api/fleet/presets/coordinator-leads-workers');
  assert.strictEqual(saved.body.doc.root.children[0].children[0].id, 'w1');
  assert(texts('p').some(t => t.startsWith('저장됨 — coordinator-leads-workers')));
  // Prompt packs per group (claunch-po8mi): the offerable packs are boxes,
  // an on-demand one is not; ticking writes the node's list in catalog order,
  // the check sees it, and clearing every box drops the key.
  labelled('그룹 w1').onclick();
  const w1 = () => E.doc.root.children[0].children[0];
  assert(labelled('팩 common') && labelled('팩 beads'), 'each offerable pack is a box');
  assert(!labelled('팩 retrospective'), 'an on-demand pack is not offered');
  labelled('팩 beads').checked = true; labelled('팩 beads').onchange();
  labelled('팩 common').checked = true; labelled('팩 common').onchange();
  assert.deepStrictEqual([...w1().prompt_packs], ['common', 'beads'], 'the list keeps the catalog order');
  await tick();
  assert.deepStrictEqual([...calls.at(-1).body.doc.root.children[0].children[0].prompt_packs], ['common', 'beads']);
  labelled('팩 common').checked = false; labelled('팩 common').onchange();
  labelled('팩 beads').checked = false; labelled('팩 beads').onchange();
  assert(!('prompt_packs' in w1()), 'no box ticked: no key');
  // A pack the node names that is not on offer stays listed, ticked, so it can be cleared.
  w1().prompt_packs = ['ghost']; labelled('그룹 lead').onclick(); labelled('그룹 w1').onclick();
  assert(labelled('팩 ghost') && labelled('팩 ghost').checked, 'an unknown pack shows to be cleared');
  labelled('팩 ghost').checked = false; labelled('팩 ghost').onchange();
  assert(!('prompt_packs' in w1()));
  await tick();
  // Errors from the check are listed as text and block the save.
  answers['POST /api/fleet/check'] = body => [200, {doc: body.doc, yaml: '', errors: ['root: <b>x</b>']}];
  labelled('프리셋 제목').value = '새 제목'; labelled('프리셋 제목').oninput(); await tick();
  assert(texts('li').includes('root: <b>x</b>') && !all().some(n => n.tag === 'b'));
  assert(button('저장').disabled);
  // The status tab opens on the milestone queue (claunch-ptgkg): its rows in
  // order, why the head waits, and a running row that cannot be moved or removed.
  button('현황').onclick(); await settle();
  const queue = labelled('마일스톤 대기열');
  assert(queue, 'the status tab has the milestone queue block');
  const qnames = () => all(labelled('마일스톤 대기열')).filter(n => n.tag === 'tr' && n.dataset && n.dataset.state)
    .map(n => `${n.attributes['aria-label']}:${n.dataset.state}`);
  assert.deepStrictEqual(qnames(), ['대기열 a-m1:running', '대기열 b-m1:queued', '대기열 c-m1:queued']);
  assert(texts('p').includes('대기: a-m1 진행 중 — 범위 1/3 닫힘, next wait'));
  assert(!labelled('a-m1 빼기') && !labelled('a-m1 위로'), 'a running row has no move or remove');
  assert(labelled('b-m1 위로').disabled && labelled('c-m1 아래로').disabled, 'the ends of the waiting rows do not move further');
  assert(button('대기열에 넣기').disabled, 'nothing to queue before a file is read');
  // A file is read, checked through the spec check, and queued.
  labelled('명세 파일').files = [{name: 'm2.yaml', text: async () => 'spec: 1\nname: d-m1\n'}];
  labelled('명세 파일').onchange(); await settle();
  const checked2 = calls.filter(c => c.key === 'POST /api/spec/check').at(-1);
  assert.strictEqual(checked2.body.yaml, 'spec: 1\nname: d-m1\n');
  assert(texts('p').includes('m2.yaml — 명세 d-m1 · 일감 4개 · workspace claunch-ws'));
  button('대기열에 넣기').onclick(); await settle();
  const queued = calls.filter(c => c.key === 'POST /api/fleet/milestone-queue').at(-1);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(queued.body)), {yaml: 'spec: 1\nname: d-m1\n', filename: 'm2.yaml'});
  assert(texts('p').includes('대기열에 넣었다 — d-m1'));
  assert.deepStrictEqual(qnames().at(-1), '대기열 d-m1:queued');
  // The same spec again: the daemon's refusal is said, the queue is unchanged.
  labelled('명세 파일').files = [{name: 'm2.yaml', text: async () => 'spec: 1\nname: d-m1\n'}];
  labelled('명세 파일').onchange(); await settle();
  button('대기열에 넣기').onclick(); await settle();
  assert(texts('p').includes('명세 d-m1 는 이미 대기열에 있다(mq-d, queued)'));
  assert.strictEqual(qnames().length, 4);
  // Reorder, remove (after a confirmation), and move on by hand.
  labelled('c-m1 위로').onclick(); await settle();
  assert.deepStrictEqual(calls.at(-1).body, {to: 'up'});
  assert.deepStrictEqual(qnames().slice(1, 3), ['대기열 c-m1:queued', '대기열 b-m1:queued']);
  confirmed = false; before = calls.length;
  labelled('b-m1 빼기').onclick(); await settle();
  assert.strictEqual(calls.length, before, 'a declined confirmation removes nothing');
  confirmed = true;
  labelled('b-m1 빼기').onclick(); await settle();
  assert.strictEqual(calls.at(-1).key, 'DELETE /api/fleet/milestone-queue/mq-b');
  assert(!qnames().some(n => n.startsWith('대기열 b-m1')));
  button('다음 시작').onclick(); await settle();
  assert.strictEqual(calls.at(-1).key, 'POST /api/fleet/milestone-queue/next');
  assert.deepStrictEqual(qnames().slice(0, 2), ['대기열 a-m1:done', '대기열 c-m1:running']);
  assert(labelled('c-m1 제안 열기') === undefined, 'a row without a proposal offers none');
  button('Presets').onclick(); await settle();
  // Leaving the route invalidates an outstanding answer.
  let release; delay = new Promise(resolve => { release = resolve; });
  labelled('프리셋 제목').oninput(); timers.forEach(fn => fn()); timers = [];
  ctx.FleetPage.stop();
  const frozen = root.children;
  release(); await settle(); assert.strictEqual(root.children, frozen);
  console.log('ok');
})().catch(error => { console.error(error); process.exit(1); });
