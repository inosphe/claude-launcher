/* The Fleet management screen (claunch-rlta1) on the real fleet-page.js
   over a fake DOM: statusView draws the delegated workers, a worker that
   holds a scope has its reap button disabled with the reason, an idle one
   reaps through POST .../actions/reap {session}, no "add worker" button
   exists, an input press sends {value}, and a value over the workers cap
   is asked about (409 needs_cap) and sent again with cap: true only when
   the person agrees. A scope whose clerk record carries pass_markers
   (gds6-0qw1.9.1) gets the 「설계 전 통과」 chip; one without does not. */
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
let confirmed = true, prompted = '2', answer = null;
async function api(raw, opts = {}) {
  const body = opts.body ? JSON.parse(opts.body) : undefined;
  calls.push({key: `${opts.method || 'GET'} ${raw}`, body});
  const [status, result] = answer(body);
  return {ok: status < 300, status, json: async () => result};
}
const asked = [];
const ctx = vm.createContext({
  document: {createElement: tag => new Element(tag), getElementById: () => root, body: new Element('body')},
  api, console, setTimeout: () => 0, clearTimeout: () => {},
  confirm: q => { asked.push(q); return confirmed; },
  prompt: (q, v) => { asked.push(q); return prompted; },
  SpecPage: {load: () => {}, open: () => {}, stop: () => {}},
  location: {hash: '#/fleet'},
});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../../src/claude_launcher/web/static/fleet-page.js'), 'utf8'), ctx);
const all = node => [node, ...node.children.flatMap(c => typeof c === 'object' ? all(c) : [])];
const action = (id, verb, target, extra = {}) => ({id, label: id, help: '', run: `${verb} ${target}`, verb, target,
  available: true, why: '', node: '', ...extra});
const S = {
  launch: {id: 'fl-1', preset: 'milestone', at: 't', mesh: 'm', workspace: 'w'}, preset_found: true, at: 't',
  sessions: [], planner: null, human_steps: [], progress: null,
  milestone: {spec: 'm', error: '', state: {assignments: {}}, rows: [
    {id: 's1', title: '', state: 'waiting', clerk: {kind: 'pass', text: '설계 전 통과 (판 r2) — 산출물 없음', wait: false,
      pass_markers: [{line: 'artifact_unprocessed', reason: '산출물 없음 — 설계 전 표식 통과'}]}},
    {id: 's2', title: '', state: 'waiting', clerk: {kind: 'pass', text: '서기 통과 (판 r2)', wait: false, pass_markers: []}}]},
  workers: {rows: [
    {session: 'm-w1', class: 'active', scopes: ['s2'], group: 'w', reapable: false, why: '범위를 쥐고 있다: s2(진행 중)'},
    {session: 'm-w2', class: 'parked', scopes: ['s1'], group: 'w', reapable: false, why: '범위를 쥐고 있다: s1(결정 대기·hold)'},
    {session: 'm-w3', class: 'idle', scopes: [], group: 'w', reapable: true, why: ''}],
    delegations: [{id: 'dl-1', group: 'w', max: 3, live: 3}], max: 3, live: 3, room: 0, concurrency: 1},
  actions: [action('wake', 'report', 'woke'), action('concurrency', 'input', 'concurrency', {value: 1}),
            action('reap', 'reap', 'w', {group: 'w'})],
};
(async () => {
  const pressed = [];
  const view = ctx.FleetPage.statusView(S, {press: (a, extra) => pressed.push([a.id, extra]), refresh: () => {}, busy: '', notice: ''});
  const nodes = view.flatMap(all);
  const labelled = label => nodes.find(n => n.attributes['aria-label'] === label);
  assert(labelled('워커'), 'the workers block is drawn');
  for (const w of ['m-w1', 'm-w2', 'm-w3']) assert(labelled(`워커 ${w}`), `row ${w}`);
  assert.strictEqual(labelled('정리 m-w1').disabled, true, 'a worker holding a running scope cannot be reaped');
  assert.strictEqual(labelled('정리 m-w1').title, '범위를 쥐고 있다: s2(진행 중)');
  assert.strictEqual(labelled('정리 m-w2').disabled, true, 'a parked worker cannot be reaped');
  assert(nodes.some(n => n.textContent === '범위를 쥐고 있다: s1(결정 대기·hold)'), 'the reason is on the row');
  assert.strictEqual(labelled('정리 m-w3').disabled, false);
  labelled('정리 m-w3').onclick();
  assert.deepStrictEqual(JSON.parse(JSON.stringify(pressed)), [['reap', {session: 'm-w3'}]]);
  assert(!labelled('동작 reap'), 'reap is not on the action bar');
  assert(!nodes.some(n => n.tag === 'button' && /추가/.test(n.textContent)), 'no add-worker button');
  assert(nodes.some(n => n.textContent.includes('위임 상한 3 · 살아 있음 3 · 여유 0')));
  const mark = labelled('범위 s1 설계 전 통과');
  assert(mark && mark.textContent === '설계 전 통과', 'a pass before any design is marked');
  assert.strictEqual(mark.title, '산출물 없음 — 설계 전 표식 통과');
  assert(!labelled('범위 s2 설계 전 통과'), 'a plain pass is not marked');

  // reap press: confirms, posts the session
  answer = () => [200, {ok: true, killed: true}];
  let notice = await ctx.FleetPage.pressAction('fl-1', S.actions[2], () => {}, {session: 'm-w3'});
  assert.deepStrictEqual(calls.at(-1), {key: 'POST /api/fleet/launches/fl-1/actions/reap', body: {session: 'm-w3'}});
  assert.strictEqual(notice, 'reap: m-w3 종료');

  // input under the cap: one post with {value}
  prompted = '2'; answer = () => [200, {ok: true}];
  notice = await ctx.FleetPage.pressAction('fl-1', S.actions[1]);
  assert.deepStrictEqual(calls.at(-1).body, {value: 2});
  assert.strictEqual(notice, 'concurrency: 반영됨');

  // over the cap: 409 needs_cap, the person agrees, sent again with cap: true
  prompted = '5'; calls.length = 0;
  answer = body => body.cap ? [200, {ok: true, cap: {delegation: 'dl-1', max: 5}}]
    : [409, {error: 'x', needs_cap: {max: 3, wanted: 5, ceiling: 6, delegation: 'dl-1', group: 'w'}}];
  notice = await ctx.FleetPage.pressAction('fl-1', S.actions[1]);
  assert.deepStrictEqual(calls.map(c => c.body), [{value: 5}, {value: 5, cap: true}]);
  assert(asked.at(-1).includes('워커 상한도 5 로 함께 올릴까'));
  assert.strictEqual(notice, 'concurrency: 반영됨 · 워커 상한 5');

  // the person declines: nothing is sent again
  confirmed = false; calls.length = 0;
  notice = await ctx.FleetPage.pressAction('fl-1', S.actions[1]);
  assert.deepStrictEqual(calls.map(c => c.body), [{value: 5}]);
  assert.strictEqual(notice, 'concurrency: 바꾸지 않음 — 워커 상한 3');

  // a cancelled prompt sends nothing
  prompted = null; calls.length = 0;
  assert.strictEqual(await ctx.FleetPage.pressAction('fl-1', S.actions[1]), null);
  assert.strictEqual(calls.length, 0);
  console.log('ok');
})().catch(error => { console.error(error); process.exit(1); });
