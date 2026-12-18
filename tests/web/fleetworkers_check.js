/* The Fleet management screen (claunch-rlta1) on the real fleet-page.js
   over a fake DOM: statusView draws the delegated workers, a worker that
   holds a scope has its reap button disabled with the reason, an idle one
   reaps through POST .../actions/reap {session}, no "add worker" button
   exists, an input press sends {value}, and a value over the workers cap
   is asked about (409 needs_cap) and sent again with cap: true only when
   the person agrees. A scope whose clerk record carries pass_markers
   (gds6-0qw1.9.1) gets the 「설계 전 통과」 chip; one without does not.
   claunch-q2f9b: the cap line stands apart from the concurrency line, says
   why there is no cap, shows 「여유 0(초과 n)」 over a lowered cap; a cap
   press under the concurrency is confirmed before confirm: true goes; an
   attach press lists every delegation row before confirm: true goes.
   claunch-einu7 item 2b: a blocker's 「뒤에 막힌 것」 line is drawn as its
   own line with its own scope links, beside the front blocker line.
   claunch-qssy1.3: the 「결정 대기」 banner gives each waiting scope a link
   that opens its decision -- the DECISION WAIT comment's decision card
   (http(s) only), else the planner run row's link, else the scope's gds6
   frame, else 「공개 주소 미설정」 -- and a 「행으로」 button that scrolls to
   its row. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.attributes = {}; this.textContent = ''; this.className = ''; this.value = ''; this.disabled = false; this.style = {}; this.dataset = {}; }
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
  document: {createElement: tag => new Element(tag),
    createTextNode: text => ({tag: '#text', children: [], attributes: {}, textContent: String(text),
      className: '', value: '', disabled: false, style: {}, dataset: {}}),
    getElementById: () => root, body: new Element('body')},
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
  assert.strictEqual(labelled('워커 상한').textContent, '워커 상한 3 · 살아 있음 3 · 여유 0');
  assert(nodes.some(n => n.textContent === '동시 진행 1'), 'the concurrency is its own line');

  // no delegation: the cap line still stands, with the reason. claunch-einu7
  // item 2c: the line itself now says 「위임 없음」 and the per-worker chip is
  // gone -- the two said one thing twice.
  const none = {...S, workers: {...S.workers, rows: [], delegations: [], max: 0, live: 0, room: null,
    why: '이 launch 에는 위임이 없어 새 워커는 모두 승인 카드'}};
  const noneNodes = ctx.FleetPage.statusView(none, {press: () => {}, refresh: () => {}, busy: '', notice: ''}).flatMap(all);
  assert.strictEqual(noneNodes.find(n => n.attributes['aria-label'] === '워커 상한').textContent,
    '워커 상한: 없음(위임 없음) — 이 launch 에는 위임이 없어 새 워커는 모두 승인 카드');

  // claunch-einu7 item 2c: with no delegation at all, no row repeats
  // 「위임 없음」; with a delegation that exists, a worker it did not make still
  // says so (the cap line cannot say that for it).
  const undeleg = {...S, workers: {...S.workers, rows: [
    ...S.workers.rows, {session: 'm-w9', class: 'idle', scopes: [], group: '', reapable: true,
      delegated: false, why: ''}]}};
  const undelegNodes = ctx.FleetPage.statusView(undeleg, {press: () => {}, refresh: () => {}, busy: '', notice: ''}).flatMap(all);
  assert(undelegNodes.some(n => n.textContent === '위임 없음'), 'a worker outside the delegation is marked');
  const noDelegRows = {...undeleg, workers: {...undeleg.workers, delegations: [], max: 0, live: 0,
    room: null, why: 'x'}};
  const noDelegNodes = ctx.FleetPage.statusView(noDelegRows, {press: () => {}, refresh: () => {}, busy: '', notice: ''}).flatMap(all);
  assert(!noDelegNodes.some(n => n.textContent === '위임 없음'), 'the cap line already said it for the block');

  // claunch-einu7 item 2a: a merging worker says 「병합 대기」, not 「진행 중」
  const merging = {...S, workers: {...S.workers, rows: [
    ...S.workers.rows, {session: 'm-w4', class: 'merging', scopes: ['s3'], group: 'w',
      reapable: false, why: '범위를 쥐고 있다: s3(병합 대기)'}]}};
  const mergeNodes = ctx.FleetPage.statusView(merging, {press: () => {}, refresh: () => {}, busy: '', notice: ''}).flatMap(all);
  const w4 = mergeNodes.find(n => n.attributes['aria-label'] === '워커 m-w4');
  assert(w4.children.some(c => c.textContent === '병합 대기'), 'the chip says the merge is pending');

  // claunch-einu7 item 2b: the blocker behind gds6's own is drawn as its own
  // line, 「뒤에 막힌 것」, with that line's own scope links. Each line names a
  // different scope (f1 / a3) so neither line can stand in for the other's
  // links; both links carry an href (linkTo falls back to a span without one).
  const progress = {...S, progress: {cells: [], blocker: {
    code: 'run_failed', turn: 'agent', message: '실행이 실패했다', link: '#/beads/run-1',
    scopes: [{id: 'f1', link: '#/beads/f1', frame_link: '#/frame/f1'}],
    also: [{code: 'landing_wait', turn: 'agent', message: '착지를 기다린다', link: '#/beads/run-2',
      scopes: [{id: 'a3', link: '#/beads/a3'}]}]}}};
  const pgNodes = ctx.FleetPage.statusView(progress, {press: () => {}, refresh: () => {}, busy: '', notice: ''}).flatMap(all);
  const front = pgNodes.find(n => n.attributes['aria-label'] === '막힌 이유');
  assert(front, 'the front blocker line stands');
  assert.strictEqual(front.dataset.code, 'run_failed');
  const behind = pgNodes.filter(n => n.attributes['aria-label'] === '뒤에 막힌 것');
  assert.strictEqual(behind.length, 1, 'the blocker behind is drawn once');
  assert(behind[0].className.split(' ').includes('fl-pg-blocker-also'), 'it is drawn as the behind line');
  assert.strictEqual(behind[0].dataset.code, 'landing_wait');
  const scoped = line => line.children
    .flatMap(c => (c.className || '').split(' ').includes('fl-pg-scopes') ? c.children : [])
    .filter(c => (c.className || '').split(' ').includes('fl-pg-scope'))
    .map(n => [n.textContent, n.href]);
  assert.deepStrictEqual(scoped(front), [['f1', '#/beads/f1']], 'the front line links its own scope');
  assert.deepStrictEqual(scoped(behind[0]), [['a3', '#/beads/a3']], 'the behind line links its own scope');

  // a cap lowered under the live workers: none is ended, the excess shows
  const over = {...S, workers: {...S.workers, delegations: [{id: 'dl-1', group: 'w', max: 1, live: 3}],
    max: 1, live: 3, room: 0, over: 2}};
  const overNodes = ctx.FleetPage.statusView(over, {press: () => {}, refresh: () => {}, busy: '', notice: ''}).flatMap(all);
  assert.strictEqual(overNodes.find(n => n.attributes['aria-label'] === '워커 상한').textContent,
    '워커 상한 1 · 살아 있음 3 · 여유 0(초과 2)');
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

  // cap: the value goes; under the concurrency the person is asked first
  const cap = action('cap', 'cap', 'w', {value: 3, group: 'w'});
  confirmed = true; prompted = '1'; calls.length = 0;
  answer = body => body.confirm ? [200, {ok: true, cap: {delegation: 'dl-1', max: 1, live: 3, over: 2}}]
    : [409, {error: 'x', needs_confirm: {kind: 'below_concurrency', value: 1, concurrency: 2, max: 3, live: 3, ceiling: 6}}];
  notice = await ctx.FleetPage.pressAction('fl-1', cap);
  assert.deepStrictEqual(calls.map(c => c.body), [{value: 1}, {value: 1, confirm: true}]);
  assert(asked.at(-1).includes('동시 진행 2 보다 낮다'));
  assert.strictEqual(notice, 'cap: 1 · 살아 있는 워커 3 은 그대로(초과 2) — 새 워커는 승인 카드');
  confirmed = false; calls.length = 0;
  notice = await ctx.FleetPage.pressAction('fl-1', cap);
  assert.deepStrictEqual(calls.map(c => c.body), [{value: 1}], 'declined: nothing sent again');
  assert.strictEqual(notice, 'cap: 바꾸지 않음');
  prompted = 'x'; calls.length = 0;
  assert.match(await ctx.FleetPage.pressAction('fl-1', cap), /정수가 아니다/);
  assert.strictEqual(calls.length, 0);

  // attach: the server lists every row it would write; confirm: true after
  const attach = action('attach', 'attach', 'all');
  confirmed = true; calls.length = 0;
  answer = body => body.confirm
    ? [200, {ok: true, delegations: [{group: 'w', max: 2, created: ['m-w1', 'm-w2']}, {group: 'v', max: 1, created: []}]}]
    : [409, {error: 'x', needs_confirm: {kind: 'attach', holder: 'm-sched', rows: [
        {group: 'w', label: '워커', workflow: 'milestone-worker-v2', max: 2, members: ['m-w1', 'm-w2'],
         skipped: [{session: 'm-w9', why: '부모가 루트(m-sched)가 아니다(x)'}]},
        {group: 'v', label: '검증', workflow: 'milestone-verifier-v2', max: 1, members: [], skipped: []}]}}];
  notice = await ctx.FleetPage.pressAction('fl-1', attach);
  assert.deepStrictEqual(calls.map(c => c.body), [{}, {confirm: true}]);
  const q = asked.at(-1);
  for (const want of ['루트 m-sched', '워커 (w) · milestone-worker-v2 · 상한 2', '편입할 워커: m-w1, m-w2',
    '제외: m-w9', '검증 (v) · milestone-verifier-v2 · 상한 1', '편입할 워커: 없음'])
    assert(q.includes(want), `the attach question lists ${want}`);
  assert.strictEqual(notice, 'attach: w 상한 2 · 편입 2, v 상한 1 · 편입 0');
  confirmed = false; calls.length = 0;
  assert.strictEqual(await ctx.FleetPage.pressAction('fl-1', attach), 'attach: 바꾸지 않음');
  assert.deepStrictEqual(calls.map(c => c.body), [{}]);

  // claunch-3gvfu: a press whose request throws -- the page's deadline
  // (apiFetch's TimeoutError) or a dropped connection -- lets the button go
  // and says so; it used to leave the button busy with no word. A deadline
  // on the confirmed (writing) press says the daemon may already have
  // written it and to check the status first.
  const busy = [];
  const timeout = () => { const e = new Error('Request timed out after 180 seconds.'); e.name = 'TimeoutError'; throw e; };
  confirmed = true; calls.length = 0;
  answer = body => body.confirm ? timeout()
    : [409, {error: 'x', needs_confirm: {kind: 'attach', holder: 'm-sched', rows: []}}];
  notice = await ctx.FleetPage.pressAction('fl-1', attach, id => busy.push(id));
  assert.deepStrictEqual(busy, ['attach', '']);
  assert.match(notice, /^attach: 응답 시간 초과 — 데몬이 이미 반영했을 수 있다\. 다시 읽은 현황을 확인한 뒤 누른다/);
  busy.length = 0;
  answer = () => { throw new Error('Failed to fetch'); };
  notice = await ctx.FleetPage.pressAction('fl-1', S.actions[0], id => busy.push(id));
  assert.deepStrictEqual(busy, ['wake', '']);
  assert.strictEqual(notice, 'wake: 요청 실패 — Failed to fetch');
  console.log('ok');
  // claunch-qssy1.3: the decision banner's per-scope links and row buttons
  const D = {...S, workers: null, actions: [],
    planner: {reachable: true, public: 'https://relay.example/t/gds6', runs: [
      {scope: 'd2', run: 'r2', decision: true, link: 'https://relay.example/t/gds6/w/w/delivery/f2'},
      {scope: 'd1', run: 'r1', decision: true, link: 'https://relay.example/t/gds6/w/w/delivery/f1'}]},
    milestone: {spec: 'm', error: '', state: {assignments: {}}, rows: [
      {id: 'd1', title: '', state: 'decision', decision_url: 'https://relay.example/t/gds6/w/w/decisions/dc-9',
       frame_link: 'https://relay.example/t/gds6/w/w/plane/#/frames/f1'},
      {id: 'd2', title: '', state: 'decision', decision_url: 'javascript:alert(1)',
       frame_link: 'https://relay.example/t/gds6/w/w/plane/#/frames/f2'},
      {id: 'd3', title: '', state: 'decision', frame_link: 'https://relay.example/t/gds6/w/w/plane/#/frames/f3'},
      {id: 'd4', title: '', state: 'decision', frame_link: ''},
      {id: 'a1', title: '', state: 'active'}]}};
  const dNodes = ctx.FleetPage.statusView(D, {press: () => {}, refresh: () => {}, busy: '', notice: ''}).flatMap(all);
  const dl = label => dNodes.find(n => n.attributes['aria-label'] === label);
  const banner = dNodes.find(n => n.className === 'fl-st-alert');
  assert(banner && banner.textContent.startsWith('결정 대기 4건 — '), 'the banner keeps its count line');
  assert.deepStrictEqual(all(banner).filter(n => n.className === 'fl-st-wait').map(n => n.dataset.scope),
                         ['d1', 'd2', 'd3', 'd4'], 'one item per waiting scope, in row order');
  // the decision card itself when the scope's comment names one
  assert.strictEqual(dl('범위 d1 결정 열기').href, 'https://relay.example/t/gds6/w/w/decisions/dc-9');
  assert.strictEqual(dl('범위 d1 결정 열기').target, '_blank');
  // a decision_url that is no http(s) address is not a link: the planner run's link is
  assert.strictEqual(dl('범위 d2 결정 열기').href, 'https://relay.example/t/gds6/w/w/delivery/f2');
  // no planner run for the scope: its gds6 frame
  assert.strictEqual(dl('범위 d3 결정 열기').href, 'https://relay.example/t/gds6/w/w/plane/#/frames/f3');
  // nothing to open: said so, no anchor
  assert.strictEqual(dl('범위 d4 결정 열기'), undefined);
  assert(all(dl('결정 대기 d4')).some(n => n.textContent === ' 공개 주소 미설정'));
  // 「행으로」 scrolls that scope's row and marks it
  const scrolled = [];
  const row3 = dNodes.find(n => n.tag === 'tr' && n.dataset.scope === 'd3');
  assert(row3, 'the scope row carries data-scope');
  row3.scrollIntoView = opts => scrolled.push(['d3', opts.block]);
  const marks = [];
  row3.classList = {add: c => marks.push(c), remove: () => {}};
  assert.strictEqual(dl('범위 d3 행으로').type, 'button');
  dl('범위 d3 행으로').onclick();
  assert.deepStrictEqual(scrolled, [['d3', 'center']]);
  assert.deepStrictEqual(marks, ['fl-flash']);
  // a status without a decision draws no banner
  const quiet = ctx.FleetPage.statusView({...D, milestone: {...D.milestone, rows: [D.milestone.rows[4]]}},
    {press: () => {}, refresh: () => {}, busy: '', notice: ''}).flatMap(all);
  assert(!quiet.some(n => n.className === 'fl-st-alert'));
})().catch(error => { console.error(error); process.exit(1); });
