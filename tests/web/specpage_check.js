/* Real page module (spec-page.js), drawn into the box open() is handed
   (the Fleet page's 명세 import modal, claunch-ej2vw): paste → check errors, check → board
   workspace choice → leader choice → plan table, import confirm and result, a stop that resumes, and
   an answer that arrives after the route was left. The import is a job
   (claunch-9rjap): its count, current action and rows are polled (refresh()
   stands in for the timer), it can be cancelled, a second start attaches to
   the running job, and a page opened while a job runs finds it. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.attributes = {}; this.textContent = ''; this.value = ''; this.disabled = false; }
  appendChild(child) { this.children.push(child); return child; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  setAttribute(name, value) { this.attributes[name] = value; }
}
const root = new Element('div');
const calls = [];
let answers = {get: () => [200, {jobs: []}]}, delay = null, confirmed = true;
async function api(raw, opts = {}) {
  // POST: the last path segment (check, plan, import-jobs, cancel); GET:
  // `get`, answered from the whole path.
  const verb = (opts.method || 'GET') === 'GET' ? 'get' : raw.split('/').pop();
  const body = opts.body ? JSON.parse(opts.body) : raw;
  calls.push({verb, body});
  if (delay) { const d = delay; delay = null; await d; }
  const [status, result] = answers[verb](body);
  return {ok: status < 300, status, json: async () => result};
}
const SOURCE = fs.readFileSync(path.join(__dirname, '../../src/claude_launcher/web/static/spec-page.js'), 'utf8');
function page(el) {
  // No #spec-view: the module draws only into the box open() is given.
  const c = vm.createContext({document: {createElement: tag => new Element(tag), getElementById: () => null},
    api, confirm: () => confirmed, console, encodeURIComponent});
  vm.runInContext(SOURCE, c);
  c.root = el;
  return c;
}
const ctx = page(root);
const all = (node = root) => [node, ...node.children.flatMap(c => typeof c === 'object' ? all(c) : [])];
const button = label => all().find(n => n.tag === 'button' && n.textContent === label);
const labelled = label => all().find(n => n.attributes['aria-label'] === label);
const texts = tag => all().filter(n => n.tag === tag).map(n => n.textContent);
async function settle() { for (let i = 0; i < 8; i++) await new Promise(resolve => setImmediate(resolve)); }
const SPEC = {name: 'night-sense', title: '', mesh: 'spec-night-sense', mesh_mode: 'new',
  leader_mode: 'ask', candidates: ['s29'], workspace: '', agents: 4, issues: 4,
  board_dir: '', board_error: 'this spec names no workspace', workspaces: ['night-ws']};
const checked = body => body.workspace
  ? {...SPEC, workspace: body.workspace, board_dir: '/w/night', board_error: ''} : SPEC;
(async () => {
  ctx.SpecPage.open(root);
  assert(button('검증').disabled, 'nothing to check yet');
  // Paste a broken spec: the validator's lines are shown, nothing else.
  answers.check = () => [400, {error: '2 problem(s) in the spec', errors: ['agents[1].kind: must be a string', '<b>x</b>']}];
  const area = labelled('명세 YAML');
  area.value = 'spec: 1\n'; area.oninput();
  button('검증').onclick(); await settle();
  assert.deepStrictEqual(texts('li'), ['agents[1].kind: must be a string', '<b>x</b>']);
  assert(!all().some(n => n.tag === 'b'), 'error text is text, not markup');
  assert(!button('plan 미리보기'));
  // A valid spec: summary, leader choice (ask → nothing chosen), plan.
  answers.check = body => [200, {errors: [], spec: checked(body)}];
  labelled('명세 YAML').value = 'spec: 1\nname: night-sense\n'; labelled('명세 YAML').oninput();
  button('검증').onclick(); await settle();
  assert(all().some(n => n.tag === 'p' && n.textContent.startsWith('night-sense · 메시 spec-night-sense')));
  assert.strictEqual(ctx.SpecPage.leaderChoice(), '');
  assert(button('import 실행').disabled, 'import waits for a plan');
  // No workspace in the spec: the board is unknown and said so.
  assert(texts('p').includes('this spec names no workspace'));
  assert.deepStrictEqual(labelled('워크스페이스').children.map(o => o.value), ['', 'night-ws']);
  answers.plan = body => body.leader ? [200, {actions: [{do: 'mesh-create'}, {do: 'mesh-join'}],
    lines: ['mesh-create  mesh=spec-night-sense', 'mesh-join    session=s29']}]
    : [400, {error: 'this spec leaves the leader to the import: pass own or shared:<session>', leader_error: true}];
  button('plan 미리보기').onclick(); await settle();
  assert(texts('p').some(t => t.includes('pass own or shared')), 'the leader error sits by the choice');
  labelled('리더').value = 'shared'; labelled('리더').onchange();
  assert.strictEqual(labelled('리더 세션').value, 's29', 'the single candidate is prefilled');
  assert.strictEqual(ctx.SpecPage.leaderChoice(), 'shared:s29');
  button('plan 미리보기').onclick(); await settle();
  assert.strictEqual(calls.at(-1).body.leader, 'shared:s29');
  assert(texts('td').includes('mesh-join    session=s29'));
  assert(texts('h3').includes('plan — action 2개'));
  // own: a profile field, sent with the import.
  labelled('리더').value = 'own'; labelled('리더').onchange();
  assert(!labelled('리더 세션') && labelled('프로필'));
  labelled('프로필').value = 'nc'; labelled('프로필').oninput();
  button('plan 미리보기').onclick(); await settle();
  assert(button('import 실행').disabled, 'a plan alone does not choose the board');
  // Choosing the workspace re-checks with it and shows the resolved board.
  labelled('워크스페이스').value = 'night-ws'; labelled('워크스페이스').onchange(); await settle();
  assert.strictEqual(calls.at(-1).verb, 'check');
  assert.strictEqual(calls.at(-1).body.workspace, 'night-ws');
  assert(texts('p').includes('import가 쓰는 보드: /w/night'));
  assert.strictEqual(labelled('워크스페이스').value, 'night-ws', 'the choice stays offered');
  button('plan 미리보기').onclick(); await settle();
  assert.strictEqual(calls.at(-1).body.workspace, 'night-ws');
  assert(!button('import 실행').disabled);
  // Declined confirmation: no request.
  confirmed = false; const before = calls.length;
  button('import 실행').onclick(); await settle();
  assert.strictEqual(calls.length, before);
  // The import starts a job and follows it: count, current action, rows.
  confirmed = true;
  const JOB = {id: 'sij-1', spec: 'night-sense', state: 'running', done: 0, total: 3, current: '', log: [], log_from: 0};
  const row = (what, detail) => ({do: 'issue', what, result: 'created', detail});
  const jobs = verb => calls.filter(c => c.verb === verb);
  answers['import-jobs'] = () => [202, {ok: true, job: JOB}];
  let poll = () => [200, {job: {...JOB, done: 1, current: 'issue        key=frame', log: [row('frame', 't-1')], log_from: 0}}];
  answers.get = raw => poll(raw);
  button('import 실행').onclick(); await settle();
  assert.deepStrictEqual(jobs('import-jobs').at(-1).body, {yaml: 'spec: 1\nname: night-sense\n', workspace: 'night-ws', leader: 'own', profile: 'nc'});
  assert.strictEqual(calls.at(-1).body, '/api/spec/import-jobs/sij-1?since=0');
  assert(texts('span').includes('1 / 3 action'));
  assert(texts('p').includes('실행 중: issue        key=frame'));
  assert(texts('td').includes('t-1'));
  assert(button('import 실행').disabled && labelled('명세 YAML').readOnly, 'one import at a time, its text kept');
  assert.strictEqual(labelled('import 진행').value, 1);
  // The next poll asks only for the rows after the ones shown.
  poll = () => [200, {job: {...JOB, done: 2, log: [row('w1', 't-2')], log_from: 1}}];
  await ctx.SpecPage.refresh(); await settle();
  assert.strictEqual(calls.at(-1).body, '/api/spec/import-jobs/sij-1?since=1');
  assert(texts('td').includes('t-1') && texts('td').includes('t-2'));
  // Cancel: confirmed, asked, shown until the job says it stopped.
  answers.cancel = () => [200, {ok: true, job: {...JOB, state: 'cancelling'}}];
  confirmed = false; button('import 취소').onclick(); await settle();
  assert(!jobs('cancel').length, 'a declined confirm sends nothing');
  confirmed = true; button('import 취소').onclick(); await settle();
  assert.strictEqual(jobs('cancel').length, 1);
  assert(button('취소 요청됨').disabled);
  poll = () => [200, {job: {...JOB, state: 'cancelled', done: 2, error: 'import cancelled after 2 of 3 action(s)', resumable: true, log: [], log_from: 2}}];
  await ctx.SpecPage.refresh(); await settle();
  assert(texts('p').some(t => t.includes('취소했다') && t.includes('action 2개')));
  assert(!button('import 취소') && !button('import 실행').disabled && !labelled('명세 YAML').readOnly);
  assert(texts('td').includes('t-2'), 'the rows that ran stay');
  // A stop: the job fails, its log is shown and the page says a rerun continues.
  poll = () => [200, {job: {...JOB, state: 'failed', status: 409, error: 'br create failed', resumable: true,
    log: [row('frame', 't-1')], log_from: 0}}];
  button('import 실행').onclick(); await settle();
  assert(texts('p').includes('br create failed'));
  assert(texts('p').some(t => t.includes('이어서 진행')));
  assert(texts('td').includes('t-1'));
  poll = () => [200, {job: {...JOB, state: 'done', done: 1, total: 1, log: [{do: 'spawn', what: 'ue1', result: 'created', detail: 's-ue1'}], log_from: 0}}];
  button('import 실행').onclick(); await settle();
  assert(texts('p').includes('import 완료 — 1개 action'));
  // The same spec already running: the page attaches to that job.
  answers['import-jobs'] = () => [409, {error: 'already running', already_running: true,
    job: {id: 'sij-9', spec: 'night-sense', state: 'running', done: 0, total: 2}}];
  poll = raw => [200, {job: {id: 'sij-9', spec: 'night-sense', state: 'running', done: 1, total: 2, current: '', log: [row('frame', 't-9')], log_from: 0}}];
  button('import 실행').onclick(); await settle();
  assert.strictEqual(calls.at(-1).body, '/api/spec/import-jobs/sij-9?since=0');
  assert(texts('p').some(t => t.includes('이미 실행 중')));
  assert(texts('span').includes('1 / 2 action') && texts('td').includes('t-9'));
  // A page opened while a job runs finds it (a reload, another tab).
  const other = new Element('div');
  const reopened = page(other);
  poll = raw => raw.endsWith('?state=active')
    ? [200, {jobs: [{id: 'sij-9', spec: 'night-sense', state: 'running', done: 1, total: 2}]}]
    : [200, {job: {id: 'sij-9', spec: 'night-sense', state: 'done', done: 2, total: 2, log: [row('frame', 't-9'), row('w1', 't-10')], log_from: 0}}];
  reopened.SpecPage.open(other); await settle();
  const seen = (n => [n, ...n.children.flatMap(c => typeof c === 'object' ? seen(c) : [])]);
  const otherTexts = tag => seen(other).filter(n => n.tag === tag).map(n => n.textContent);
  assert(otherTexts('td').includes('t-10'), 'the job found on open is read and drawn');
  assert(otherTexts('p').includes('import 완료 — 2개 action'));
  // The first page reads the end of the job it attached to.
  await ctx.SpecPage.refresh(); await settle();
  assert(texts('p').includes('import 완료 — 2개 action'));
  answers.get = () => [200, {jobs: []}];
  // A milestone spec's Fleet proposal is drawn: a refusal with its reason
  // and preflight rows, and a filed one with a button that opens it.
  answers['import-jobs'] = () => [202, {ok: true, job: {...JOB, id: 'sij-p'}}];
  poll = () => [200, {job: {...JOB, id: 'sij-p', state: 'done', done: 1, total: 1, log: [row('M', 't-m')], log_from: 0,
    fleet_proposal: {status: 'refused', epic: 'sz-1', why: 'preflight failed: planner.server: SSL',
      preflight: [{id: 'server', label: 'planner.server', ok: false, detail: 'self-signed certificate'},
                  {id: 'repo', label: 'planner.repo', ok: true, detail: ''}]}}}];
  answers.get = raw => poll(raw);
  button('import 실행').onclick(); await settle();
  assert(texts('h3').includes('Fleet 실행 제안'));
  assert(texts('td').includes('제안이 거절되었다') && texts('td').includes('preflight failed: planner.server: SSL'));
  assert(texts('h3').includes('사전 점검 — 실패 1건 / 2건'));
  assert(texts('td').includes('self-signed certificate') && texts('td').includes('통과'));
  assert(!button('제안 열기'), 'a refusal has nothing to open');
  const opened = [];
  ctx.FleetPage = {openProposal: id => opened.push(id)};
  poll = () => [200, {job: {...JOB, id: 'sij-p', state: 'done', done: 1, total: 1, log: [], log_from: 0,
    fleet_proposal: {status: 'filed', epic: 'sz-1', why: 'Fleet 실행 제안 fp-1 을 올렸다', proposal: {id: 'fp-1'}}}}];
  button('import 실행').onclick(); await settle();
  assert(texts('td').includes('제안을 올렸다'));
  button('제안 열기').onclick();
  assert.deepStrictEqual(opened, ['fp-1']);
  answers.get = () => [200, {jobs: []}];
  // Editing the text drops everything that described the old text.
  labelled('명세 YAML').value = 'spec: 1\nname: other\n'; labelled('명세 YAML').oninput();
  assert(!button('plan 미리보기') && !texts('td').length);
  // ...and the workspace chosen for it: the next check sends none.
  answers.check = body => [200, {errors: [], spec: checked(body)}];
  button('검증').onclick(); await settle();
  assert(!('workspace' in calls.at(-1).body));
  // A spec that names its workspace: no choice, its board is shown.
  answers.check = () => [200, {errors: [], spec: {...SPEC, workspace: 'shelter-zero', board_dir: '/w/shelter', board_error: ''}}];
  button('검증').onclick(); await settle();
  assert(!labelled('워크스페이스') && texts('p').includes('import가 쓰는 보드: /w/shelter'));
  // Closing the modal invalidates an outstanding answer.
  let release; delay = new Promise(resolve => { release = resolve; });
  button('검증').onclick(); ctx.SpecPage.stop();
  const frozen = root.children;
  release(); await settle(); assert.strictEqual(root.children, frozen);
  console.log('ok');
})().catch(error => { console.error(error); process.exit(1); });
